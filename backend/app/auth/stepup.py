"""재인증(step-up) — 관리 작업과 계정 보안 작업 전에 최근 N분 이내의 본인 확인을 요구한다.

정책(SystemSetting, 관리 › 로그인·보안 › 로그인 정책):
  auth.stepup.enabled         true|false(기본 false)
  auth.stepup.window_minutes  유효 시간(분, 1~120, 기본 10)
  auth.stepup.admin           관리 API 전체에 적용(기본 true). 끄면 아래의 개별 작업에만 적용한다

적용 위치: 관리 API(app/auth/admin_guard.py), 비밀번호·복구 이메일 변경, 2단계 인증의 등록·해제·기본 수단 변경, 앱 비밀번호·개인 토큰 발급,
인증 관련 설정(Duo·LDAP·보안 정책) 변경. 거부는 403 과 헤더 X-Stepup-Required 로 응답한다.
  1        재인증 필요. 화면이 확인 창을 표시하고 같은 요청을 한 번 다시 보낸다
  locked   2단계 인증의 연속 실패로 잠긴 상태
  session  웹 로그인 세션이 아닌 인증(데스크톱 앱의 OAuth 토큰). 재인증을 기록할 세션이 없으므로 허용하지 않는다

수단은 user_methods 가 결정한다. 등록된 2단계 수단이 있으면 그 수단(또는 복구 코드)만 허용하고, 2단계 수단이 없는 계정은 비밀번호를
다시 확인한다. 사용할 수 있는 비밀번호도 없으면 연결된 외부 IdP 에 다시 로그인한다(app/auth/idp_router.py). 따라서 OTP 앱을 사용하지 않는 설치에서도 동작한다. Duo 에 연결할 수 없으면 로그인과 같은 규칙(OTP 앱 → 장애 시
정책)을 적용한다.

판정 기준은 세션 레코드(Redis)의 mfa_at(2단계 인증)과 reauth_at(비밀번호 재확인)이다. 2단계 재인증에 성공하면 같은 세션의 쿠키를
다시 서명하여 amr 을 갱신한다.
"""

# from __future__ import annotations 를 사용하지 않는다 — FastAPI 가 본문 모델을 인식하지 못한다(internal_router.py 참고)
import logging
import time

import pyotp
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth import duo, mfa, security_policy, two_factor
from app.auth import sessions as sess_mod
from app.auth.deps import SESSION_COOKIE, get_current_user, sign_value, unsign_value
from app.db.models import User
from app.db.session import get_db
from app.rate_limit import limiter

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api/auth/stepup", tags=["auth"])

PREFIX = "auth.stepup."
DEFAULT_WINDOW = 10
STEPUP_HEADER = "X-Stepup-Required"
_cache: dict[str, tuple[float, dict]] = {}
_CACHE_TTL = 30


# ── 정책 ───────────────────────────────────────────────


async def get_policy(db) -> dict:
    hit = _cache.get("p")
    if hit and time.monotonic() - hit[0] < _CACHE_TTL:
        return hit[1]
    from app.admin.settings import get_settings_by_prefix

    vals = await get_settings_by_prefix(db, PREFIX)
    try:
        window = int(vals.get(PREFIX + "window_minutes") or DEFAULT_WINDOW)
    except ValueError:
        window = DEFAULT_WINDOW
    pol = {
        "enabled": vals.get(PREFIX + "enabled") == "true",
        "window_minutes": min(120, max(1, window)),
        "admin": vals.get(PREFIX + "admin", "true") != "false",
    }
    _cache["p"] = (time.monotonic(), pol)
    return pol


async def set_policy(db, *, enabled: bool | None = None, window_minutes: int | None = None,
                     admin: bool | None = None) -> None:
    from app.admin.settings import set_setting

    if window_minutes is not None:
        if not 1 <= window_minutes <= 120:
            raise ValueError("재인증 유효 시간은 1~120분입니다")
        await set_setting(db, PREFIX + "window_minutes", str(window_minutes))
    if enabled is not None:
        await set_setting(db, PREFIX + "enabled", "true" if enabled else "false")
    if admin is not None:
        await set_setting(db, PREFIX + "admin", "true" if admin else "false")
    _cache.clear()


def invalidate_cache() -> None:
    _cache.clear()


# ── 판정 ───────────────────────────────────────────────


def current_sid(request: Request) -> str | None:
    """요청의 웹 세션 id. 쿠키 또는 Bearer 로 전달된 서명 세션값만 해당한다."""
    token = request.cookies.get(SESSION_COOKIE)
    if not token:
        header = request.headers.get("authorization", "")
        token = header[7:].strip() if header.startswith("Bearer ") else ""
    data = unsign_value(token) if token else None
    if isinstance(data, dict) and data.get("user_id") and not data.get("purpose"):
        return data.get("sid")
    return None


