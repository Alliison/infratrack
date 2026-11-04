"""Cliente do SGI — origem dos dados da tela secundária.

Espelha o fluxo que o `impacto-notification-service` já roda em produção:

    POST api/core/v1/auth/login   OAuth2 password grant, form-urlencoded, scope=admin
    GET  api/core/v1/auth/me      2xx = token vivo

Três diferenças deliberadas em relação a esse serviço:

1. **Há uma conta padrão, e a tela pode trocá-la.** A conta padrão fica em
   `config.py` (SGI_DEFAULT_*) e o app conecta sozinho com ela no startup (ver
   `enable_default`). Pela tela de configuração o usuário pode conectar com
   outra conta, voltar à padrão ou desabilitar.

2. **A renovação é proativa** quando o token traz `exp`: o health check renova
   na última hora de vida em vez de esperar o 401. Sem `exp` no JWT, cai no modo
   reativo (valida em `/auth/me`, refaz o login quando falhar), que é o que o
   notification-service faz.

3. **Estado global, não por sessão.** É um único painel de parede, de uma única
   empresa: a TV e o celular compartilham o mesmo SGI. Sessão da TV e handoff do
   celular já compartilham o mesmo objeto de auth do FullTrack pelo mesmo motivo.

Detalhe herdado de lá e mantido: **o `/auth/me` dá falso positivo.** Quando o
endpoint de dados devolve 401 com um token que o `/me` ainda aceitava, a única
saída é forçar o login — daí o `force=True` em `valid_token()`.
"""
import asyncio
import base64
import json
import logging
import time
from dataclasses import dataclass, field
from datetime import date, datetime
from typing import Optional
from zoneinfo import ZoneInfo

import httpx

from . import totp
from .config import settings

logger = logging.getLogger(__name__)

# A VM roda em UTC, não no fuso da empresa. `date.today()` usaria o relógio do
# sistema (UTC) — certo de dia, mas ERRADO à noite: das 21h às 23h59 em
# Brasília já é meia-noite em UTC, e o painel passaria a filtrar as OSs de
# AMANHÃ. O "hoje" do relatório tem que ser sempre o dia civil em Brasília,
# não o do servidor.
BUSINESS_TZ = ZoneInfo("America/Sao_Paulo")


def today() -> date:
    return datetime.now(BUSINESS_TZ).date()

# Caminhos conhecidos do SGI. Não são chute: saem da spec OpenAPI que o próprio
# SGI publica em /api/core/openapi.json, e `discover()` confirma que continuam
# existindo antes de qualquer consulta. Ficam aqui só como ponto de partida para
# a descoberta (e como fallback se a spec estiver fora do ar).
OPENAPI_PATH = "api/core/openapi.json"
LOGIN_PATH = "api/core/v1/auth/login"
VERIFY_2FA_PATH = "api/core/v1/auth/verify-2fa/{code}"
ME_PATH = "api/core/v1/auth/me"
SUMMARY_PATH = "api/core/v1/reports/service-orders/summary"
TECHNICIANS_PATH = "api/core/v1/technicians/"
SERVICE_ORDER_PATH = "api/core/v1/service-orders/"
TEAMS_PATH = "api/core/v1/teams/"
TEAMS_ME_PATH = "api/core/v1/teams/me"


@dataclass
class SgiState:
    """Credencial viva do SGI. Nunca serializada, nunca gravada em disco."""
    username: str
    password: str                      # só em RAM, para o re-login automático
    totp_secret: Optional[str] = None  # chave do 2FA (base32), se o usuário tiver
    last_totp_step: int = -1           # janela de 30 s do último código usado
    is_default: bool = False           # conta padrão do config.py (não vai para o disco)
    token: str = ""
    expires_at: Optional[float] = None  # do claim `exp`; None = JWT sem validade legível
    obtained_at: float = field(default_factory=time.time)
    last_check_at: Optional[float] = None
    last_error: Optional[str] = None
    lock: asyncio.Lock = field(default_factory=asyncio.Lock, repr=False)


_state: Optional[SgiState] = None
MIN_RELOGIN_S = 30      # piso entre dois logins forçados (401 em rajada)

