"""Duo Security 연동 — Universal Prompt(Web SDK v4), Auth API(재인증 푸시·패스코드), 설정 저장.

기본은 꺼짐이다. 끈 상태에서는 Duo SDK 를 불러오지 않고 Duo 서버에 요청을 보내지 않는다.

공식 SDK 를 사용한다.
  duo_universal 2.3.x — Client(client_id, client_secret, host, redirect_uri)
      health_check, generate_state, create_auth_url, exchange_authorization_code_for_2fa_result
  duo_client 5.7.x    — Auth(ikey, skey, host).auth / auth_status(재인증 푸시·패스코드, 별도 자격)
두 SDK 의 요청에는 시간 제한이 없거나(duo_universal) 길므로 _bounded 로 제한한다. 제한하지 않으면 Duo 로 가는 통신이 응답 없이
버려지는 망에서 로그인이 TCP 시간 초과까지 대기하고, 장애 시 정책(failmode)이 적용되지 않는다.

설정(SystemSetting, auth.duo.*). 비밀값은 app.mail.crypto(SECRET_KEY 에서 파생한 키)로 암호화하고, 응답에는 저장 여부만 포함한다.
  enabled        true|false(기본 false)
  client_id      Web SDK Client ID(20자)
  client_secret  Web SDK Client secret(40자, 암호화)
  api_host       API hostname(api-XXXXXXXX.duosecurity.com)
  scope          all | groups
  groups         JSON 배열(워크스페이스 그룹 id)
  mode           optional(사용자가 OTP 앱과 Duo 중 선택) | required(적용 대상은 Duo 만)
  failmode       open(통과) | closed(차단, 기본) — Duo 에 연결할 수 없을 때
  username_attr  username | email — Duo 에 전달할 사용자명
  break_glass    JSON 배열(로컬 계정 사용자명) — Duo 를 거치지 않는다(감사 기록·관리자 알림)
  auth_api_ikey · auth_api_skey  Auth API 자격(선택, skey 는 암호화)

state·nonce 는 Redis duo:state:<state> 에 10분 동안 보관하고 한 번만 사용한다. Redis 를 사용할 수 없으면 Duo 인증을 시작하지 않는다.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import secrets
import time

from sqlalchemy import select

from app.config import get_settings
from app.db.models import SystemSetting
from app.mail.crypto import decrypt_password, encrypt_password

logger = logging.getLogger(__name__)

PREFIX = "auth.duo."
STATE_TTL = 600
PUSH_TTL = 180          # Duo 의 푸시 유효 시간(60초)보다 길게 — 짧으면 승인 결과를 확인할 수 없다
_STATE = "duo:state:"
_PUSH = "duo:push:"
HEALTH_CACHE_TTL = 30
HEALTH_TIMEOUT = 5
CALL_TIMEOUT = 15
_HOST_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)*\.(duosecurity|duofederal)\.com$")


class DuoError(Exception):
    """Duo 인증의 실패·거부·설정 문제. reason 은 화면과 감사 기록에 사용하는 짧은 코드이다."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


async def _bounded(fn, *args, timeout: float = CALL_TIMEOUT, **kwargs):
    """동기 SDK 호출을 스레드에서 실행하고 시간 제한을 적용한다(초과 시 TimeoutError)."""
    return await asyncio.wait_for(asyncio.to_thread(fn, *args, **kwargs), timeout)


# ── 설정 ───────────────────────────────────────────────


def _json_list(v) -> list[str]:
    try:
        out = json.loads(v) if v else []
    except (TypeError, ValueError):
        return []
    return [str(x) for x in out] if isinstance(out, list) else []


def _dec(v: str | None) -> str:
    if not v:
        return ""
    try:
        return decrypt_password(v)
    except Exception:  # noqa: BLE001 — SECRET_KEY 가 변경되었다. 저장은 되어 있으나 사용할 수 없는 값이다
        return ""