async def user_methods(db, user) -> dict:
    """이 사용자가 지금 사용할 수 있는 재인증 수단.

    methods  duo, duo_push(푸시·패스코드), totp, recovery, password, idp 중 사용할 수 있는 것
    idps     methods 에 idp 가 있을 때 사용할 수 있는 외부 IdP
    has_mfa  2단계 수단이 등록되어 있거나 적용되는 계정인지 여부
    """
    cfg = await duo.get_config(db, reveal=True)
    in_scope = await duo.applies(db, user, cfg)
    duo_ok = in_scope and await duo.healthy(cfg)
    methods: list[str] = []
    if duo_ok:
        methods.append("duo")
        if duo.push_available(cfg):
            methods.append("duo_push")
    if user.totp_secret and not (duo_ok and cfg["mode"] == "required"):
        methods.append("totp")
    idps: list[dict] = []
    if not methods and (not in_scope or cfg["failmode"] == "open"):
        from app.auth import external_idp

        if user.auth_source == "ldap" or (user.password_hash and await external_idp.local_password_state(db, user) != "blocked"):
            methods.append("password")
        elif idps := [{"id": lk["provider_id"], "name": lk["name"]}
                      for lk in await external_idp.user_links(db, user.id) if lk["enabled"]]:
            methods.append("idp")
    elif two_factor.remaining(user):
        methods.append("recovery")
    return {"methods": methods, "idps": idps, "has_mfa": in_scope or bool(user.totp_secret), "duo_down": in_scope and not duo_ok}


async def _fresh(db, user, rec, pol: dict) -> bool:
    if mfa.mfa_fresh(rec, pol["window_minutes"]):
        return True
    at = int(rec.get("reauth_at") or 0) if isinstance(rec, dict) else 0
    # 비밀번호 재확인과 IdP 재로그인은 2단계 수단을 사용할 수 없는 동안에만 유효하다
    return bool(at) and time.time() - at <= pol["window_minutes"] * 60 \
        and not {"password", "idp"}.isdisjoint((await user_methods(db, user))["methods"])


async def require_recent_mfa_for(request: Request, db, user, *, admin_scope: bool = False) -> None:
    """보호 대상 작업 앞에서 호출한다. 정책이 꺼져 있으면 아무 것도 하지 않는다."""
    pol = await get_policy(db)
    if not pol["enabled"] or (admin_scope and not pol["admin"]):
        return
    sid = current_sid(request)
    if not sid:
        raise HTTPException(status_code=403, headers={STEPUP_HEADER: "session"},
                            detail="이 작업은 재인증이 필요합니다. 웹 화면에 로그인하여 진행하십시오")
    # 잠금 중에는 기존 세션의 일반 작업은 허용하고 보호 대상 작업만 거부한다
    if await security_policy.check_2fa_lock(user.id):
        raise HTTPException(status_code=403, detail="2단계 인증이 잠긴 동안에는 이 작업을 할 수 없습니다",
                            headers={STEPUP_HEADER: "locked"})
    try:
        rec = await sess_mod.get_session(sid)
    except Exception:  # noqa: BLE001 — Redis 장애. 재인증 여부를 확인할 수 없으므로 거부한다
        rec = None
    if not await _fresh(db, user, rec, pol):
        raise HTTPException(status_code=403, detail="이 작업은 재인증이 필요합니다", headers={STEPUP_HEADER: "1"})


async def require_enroll_confirm(request: Request, db, user) -> None:
    """OTP 앱 등록 앞의 본인 확인.

    2단계 인증의 등록이 강제된 계정이 방금 로그인했으면 그 로그인을 본인 확인으로 인정한다. 이 계정은 등록을 완료할 때까지 다른 화면을
    사용할 수 없으므로, 재인증할 수 없는 계정(인증 시각을 전달하지 않는 외부 IdP 의 계정)은 로그인해도 아무 작업도 할 수 없게 된다.
    그 외에는 다른 보호 대상 작업과 같다.
    """
    pol = await get_policy(db)
    if not pol["enabled"]:
        return
    if sid := current_sid(request):
        try:
            rec = await sess_mod.get_session(sid)
        except Exception:  # noqa: BLE001 — 아래의 일반 판정이 거부한다
            rec = None
        at = int(rec.get("login_at") or 0) if isinstance(rec, dict) else 0
        if at and time.time() - at <= pol["window_minutes"] * 60 and security_policy.mfa_setup_required(
                await security_policy.get_policy_cached(db), user, sess_mod.session_amr(rec)):
            return
    await require_recent_mfa_for(request, db, user)