# Credencial do startup que não conectou por falha de REDE (ex.: VM subindo antes
# do DNS). `reconnect_loop` insiste nela até conectar; enable/disable pela tela
# cancelam. Tupla: (username, password, totp_secret, is_default).
_pending: Optional[tuple] = None
RETRY_MIN_S, RETRY_MAX_S = 5, 300


def _base() -> str:
    return settings.sgi_base_url.rstrip("/")


def _decode_exp(token: str) -> Optional[float]:
    """Lê o claim `exp` do JWT sem validar assinatura (só o backend do SGI valida).

    Serve exclusivamente para decidir *quando* renovar. Token opaco ou sem `exp`
    devolve None, e aí a renovação passa a ser reativa.
    """
    try:
        payload = token.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        claims = json.loads(base64.urlsafe_b64decode(payload))
        exp = claims.get("exp")
        return float(exp) if exp else None
    except Exception:  # noqa: BLE001 — token opaco é caso previsto, não erro
        return None


class TwoFactorRequired(RuntimeError):
    """Login pediu 2FA e não há chave configurada (ou o código foi recusado)."""


class SgiUnreachable(RuntimeError):
    """Falha transitória (rede, DNS, HTTP 5xx): vale tentar de novo.

    Credencial recusada NÃO entra aqui — repetir login errado arrisca bloquear a conta.
    """


_JSON_HEADERS = {"accept": "application/json"}
_TEMP_TOKEN_KEYS = ("access_token", "token", "temp_token", "tempToken",
                    "twoFactorToken", "mfa_token")


async def _login(username: str, password: str, totp_secret: Optional[str] = None,
                 state: Optional["SgiState"] = None) -> tuple[str, Optional[float]]:
    """OAuth2 password grant (+ 2FA quando o usuário tem). Devolve (token, exp).

    Sem 2FA: comportamento de sempre. Com 2FA o login devolve um objeto que não
    é o `Token` final; aí, com a chave TOTP, calculamos o código e chamamos
    `verify-2fa/{code}` com o token temporário. O formato exato do desafio não
    está na spec do SGI — por isso o que veio (só os NOMES dos campos, nunca os
    valores) vai para o log na primeira vez, para ajustar se preciso.
    """
    data = {
        "grant_type": "password",
        "username": username,
        "password": password,
        "scope": "admin",
        "client_id": "",
        "client_secret": "",
    }
    headers = {**_JSON_HEADERS, "Content-Type": "application/x-www-form-urlencoded"}
    try:
        async with httpx.AsyncClient(timeout=20) as client:
            r = await client.post(f"{_base()}/{LOGIN_PATH}", data=data, headers=headers)
            if r.status_code in (400, 401, 403):
                raise RuntimeError("Usuário ou senha do SGI incorretos.")
            if r.status_code >= 500:
                raise SgiUnreachable(f"SGI fora do ar (HTTP {r.status_code}).")
            if r.is_error:
                raise RuntimeError(f"SGI recusou o login (HTTP {r.status_code}).")
            body = r.json()
            token = _first(body, _TEMP_TOKEN_KEYS)

            # Token final = tem `user` (schema Token) ou o /auth/me aceita.
            if token and (body.get("user") or await _me_ok(token) is True):
                return token, _decode_exp(token)
            if token and not totp_secret:
                # Sem chave não há o que fazer além do comportamento antigo:
                # devolve o que veio (usuário sem 2FA, resposta sem `user`).
                if not _looks_like_challenge(body):
                    return token, _decode_exp(token)

            logger.info("SGI: login não devolveu token final; campos: %s", sorted(body))
            if not totp_secret:
                raise TwoFactorRequired(
                    "Este usuário do SGI exige 2FA. Informe também a chave secreta do 2FA.")
            if not token:
                raise RuntimeError("SGI pediu 2FA mas não devolveu token temporário.")

            code = await _fresh_code(totp_secret, state)
            r2 = await client.post(
                f"{_base()}/{VERIFY_2FA_PATH.format(code=code)}",
                headers={**_JSON_HEADERS, "Authorization": f"Bearer {token}"})
    except RuntimeError:
        raise
    except Exception as exc:  # noqa: BLE001
        raise SgiUnreachable(f"SGI inacessível: {exc}") from exc

    if r2.status_code in (400, 401, 403, 422):
        raise TwoFactorRequired(
            "SGI recusou o código do 2FA. Confira a chave secreta e o relógio do servidor.")
    if r2.is_error:
        raise RuntimeError(f"SGI recusou o 2FA (HTTP {r2.status_code}).")
    final = (r2.json().get("access_token") or "").strip()
    if not final:
        raise RuntimeError("SGI não devolveu 'access_token' após o 2FA.")
    return final, _decode_exp(final)