async def get_config(db, *, reveal: bool = False) -> dict:
    rows = await db.execute(
        select(SystemSetting.key, SystemSetting.value).where(SystemSetting.key.startswith(PREFIX))
    )
    raw = {k[len(PREFIX):]: v or "" for k, v in rows.all()}

    def pick(key: str, allowed: tuple[str, str]) -> str:
        """저장된 값이 허용 목록에 없으면 첫 값(기본값)."""
        return raw[key] if raw.get(key) in allowed else allowed[0]

    cfg = {
        "enabled": raw.get("enabled") == "true",
        "client_id": raw.get("client_id", ""),
        "api_host": raw.get("api_host", "").strip().lower(),
        "scope": pick("scope", ("all", "groups")),
        "groups": _json_list(raw.get("groups")),
        "mode": pick("mode", ("optional", "required")),
        "failmode": pick("failmode", ("closed", "open")),
        "username_attr": pick("username_attr", ("username", "email")),
        "break_glass": _json_list(raw.get("break_glass")),
        "auth_api_ikey": raw.get("auth_api_ikey", ""),
        # 저장 여부로 판정한다. 복호화 가능 여부로 판정하면 SECRET_KEY 가 변경된 서버에서 Duo 가 조용히 해제되어
        # 비밀번호만으로 로그인된다. 복호화할 수 없는 값은 연결 실패로 처리되어 failmode 가 적용된다
        "has_client_secret": bool(raw.get("client_secret")),
        "has_auth_api_skey": bool(raw.get("auth_api_skey")),
    }
    if reveal:
        cfg["client_secret"] = _dec(raw.get("client_secret"))
        cfg["auth_api_skey"] = _dec(raw.get("auth_api_skey"))
    return cfg


def public_config(cfg: dict) -> dict:
    """관리 화면 응답 — 비밀값은 포함하지 않는다."""
    out = {k: v for k, v in cfg.items() if k not in ("client_secret", "auth_api_skey")}
    out["client_secret"] = "***" if cfg["has_client_secret"] else ""
    out["auth_api_skey"] = "***" if cfg["has_auth_api_skey"] else ""
    out["redirect_uri"] = redirect_uri()
    return out


def config_complete(cfg: dict) -> bool:
    return bool(cfg["enabled"] and cfg["client_id"] and cfg["api_host"] and cfg["has_client_secret"])


def push_available(cfg: dict) -> bool:
    return bool(config_complete(cfg) and cfg["auth_api_ikey"] and cfg["has_auth_api_skey"])


def validate_host(host: str) -> str:
    h = (host or "").strip().lower().removeprefix("https://").rstrip("/")
    if len(h) > 253 or not _HOST_RE.match(h):
        raise ValueError("API hostname 형식이 올바르지 않습니다(예: api-XXXXXXXX.duosecurity.com)")
    return h


async def set_config(db, body: dict) -> list[str]:
    """변경한 항목의 이름을 반환한다(감사 기록에는 값 없이 이름만 남긴다). 커밋은 호출자가 수행한다."""
    from app.setup import config_store

    changed: list[str] = []

    async def put(key: str, value: str) -> None:
        await config_store.set(db, PREFIX + key, value)
        changed.append(key)

    if body.get("client_id") is not None:
        cid = str(body["client_id"]).strip()
        if cid and len(cid) != 20:
            raise ValueError("Client ID 는 20자입니다")
        await put("client_id", cid)
    sec = str(body.get("client_secret") or "").strip()
    if sec and sec != "***":
        if len(sec) != 40:
            raise ValueError("Client secret 은 40자입니다")
        await put("client_secret", encrypt_password(sec))
    if body.get("clear_client_secret"):
        await put("client_secret", "")
    if body.get("api_host") is not None:
        await put("api_host", validate_host(body["api_host"]) if str(body["api_host"]).strip() else "")
    for key, allowed in (("scope", ("all", "groups")), ("mode", ("optional", "required")),
                         ("failmode", ("open", "closed")), ("username_attr", ("username", "email"))):
        if body.get(key) is not None:
            if body[key] not in allowed:
                raise ValueError(f"{key} 는 {'·'.join(allowed)} 중 하나여야 합니다")
            await put(key, body[key])
    if body.get("groups") is not None:
        await put("groups", json.dumps([str(g) for g in body["groups"] if str(g).strip()][:200]))
    if body.get("break_glass") is not None:
        names = list(dict.fromkeys(s for s in (str(n).strip() for n in body["break_glass"]) if s))
        await put("break_glass", json.dumps(names[:20]))
    if body.get("auth_api_ikey") is not None:
        await put("auth_api_ikey", str(body["auth_api_ikey"]).strip())
    sk = str(body.get("auth_api_skey") or "").strip()
    if sk and sk != "***":
        await put("auth_api_skey", encrypt_password(sk))
    if body.get("clear_auth_api_skey"):
        await put("auth_api_skey", "")
    if body.get("enabled") is not None:
        await put("enabled", "true" if body["enabled"] else "false")
    _health_cache.clear()
    return changed