async def record(request: Request, db, user, sid: str, method: str, amr_add: list[str], *, response=None,
                 details: dict | None = None) -> bool:
    """본인 확인의 성공을 세션에 기록한다 — 세션 레코드 갱신, 쿠키 재서명, 감사 기록. 세션이 폐기·만료되었으면 False.

    method 는 실제로 사용한 수단이다(password·idp·totp·recovery·duo·duo_push·duo_passcode). amr_add 가 비어 있으면 2단계가 아닌
    재확인(비밀번호, 2단계를 인정하지 않는 IdP)이다.
    """
    from app.auth.router import session_cookie_payload, set_session_cookie

    try:
        rec = await sess_mod.update_session(sid, amr_add=amr_add)
    except Exception as e:  # noqa: BLE001
        logger.warning("[stepup] 세션 갱신 실패: %s", e)
        rec = None
    if rec is None:
        return False
    if response is not None and request.cookies.get(SESSION_COOKIE):
        set_session_cookie(response, sign_value(session_cookie_payload(user, sid, sess_mod.session_amr(rec),
                                                                       rec.get("mfa_at"))), int(rec.get("ttl") or 86400))
    await audit.log_action(db, user.id, "auth.stepup", "user", user.id, {"method": method, **(details or {})},
                           sess_mod.client_ip(request) or None)
    return True


# ── 엔드포인트 공통 ─────────────────────────────────────


async def _begin(request: Request, user: User) -> str:
    """재인증을 시도할 수 있는 세션인지 확인하고 sid 를 반환한다."""
    sid = current_sid(request)
    if not sid:
        raise HTTPException(status_code=400, detail="웹 로그인 세션에서만 재인증할 수 있습니다")
    await two_factor.raise_if_2fa_locked(user.id)
    return sid


async def _failed(request: Request, db, user: User, method: str, detail: str) -> HTTPException:
    """실패 1회를 집계하고 반환할 예외를 생성한다. 로그인 2단계와 같은 계정 단위 실패 횟수를 사용한다."""
    await security_policy.record_2fa_failure(user.id)
    await audit.log_action(db, user.id, "auth.stepup.fail", "user", user.id, {"method": method},
                           sess_mod.client_ip(request) or None)
    return await security_policy.two_factor_failed(user.id, detail)


async def _succeeded(request: Request, db, user: User, sid: str, method: str, amr_add: list[str],
                     body: dict | None = None) -> JSONResponse:
    await security_policy.clear_2fa_failures(user.id)
    resp = JSONResponse(body or {"ok": True})
    if not await record(request, db, user, sid, method, amr_add, response=resp):
        raise HTTPException(status_code=401, detail="세션이 만료되었습니다. 다시 로그인하십시오")
    return resp


async def _require_method(db, user: User, *names: str) -> list[str]:
    methods = (await user_methods(db, user))["methods"]
    if not any(n in methods for n in names):
        raise HTTPException(status_code=400, detail="이 계정에서 사용할 수 없는 확인 방법입니다")
    return methods


async def _duo_config(db, user: User) -> dict:
    cfg = await duo.get_config(db, reveal=True)
    if not await duo.applies(db, user, cfg):
        raise HTTPException(status_code=400, detail="이 계정에는 Duo 가 적용되지 않습니다")
    return cfg


def _unavailable(e: duo.DuoError) -> HTTPException:
    return HTTPException(status_code=503, detail=str(e))


# ── 엔드포인트 ─────────────────────────────────────────