def _first(body: dict, keys: tuple[str, ...]) -> str:
    for k in keys:
        v = body.get(k)
        if isinstance(v, str) and v.strip():
            return v.strip()
    return ""


def _looks_like_challenge(body: dict) -> bool:
    blob = " ".join(str(k).lower() for k in body)
    return any(w in blob for w in ("2fa", "mfa", "otp", "twofactor", "two_factor", "challenge"))


async def _fresh_code(secret: str, state: Optional["SgiState"]) -> str:
    """Código da janela atual, sem reusar o da janela do último login: o SGI
    (como a maioria) recusa o mesmo código duas vezes. Se cair na mesma janela,
    espera a próxima (no máximo ~30 s)."""
    step = totp.step_of()
    if state and step <= state.last_totp_step:
        await asyncio.sleep(max(1.0, (state.last_totp_step + 1) * 30 - time.time() + 1))
        step = totp.step_of()
    if state:
        state.last_totp_step = step
    return totp.code(secret, step)


async def _me_ok(token: str) -> Optional[bool]:
    """True/False se o `/auth/me` aceitar/recusar o token; None se não deu para
    saber (rede, 5xx). None NUNCA deve virar novo login: com 2FA, cada login é
    um código a mais gasto por um soluço de rede."""
    try:
        async with httpx.AsyncClient(timeout=15) as client:
            r = await client.get(
                f"{_base()}/{ME_PATH}",
                headers={**_JSON_HEADERS, "Authorization": f"Bearer {token}"},
            )
    except Exception as exc:  # noqa: BLE001
        logger.debug("SGI: falha ao validar token em /auth/me: %s", exc)
        return None
    if r.is_success:
        return True
    if r.status_code in (401, 403):
        return False
    return None


async def enable(username: str, password: str, totp_secret: Optional[str] = None,
                 is_default: bool = False) -> dict:
    """Habilita o SGI: faz login (com 2FA, se houver chave) e guarda a credencial."""
    global _state, _pending
    secret = None
    if totp_secret and totp_secret.strip():
        try:
            secret = totp.clean_secret(totp_secret)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError("Chave do 2FA inválida (esperado o texto base32 do QR).") from exc
    # Mesma credencial da padrão (digitada na tela ou restaurada do disco) conta
    # como padrão: a tela não deve oferecer "voltar" para a conta que já está.
    is_default = is_default or (has_default() and username == settings.sgi_username
                                and password == settings.sgi_password)
    st = SgiState(username=username, password=password, totp_secret=secret,
                  is_default=is_default)
    token, exp = await _login(username, password, secret, st)
    st.token, st.expires_at, st.obtained_at, st.last_check_at = token, exp, time.time(), time.time()
    _state, _pending = st, None
    logger.info("SGI habilitado para %s (exp %s)", username,
                "ausente" if exp is None else f"em {(exp - time.time()) / 3600:.1f}h")
    # Confere o contrato na spec assim que há token: melhor descobrir agora que na TV.
    await discover()
    return status()


async def disable() -> dict:
    global _state, _pending
    _state, _pending = None, None
    logger.info("SGI desabilitado; credencial descartada da memória.")
    return status()