async def usable_break_glass(db, cfg: dict) -> list[str]:
    """지정된 비상 계정 가운데 실제로 로그인할 수 있는 활성 로컬 계정."""
    from app.db.models import User

    if not cfg["break_glass"]:
        return []
    rows = (await db.execute(select(User).where(User.username.in_(cfg["break_glass"])))).scalars().all()
    return [u.username for u in rows if u.is_active and (u.auth_source or "local") == "local" and u.password_hash]


async def check_enable_safety(db, cfg: dict) -> str | None:
    """켠 상태로 저장할 수 있는지 판정한다 — 거부 사유 또는 None. cfg 는 reveal=True 로 읽은 값이다.

    failmode=closed 이면 비상 계정이 하나 이상 있어야 한다. Duo 장애나 라이선스 만료 시 적용 대상 전원이 로그인하지 못하는
    상황을 방지한다.
    """
    if not cfg["enabled"]:
        return None
    if not (cfg["client_id"] and cfg["api_host"] and cfg["has_client_secret"]):
        return "Client ID·Client secret·API hostname 을 모두 입력해야 켤 수 있습니다"
    if not cfg["client_secret"]:
        return "저장된 Client secret 을 복호화할 수 없습니다(SECRET_KEY 변경). Client secret 을 다시 입력하십시오"
    ok = await usable_break_glass(db, cfg)
    bad = [n for n in cfg["break_glass"] if n not in ok]
    if bad:
        return f"비상 계정은 활성 로컬 계정이어야 합니다: {', '.join(bad)}"
    if cfg["failmode"] == "closed" and not ok:
        return "연결 실패 시 차단(closed)으로 켜려면 비상 계정을 하나 이상 지정해야 합니다"
    return None


# ── 적용 대상 ───────────────────────────────────────────


async def scoped_user_ids(db, user_ids: list[str], cfg: dict) -> set[str]:
    """user_ids 가운데 적용 대상인 사용자(비상 계정 여부는 확인하지 않는다)."""
    if not config_complete(cfg) or not user_ids:
        return set()
    if cfg["scope"] != "groups":
        return set(user_ids)
    if not cfg["groups"]:
        return set()
    from app.groups.models import GroupMember

    return set((await db.execute(
        select(GroupMember.user_id).where(GroupMember.user_id.in_(user_ids), GroupMember.group_id.in_(cfg["groups"]))
    )).scalars().all())


async def user_in_scope(db, user, cfg: dict) -> bool:
    return bool(await scoped_user_ids(db, [user.id], cfg))


def is_break_glass(cfg: dict, user) -> bool:
    return user.username in cfg["break_glass"] and (user.auth_source or "local") == "local"


async def applies(db, user, cfg: dict) -> bool:
    """이 사용자에게 Duo 가 적용되는지 여부(적용 대상이며 비상 계정이 아니다)."""
    return await user_in_scope(db, user, cfg) and not is_break_glass(cfg, user)


def duo_username(cfg: dict, user) -> str:
    return user.email if cfg["username_attr"] == "email" and user.email else user.username


def redirect_uri() -> str:
    return f"{get_settings().app_url.rstrip('/')}/api/auth/duo/callback"


# ── SDK 래퍼(시험에서는 _client_factory·_auth_factory 를 교체한다) ──