@router.get("/status")
async def status(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    pol = await get_policy(db)
    m = await user_methods(db, user)
    sid = current_sid(request)
    try:
        rec = await sess_mod.get_session(sid) if sid else None
    except Exception:  # noqa: BLE001
        rec = None
    fresh = await _fresh(db, user, rec, pol)
    at = max(int(rec.get("mfa_at") or 0), int(rec.get("reauth_at") or 0)) if fresh else 0
    return {
        "enabled": pol["enabled"],
        "window_minutes": pol["window_minutes"],
        "fresh": fresh,
        "fresh_until": at + pol["window_minutes"] * 60 if at else None,
        "methods": m["methods"],
        "idps": m["idps"],
        "duo_down": m["duo_down"],
        "locked_seconds": await security_policy.check_2fa_lock(user.id),
        "remaining_attempts": await security_policy.remaining_2fa_attempts(user.id),
    }


class CodeBody(BaseModel):
    code: str


@router.post("/totp")
@limiter.limit("5/minute")
async def stepup_totp(request: Request, body: CodeBody, user: User = Depends(get_current_user),
                      db: AsyncSession = Depends(get_db)):
    """OTP 앱 코드 또는 복구 코드."""
    sid = await _begin(request, user)
    methods = await _require_method(db, user, "totp", "recovery")
    code = (body.code or "").strip()
    if "totp" in methods and pyotp.TOTP(user.totp_secret).verify(code.replace(" ", ""), valid_window=1):
        return await _succeeded(request, db, user, sid, "totp", ["otp", "mfa"])
    if "recovery" in methods and two_factor.consume(user, code):
        await db.commit()
        return await _succeeded(request, db, user, sid, "recovery", ["otp", "mfa"])
    raise await _failed(request, db, user, "totp", "인증 코드가 올바르지 않습니다")


class PasswordBody(BaseModel):
    password: str


@router.post("/password")
@limiter.limit("5/minute")
async def stepup_password(request: Request, body: PasswordBody, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """2단계 수단이 없는 계정의 비밀번호 재확인. 로그인과 같은 규칙으로 로컬 또는 디렉터리의 비밀번호를 확인한다."""
    sid = await _begin(request, user)
    await _require_method(db, user, "password")
    from app.auth import ldap_client
    from app.auth.password import verify_password
    from app.auth.router import local_password_allowed

    if user.password_hash and await local_password_allowed(db, user):
        ok = verify_password(body.password or "", user.password_hash)
    else:
        try:
            ok = bool(await ldap_client.authenticate_strict(db, user.username, body.password or ""))
        except ldap_client.LdapUnavailable:
            # 디렉터리 장애는 비밀번호 오류로 집계하지 않는다
            raise HTTPException(status_code=503, detail="디렉터리 서버에 연결할 수 없어 비밀번호를 확인하지 못했습니다")
    if not ok:
        pol = await security_policy.get_policy_cached(db)
        await security_policy.record_failure(pol, user.username, sess_mod.client_ip(request))
        raise await _failed(request, db, user, "password", "비밀번호가 올바르지 않습니다")
    return await _succeeded(request, db, user, sid, "password", [])


class DuoStartBody(BaseModel):
    return_to: str | None = None


@router.post("/duo/start")
@limiter.limit("10/minute")
async def stepup_duo_start(request: Request, body: DuoStartBody, response: Response,
                           user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """Duo 화면(Universal Prompt)으로 이동하는 재인증. 콜백은 로그인과 공용이다(app/auth/duo_router.py)."""
    from app.auth.duo_router import bind_flow
    from app.auth.router import safe_local_redirect

    sid = await _begin(request, user)
    cfg = await _duo_config(db, user)
    try:
        url, state = await duo.start(cfg, user, {"purpose": "stepup", "sid": sid,
                                                 "redirect": safe_local_redirect(body.return_to or "/")})
    except duo.DuoError as e:
        raise _unavailable(e)
    bind_flow(request, response, state)
    return {"auth_url": url}


@router.post("/duo/push")
@limiter.limit("5/minute")
async def stepup_duo_push(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    sid = await _begin(request, user)
    cfg = await _duo_config(db, user)
    try:
        return {"txid": await duo.push_start(cfg, user, sess_mod.client_ip(request) or None, sid)}
    except duo.DuoError as e:
        raise _unavailable(e)


@router.get("/duo/push/{txid}")
@limiter.limit("60/minute")
async def stepup_duo_push_status(request: Request, txid: str, user: User = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)):
    sid = await _begin(request, user)
    cfg = await _duo_config(db, user)
    try:
        st = await duo.push_status(cfg, txid, sid)
    except duo.DuoError as e:
        if e.reason == "push_unknown":
            raise HTTPException(status_code=400, detail=str(e))
        raise _unavailable(e)
    if st["waiting"]:
        return {"state": "waiting"}
    if st["timeout"]:
        return {"state": "timeout"}        # 응답하지 않은 것은 실패 횟수에 집계하지 않는다
    if not st["success"]:
        await _failed(request, db, user, "duo_push", "")
        return {"state": "denied", "remaining_attempts": await security_policy.remaining_2fa_attempts(user.id)}
    return await _succeeded(request, db, user, sid, "duo_push", ["duo", "swk", "mfa"], {"state": "allow"})


@router.post("/duo/passcode")
@limiter.limit("5/minute")
async def stepup_duo_passcode(request: Request, body: CodeBody, user: User = Depends(get_current_user),
                              db: AsyncSession = Depends(get_db)):
    """푸시가 도착하지 않을 때 사용하는 Duo Mobile 패스코드."""
    sid = await _begin(request, user)
    cfg = await _duo_config(db, user)
    try:
        ok = await duo.passcode_check(cfg, user, body.code, sess_mod.client_ip(request) or None)
    except duo.DuoError as e:
        raise _unavailable(e)
    if not ok:
        raise await _failed(request, db, user, "duo_passcode", "Duo Mobile 패스코드가 올바르지 않습니다")
    return await _succeeded(request, db, user, sid, "duo_passcode", ["duo", "otp", "mfa"])