def status() -> dict:
    """Estado para a tela. Nunca inclui senha nem o token."""
    s = _state
    if not s:
        return {"enabled": False, "default_available": has_default()}
    return {
        "enabled": True,
        "default_available": has_default(),
        "is_default": s.is_default,
        "username": s.username,
        # None quando o JWT não traz `exp` — a tela avisa que o modo é reativo.
        "expires_in": None if s.expires_at is None else max(0, int(s.expires_at - time.time())),
        "proactive_refresh": s.expires_at is not None,
        "last_check_in": None if s.last_check_at is None else int(time.time() - s.last_check_at),
        "last_error": s.last_error,
        "two_factor": bool(s.totp_secret),
    }


def is_enabled() -> bool:
    return _state is not None


async def valid_token(force: bool = False) -> str:
    """Devolve um token utilizável, renovando quando necessário.

    `force=True` pula a validação e vai direto ao login: é o caminho para o
    falso positivo do `/auth/me` (endpoint de dados devolveu 401 mas o /me
    aceitava o token).
    """
    s = _state
    if not s:
        raise RuntimeError("SGI não habilitado.")

    async with s.lock:
        now = time.time()
        # Login só quando REALMENTE preciso — nunca "a cada request" (com 2FA cada
        # login gasta um código e o SGI recusa repetido na mesma janela de 30 s):
        #  - exp conhecido (JWT): só na margem final de vida, sem chamar nada;
        #  - exp desconhecido: confere no /auth/me no máximo a cada
        #    `sgi_health_every` e só relogina se ele RECUSAR (401/403), nunca
        #    por falha de rede;
        #  - force (401 num endpoint de dados): relogina, mas não se o token foi
        #    obtido há menos de MIN_RELOGIN_S (evita rajada de logins).
        if force:
            precisa = now - s.obtained_at > MIN_RELOGIN_S
        elif s.expires_at is not None:
            precisa = (s.expires_at - now) <= settings.sgi_refresh_margin
        elif s.last_check_at is None or now - s.last_check_at >= settings.sgi_health_every:
            precisa = (await _me_ok(s.token)) is False
            if not precisa:
                s.last_check_at = now
        else:
            precisa = False

        if precisa:
            try:
                token, exp = await _login(s.username, s.password, s.totp_secret, s)
            except RuntimeError:
                # Renovação antecipada falhou mas o token ainda vale: segue com
                # ele e tenta de novo no próximo ciclo, em vez de derrubar a TV.
                if not force and (s.expires_at is None or s.expires_at > now):
                    logger.warning("SGI: renovação falhou; mantendo o token atual.")
                    return s.token
                raise
            s.token, s.expires_at, s.obtained_at = token, exp, time.time()
            logger.info("SGI: token renovado.")
        s.last_check_at = time.time()
        s.last_error = None
        return s.token


async def _get(path: str, params: dict | None = None) -> httpx.Response:
    """GET autenticado, com uma segunda tentativa em 401 (falso positivo do /me)."""
    token = await valid_token()
    async with httpx.AsyncClient(timeout=25) as client:
        url = f"{_base()}/{path.lstrip('/')}"
        headers = {"accept": "application/json", "Authorization": f"Bearer {token}"}
        r = await client.get(url, params=params, headers=headers)
        if r.status_code == 401:
            token = await valid_token(force=True)
            headers["Authorization"] = f"Bearer {token}"
            r = await client.get(url, params=params, headers=headers)
    return r