def _default_client_factory(cfg: dict, redirect: str):
    from duo_universal.client import Client

    return Client(cfg["client_id"], cfg["client_secret"], cfg["api_host"], redirect)


def _default_auth_factory(cfg: dict):
    import duo_client

    return duo_client.Auth(ikey=cfg["auth_api_ikey"], skey=cfg["auth_api_skey"], host=cfg["api_host"], timeout=10)


_client_factory = _default_client_factory
_auth_factory = _default_auth_factory


def _client(cfg: dict):
    if not (cfg["client_id"] and cfg["api_host"] and cfg["client_secret"]):
        raise DuoError("not_configured", "Duo 설정이 완전하지 않습니다")
    return _client_factory(cfg, redirect_uri())


def _describe(e: Exception) -> str:
    return "응답 시간 초과" if isinstance(e, TimeoutError) else (str(e)[:200] or type(e).__name__)


# 키 → (확인 시각, 결과). 진행 중인 확인은 _health_locks 로 하나만 수행한다
_health_cache: dict[str, tuple[float, bool]] = {}
_health_locks: dict[str, asyncio.Lock] = {}


async def health_check(cfg: dict) -> tuple[bool, str]:
    """Duo 연결 확인 — (성공 여부, 메시지). cfg 는 reveal=True 로 읽은 값이다. 메시지에 비밀값은 포함되지 않는다."""
    try:
        await _bounded(_client(cfg).health_check, timeout=HEALTH_TIMEOUT)
        return True, "Duo 에 연결했습니다"
    except DuoError as e:
        return False, str(e)
    except Exception as e:  # noqa: BLE001 — DuoException·네트워크 오류
        logger.warning("[duo] health_check 실패: %s", type(e).__name__)
        return False, f"Duo 연결 실패: {_describe(e)}"


async def healthy(cfg: dict) -> bool:
    """로그인·재인증 경로의 연결 판정(워커별 30초 캐시). cfg 는 reveal=True 로 읽은 값이다."""
    key = hashlib.sha256(f"{cfg['client_id']}@{cfg['api_host']}:{cfg['client_secret']}".encode()).hexdigest()
    # 장애 중 로그인이 몰려도 확인 요청은 워커당 하나만 보낸다(각 요청이 시간 제한까지 스레드를 점유한다)
    async with _health_locks.setdefault(key, asyncio.Lock()):
        hit = _health_cache.get(key)
        if hit and time.monotonic() - hit[0] < HEALTH_CACHE_TTL:
            return hit[1]
        ok, _ = await health_check(cfg)
        _health_cache[key] = (time.monotonic(), ok)
        return ok


# ── state(1회용) ───────────────────────────────────────


async def _redis():
    from app.chat.redis_client import get_redis

    return await get_redis()


async def pop_state(state: str) -> dict | None:
    if not state or len(state) > 128:
        return None
    try:
        raw = await (await _redis()).getdel(_STATE + state)
        return json.loads(raw) if raw else None
    except Exception as e:  # noqa: BLE001
        logger.warning("[duo] state 조회 실패: %s", e)
        return None


async def start(cfg: dict, user, payload: dict) -> tuple[str, str]:
    """Universal Prompt 를 시작한다 — (이동할 주소, state). payload 는 콜백이 받을 문맥(purpose·redirect 등)이다.

    state 는 호출자가 시작한 브라우저에 연결한다(app/auth/flow_binding.py).
    """
    client = _client(cfg)
    state = client.generate_state()
    nonce = secrets.token_urlsafe(32)
    uname = duo_username(cfg, user)
    url = client.create_auth_url(uname, state, nonce)
    try:
        await (await _redis()).set(
            _STATE + state, json.dumps({**payload, "user_id": user.id, "nonce": nonce, "duo_user": uname}), ex=STATE_TTL)
    except Exception as e:  # noqa: BLE001
        raise DuoError("state_store", "인증 상태를 저장하지 못했습니다(Redis)") from e
    return url, state