async def fetch_summary(
    day: Optional[date] = None,
    types: Optional[list[str]] = None,
    team_id: Optional[str] = None,
    date_field: Optional[str] = None,
    cities: Optional[list[str]] = None,
    category_ids: Optional[list[str]] = None,
) -> dict:
    """Resumo de ordens de serviço do dia. A data é sempre hoje: o painel é real time.

    Nada aqui é fixo no código: `types`, `team_id` e `date_field` vêm da
    configuração salva, e o nome do parâmetro de equipe (`teamId`) e o enum de
    `dateField` saem da spec OpenAPI do SGI, não de suposição.

    Na spec, `type` é **array** — httpx serializa a lista como `type=a&type=b`,
    que é o que o FastAPI do SGI espera. Mandar string funcionaria por acidente
    com um valor só e quebraria no segundo.

    `cities` e `category_ids` são o que a tela secundária usa pra descer de
    nível (cidade -> categoria -> status): o relatório não cruza essas
    dimensões numa resposta só (`ordersByCity`/`ordersByCategory` são
    agregados independentes, e nenhum dos dois traz `scheduled`/`inProgress`/
    `expired` por dentro), então cada nível pede o resumo de novo, filtrado
    mais fundo, e lê os campos que precisa dessa resposta.
    """
    d = (day or today()).isoformat()
    params: dict = {
        "startDate": d,
        "endDate": d,
        "dateField": date_field or settings.sgi_date_field,
        "type": types if types is not None else list(settings.sgi_types),
    }
    if team_id:
        params["teamId"] = team_id
    if cities:
        params["cities"] = cities
    if category_ids:
        params["categoryId"] = category_ids
    r = await _get(SUMMARY_PATH, params)
    r.raise_for_status()
    body = r.json()
    # Logado de propósito enquanto a tela secundária está sendo desenhada: é como
    # se descobre a estrutura real sem ninguém manusear credencial no terminal.
    logger.info("SGI summary %s params=%s -> %s bytes | %s", d,
                {k: v for k, v in params.items() if k != "startDate"}, len(r.content),
                json.dumps(body, ensure_ascii=False)[:1500])
    return body


# ---------------------------------------------------------------------------
# Descoberta pela spec: o SGI publica OpenAPI em /api/core/openapi.json (mesma
# convenção do impacto-notification-service, que expõe /api/core/openapi.json).
# Antes disso aqui havia uma lista de endpoints CHUTADOS — que falhava
# silenciosamente e dava a impressão de que a integração estava quebrada.
# ---------------------------------------------------------------------------
_spec: Optional[dict] = None


_started_cache: dict[str, tuple] = {}   # id da OS -> (startedAt, sla) (só guarda quando já iniciou)
_started_logged: set[str] = set()     # evita repetir o mesmo log a cada ciclo de 6s


def _log_once(key: str, msg: str, *args) -> None:
    if key not in _started_logged:
        _started_logged.add(key)
        logger.warning(msg, *args)


async def _started_at(os_id: str, os_status: str = "") -> tuple:
    """`startedAt` não vem na ficha do técnico, só no detalhe da OS. Cacheado:
    depois de preenchido o valor não muda, então cada OS é consultada até
    iniciar e nunca mais."""
    if os_id in _started_cache:
        return _started_cache[os_id]
    try:
        r = await _get(f"{SERVICE_ORDER_PATH}{os_id}")
        r.raise_for_status()
        body = r.json()
        v = body.get("startedAt")
        sla = (body.get("category") or {}).get("sla")
    except Exception as exc:  # noqa: BLE001 — detalhe opcional, não derruba a lista
        _log_once(f"err:{os_id}", "SGI startedAt: falha ao consultar a OS %s (status %r): %r",
                  os_id[:8], os_status, exc)
        return None, None
    if v:
        _started_cache[os_id] = (v, sla)
    return v, sla


async def fetch_technicians() -> dict[str, dict]:
    """Ficha em tempo real de cada técnico, por id: {id: {status, isAvailable, ...}}.

    Vem de `/technicians/` (TechnicianSchema), casado com o resumo de ordens
    pelo `id`. O `/realtime/` não serve: só traz id/status/lat/lng.
    """
    out: dict[str, dict] = {}
    page = 1
    while True:
        r = await _get(TECHNICIANS_PATH, {"page": page, "size": 1000})
        r.raise_for_status()
        body = r.json()
        for it in body.get("list") or []:
            out[str(it.get("id"))] = {
                "status": it.get("status") or "",
                "isAvailable": it.get("isAvailable"),
                "onlineAt": it.get("onlineAt"),
                "lastLocationAt": it.get("lastLocationAt"),
                "currentServiceOrder": it.get("currentServiceOrder"),
            }
        if page >= int((body.get("pagination") or {}).get("pages") or 1):
            break
        page += 1

    sem = asyncio.Semaphore(5)

    async def fill(info: dict) -> None:
        os_ = info.get("currentServiceOrder")
        if os_ and os_.get("id"):
            async with sem:
                os_["startedAt"], os_["sla"] = await _started_at(
                    str(os_["id"]), str(os_.get("status") or ""))

    await asyncio.gather(*(fill(i) for i in out.values()))
    return out


async def fetch_spec(refresh: bool = False) -> dict:
    """Baixa (e memoiza) a spec OpenAPI do SGI. Não exige autenticação."""
    global _spec
    if _spec is not None and not refresh:
        return _spec
    async with httpx.AsyncClient(timeout=30) as client:
        r = await client.get(f"{_base()}/{OPENAPI_PATH}",
                             headers={"accept": "application/json"})
    r.raise_for_status()
    _spec = r.json()
    return _spec


async def fetch_spec_paths() -> set[str]:
    """Caminhos publicados pela instância. Conjunto vazio se a spec não vier —
    e aí o chamador tenta a rota mesmo, em vez de travar por falta de catálogo."""
    try:
        return set((await fetch_spec()).get("paths", {}))
    except Exception as exc:  # noqa: BLE001
        logger.warning("SGI: spec indisponível ao listar rotas: %s", exc)
        return set()


async def discover() -> dict:
    """Confere na spec quais rotas existem e quais parâmetros o summary aceita.

    Serve para não descobrir na parede que o SGI mudou de contrato: se o
    `teamId` deixar de existir, isto aparece aqui em vez de virar um filtro
    ignorado em silêncio (que é o pior resultado possível — parece certo e está
    errado).
    """
    try:
        spec = await fetch_spec()
    except Exception as exc:  # noqa: BLE001
        logger.warning("SGI: não foi possível ler a spec OpenAPI: %s", exc)
        return {"spec_disponivel": False, "erro": str(exc)}

    paths = spec.get("paths", {})

    def existe(path: str, metodo: str = "get") -> bool:
        return metodo in paths.get(f"/{path.lstrip('/')}", {})

    summary_params: list[str] = []
    op = paths.get(f"/{SUMMARY_PATH}", {}).get("get", {})
    for prm in op.get("parameters", []):
        if prm.get("name"):
            summary_params.append(prm["name"])

    info = {
        "spec_disponivel": True,
        "versao": spec.get("info", {}).get("version"),
        "rotas": len(paths),
        "login": existe(LOGIN_PATH, "post"),
        "me": existe(ME_PATH),
        "summary": existe(SUMMARY_PATH),
        "teams": existe(TEAMS_PATH),
        "teams_me": existe(TEAMS_ME_PATH),
        "summary_aceita_teamId": "teamId" in summary_params,
        "summary_params": summary_params,
    }
    logger.info("SGI discover: %s", json.dumps(
        {k: v for k, v in info.items() if k != "summary_params"}, ensure_ascii=False))
    return info


async def fetch_teams() -> list[dict]:
    """Equipes para o seletor da tela de configuração.

    Tenta primeiro `/teams/me` (as equipes do usuário logado, sem paginação e sem
    parâmetro nenhum) e cai para `/teams/` paginado quando aquele não devolver
    nada — um usuário administrativo pode não pertencer a equipe alguma e ainda
    assim precisar escolher qualquer uma.
    """
    equipes: list[dict] = []

    # A spec diz quais rotas existem NESTA instância: o /teams/me só apareceu na
    # 0.0.478 (dev) e não existe na 0.0.463 (produção). Perguntar antes evita um
    # 404 garantido a cada carga do seletor.
    rotas = (await fetch_spec_paths())
    tem_me = f"/{TEAMS_ME_PATH}" in rotas

    if tem_me:
        r = await _get(TEAMS_ME_PATH)
        if r.is_success:
            body = r.json()
            if isinstance(body, list):
                equipes = body
            logger.info("SGI /teams/me -> %s equipe(s)", len(equipes))
    else:
        logger.info("SGI: /teams/me ausente nesta instância; usando /teams/.")

    if not equipes:
        # `size` alto para trazer tudo de uma vez: o seletor não pagina.
        r = await _get(TEAMS_PATH, {"size": 200, "page": 1})
        if r.is_success:
            body = r.json()
            equipes = body.get("list", []) if isinstance(body, dict) else []
            logger.info("SGI /teams/ -> %s equipe(s) (de %s)", len(equipes),
                        (body.get("pagination") or {}).get("total") if isinstance(body, dict) else "?")
        else:
            logger.warning("SGI /teams/ respondeu %s: %s", r.status_code, r.text[:200])

    # Só o que a tela usa. `id` e `name` são os únicos campos garantidos pela spec.
    return [{"id": t.get("id"), "name": t.get("name")} for t in equipes if t.get("id")]