async def finish(cfg: dict, data: dict, duo_code: str) -> dict:
    """콜백의 코드를 교환하여 결과 토큰을 반환한다. 허용이 아니면 DuoError."""
    if not duo_code:
        raise DuoError("missing_code", "Duo 응답에 코드가 없습니다")
    try:
        token = await _bounded(_client(cfg).exchange_authorization_code_for_2fa_result,
                               duo_code, data["duo_user"], data["nonce"])
    except Exception as e:  # noqa: BLE001 — DuoException(서명·aud·iss·nonce·사용자명 불일치)·네트워크 오류
        logger.warning("[duo] 코드 교환 실패 user=%s: %s", data["duo_user"], type(e).__name__)
        raise DuoError("exchange_failed", "Duo 인증 결과를 확인하지 못했습니다") from e
    if ((token or {}).get("auth_result") or {}).get("result") != "allow":
        raise DuoError("denied", "Duo 인증이 거부되었습니다")
    return token


def token_factor(token: dict) -> str | None:
    return ((token or {}).get("auth_context") or {}).get("factor")


# ── Auth API(재인증의 푸시·패스코드) ─────────────────────


async def _auth_call(cfg: dict, method: str, *args, **kwargs) -> dict:
    if not push_available(cfg):
        raise DuoError("push_unavailable", "Auth API 자격이 설정되지 않았습니다")
    try:
        return await _bounded(getattr(_auth_factory(cfg), method), *args, **kwargs) or {}
    except Exception as e:  # noqa: BLE001
        logger.warning("[duo] Auth API %s 실패: %s", method, type(e).__name__)
        raise DuoError("unavailable", "Duo 에 연결하지 못했습니다") from e


async def push_start(cfg: dict, user, ip: str | None, sid: str) -> str:
    """푸시를 보내고 txid 를 반환한다. 다른 세션의 txid 로 재인증할 수 없도록 세션에 연결하여 보관한다."""
    kw = {"factor": "push", "username": duo_username(cfg, user), "device": "auto", "async_txn": True}
    if ip:
        kw["ipaddr"] = ip
    txid = (await _auth_call(cfg, "auth", **kw)).get("txid")
    if not txid:
        raise DuoError("push_failed", "Duo Mobile 푸시를 보내지 못했습니다")
    await (await _redis()).set(_PUSH + txid, json.dumps({"sid": sid, "user_id": user.id}), ex=PUSH_TTL)
    return txid


async def push_status(cfg: dict, txid: str, sid: str) -> dict:
    """{"waiting", "success", "timeout"}. 다른 세션의 txid 이거나 이미 완료된 요청이면 DuoError."""
    r = await _redis()
    raw = await r.get(_PUSH + txid) if txid and len(txid) <= 128 else None
    if not raw or json.loads(raw).get("sid") != sid:
        raise DuoError("push_unknown", "알 수 없는 요청입니다")
    try:
        st = await _auth_call(cfg, "auth_status", txid)
    except DuoError as e:
        # auth_status 는 상태가 바뀔 때까지 응답을 보류할 수 있다(long poll). 시간 초과는 아직 대기 중으로 처리한다
        if isinstance(e.__cause__, TimeoutError):
            return {"waiting": True, "success": False, "timeout": False}
        raise
    if not st.get("waiting") and not await r.getdel(_PUSH + txid):
        raise DuoError("push_unknown", "알 수 없는 요청입니다")      # 동시에 도착한 다른 확인이 먼저 처리했다
    return {"waiting": bool(st.get("waiting")), "success": bool(st.get("success")), "timeout": st.get("status") == "timeout"}


async def passcode_check(cfg: dict, user, passcode: str, ip: str | None) -> bool:
    """Duo Mobile 패스코드(또는 하드웨어 토큰·우회 코드)의 확인. 푸시가 도착하지 않을 때 사용하는 재인증 수단이다."""
    code = "".join((passcode or "").split())
    if not re.fullmatch(r"[0-9]{6,12}", code):
        return False
    kw = {"factor": "passcode", "username": duo_username(cfg, user), "passcode": code}
    if ip:
        kw["ipaddr"] = ip
    return (await _auth_call(cfg, "auth", **kw)).get("result") == "allow"