def has_default() -> bool:
    return bool(settings.sgi_username and settings.sgi_password)


async def enable_default() -> dict:
    """Conecta com a conta padrão (config.py / .env)."""
    if not has_default():
        raise RuntimeError("Não há conta padrão do SGI configurada.")
    return await enable(settings.sgi_username, settings.sgi_password,
                        settings.sgi_totp_secret or None, is_default=True)


async def autoenable_default() -> None:
    """No startup: conecta com a conta padrão se nada estiver conectado.

    Roda DEPOIS do `persist.restore()`, então a conta que o usuário escolheu na
    tela tem precedência sobre a padrão.
    """
    logger.info("SGI base_url em uso: %s", settings.sgi_base_url)
    # `_pending` = a conta salva não conectou por rede: insistir nela, não
    # trocar pela padrão (o save seguinte apagaria a escolha do usuário).
    if is_enabled() or _pending or not has_default():
        return
    try:
        await enable_default()
        logger.info("SGI conectado com a conta padrão.")
    except Exception as exc:  # noqa: BLE001 — credencial errada não derruba o app
        logger.warning("SGI: conexão com a conta padrão falhou: %s", exc)
        if isinstance(exc, SgiUnreachable):
            set_pending(settings.sgi_username, settings.sgi_password,
                        settings.sgi_totp_secret or None, is_default=True)


def set_pending(username: str, password: str, totp_secret: Optional[str] = None,
                is_default: bool = False) -> None:
    global _pending
    _pending = (username, password, totp_secret, is_default)
    logger.warning("SGI: vou tentar reconectar %s sozinho.", username)


def pending_credential() -> Optional[tuple]:
    return _pending


async def reconnect_loop() -> None:
    """Refaz a conexão do startup que caiu por rede, com backoff até RETRY_MAX_S.

    Sem isto um reboot com o DNS ainda subindo deixava o SGI desligado até
    alguém clicar na tela: o health_loop só cuida de quem JÁ está conectado.
    """
    global _pending
    delay = RETRY_MIN_S
    while True:
        await asyncio.sleep(delay)
        p = _pending
        if not p or is_enabled():
            delay = RETRY_MIN_S
            continue
        try:
            await enable(*p[:3], is_default=p[3])
            logger.warning("SGI reconectado (%s) após falha de rede no startup.", p[0])
            delay = RETRY_MIN_S
        except SgiUnreachable as exc:
            delay = min(delay * 2, RETRY_MAX_S)
            logger.warning("SGI: reconexão falhou (%s); nova tentativa em %ds.", exc, delay)
        except Exception as exc:  # noqa: BLE001 — credencial recusada: parar de insistir
            if _pending is p:
                _pending = None
            logger.warning("SGI: reconexão desistiu, credencial recusada: %s", exc)


async def health_loop() -> None:
    """Health check do token: a cada 30 min valida e renova se estiver perto de expirar.

    Sem isto a renovação só aconteceria na próxima consulta — e numa TV que fica
    horas na mesma tela, o primeiro acesso depois de um período parado pegaria um
    token morto e mostraria erro na parede.
    """
    while True:
        await asyncio.sleep(settings.sgi_health_every)
        if not is_enabled():
            continue
        try:
            await valid_token()
        except Exception as exc:  # noqa: BLE001 — health check nunca derruba o serviço
            if _state:
                _state.last_error = str(exc)
            logger.warning("SGI: health check falhou: %s", exc)
