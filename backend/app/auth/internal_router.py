"""내부 서비스 전용 자격증명 검증 API.

ws-ldap 이 LDAP simple bind 를 처리하려면 비밀번호 검증이 필요하다. 그러나
ws-ldap 에 password_hash 읽기 권한을 부여하면 **해시가 두 서비스에 분산된다.** 해시를
처리하는 코드는 한 곳에 두는 것이 적절하다:

  * Argon2 재해시(verify_and_upgrade)가 본 모듈에서만 수행된다 — ws-ldap 이 직접
    검증하면 로그인 시마다 수행해야 할 해시 업그레이드가 LDAP 경로에서 누락된다.
  * passlib 설정이 두 서비스에 복제되면 시간 경과에 따라 불일치가 발생한다.

따라서 ws-ldap 은 본 엔드포인트를 호출하고, 해시는 backend 외부로 전달되지 않는다.

접근 통제는 2중이다:
  1. nginx 가 /api/internal/ 을 외부에 노출하지 않는다(도커 네트워크 전용).
  2. INTERNAL_API_KEY 상수시간 비교.
"""

# 주의: from __future__ import annotations 사용 금지.
#   PEP 563 에 의해 애노테이션이 문자열화되면 FastAPI 가 Pydantic 본문 모델을 인식하지
#   못하고 쿼리 파라미터로 오인한다(422 {"loc":["query","body"]}).
import asyncio
import hmac
import logging

from fastapi import APIRouter, Form, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession
from fastapi import Depends

from app.auth import protocol_guard, security_policy
from app.auth.password import verify_and_upgrade
from app.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.rate_limit import limiter


async def _local_password_allowed(db, user) -> bool:
    # 로그인과 동일한 규칙(app.auth.router.local_password_allowed) — 순환 import 회피를 위해 지연 임포트한다
    from app.auth.router import local_password_allowed

    return await local_password_allowed(db, user)

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/api/internal", tags=["internal"])


def _require_internal_key(key: str | None) -> None:
    expected = getattr(settings, "internal_api_key", "") or ""
    if not expected:
        # 키 미설정 시 내부 API 전체를 차단한다(기본 비활성).
        raise HTTPException(status_code=404, detail="Not found")
    if not key or not hmac.compare_digest(key, expected):
        raise HTTPException(status_code=401, detail="Invalid internal key")


class VerifyRequest(BaseModel):
    username: str
    password: str
    # LDAP 은 2FA 챌린지를 수행할 수 없다. FreeIPA 등의 관행에 따라 비밀번호 뒤에
    # OTP 를 덧붙여 전송하면 여기서 분리하여 검증한다.
    allow_totp_suffix: bool = True


class VerifyResponse(BaseModel):
    ok: bool
    user_id: str | None = None
    username: str | None = None
    display_name: str | None = None
    email: str | None = None
    is_admin: bool = False
    # 2FA 사용자의 OTP 누락·불일치를 호출자가 구분할 수 있도록 한다.
    reason: str | None = None


@router.post("/verify-credentials", response_model=VerifyResponse)
@limiter.limit("30/minute", key_func=protocol_guard.rate_limit_key)
async def verify_credentials(
    request: Request,
    body: VerifyRequest,
    x_internal_key: str | None = Header(None, alias="X-Internal-Key"),
    db: AsyncSession = Depends(get_db),
) -> VerifyResponse:
    _require_internal_key(x_internal_key)

    # 접속 IP 는 ws-ldap 이 전달한 LDAP 클라이언트 주소이다(대개 여러 사용자를 대리하는 응용 서버). 계정 잠금은
    # 사용자 키만 사용하고, 접속 IP 기준 차단은 관리자가 활성화한 경우(auth.ldap_ip_fail_limit)에만 적용한다.
    ip = protocol_guard.client_ip(request)
    guarded = not protocol_guard.trusted(ip)
    pol = await security_policy.get_policy_cached(db)
    if guarded and (await protocol_guard.ip_blocked(pol, ip, "ldap")
                    or await security_policy.check_lockout(pol, body.username, "")):
        return VerifyResponse(ok=False, reason="locked")

    async def _failed(reason: str) -> VerifyResponse:
        if guarded:
            await security_policy.record_failure(pol, body.username, "")
            await protocol_guard.record_ip_failure(pol, ip, "ldap")
        return VerifyResponse(ok=False, reason=reason)

    user = (
        await db.execute(
            select(User).where(User.username == body.username)
        )
    ).scalar_one_or_none()
    # 사용자 없음/비활성/로컬 비밀번호 없음을 구분하여 응답하지 않는다(계정 존재 여부 유출 방지).
    # 외부 디렉터리(LDAP) 계정은 잔존하는 구 로컬 해시로 인증하지 않는다(로그인과 동일한 규칙).
    # 2단계 인증 필수 대상이면서 OTP 앱이 없는 계정과 Duo 필수 계정도 계정 비밀번호로 인증하지 않는다(protocol_guard).
    if (not user or not user.is_active or not user.password_hash or not await _local_password_allowed(db, user)
            or not await protocol_guard.account_password_permitted(db, pol, user)):
        return await _failed("invalid_credentials")

    secret = body.password
    otp = ""
    if user.totp_secret and body.allow_totp_suffix:
        # 끝 6자리가 숫자이면 OTP 로 간주하여 분리한다. 분리에 실패해도 그대로 검증을
        # 시도하므로, OTP 를 덧붙이지 않은 경우에는 비밀번호 검증 단계에서 거부된다.
        if len(secret) > 6 and secret[-6:].isdigit():
            secret, otp = secret[:-6], secret[-6:]

    # argon2 는 의도적으로 느린 해시(수십 ms·19MiB)이므로 이벤트 루프를 차단하지 않도록 스레드에서 수행한다
    ok, new_hash = await asyncio.to_thread(verify_and_upgrade, secret, user.password_hash)
    if not ok:
        return await _failed("invalid_credentials")
    if new_hash:
        user.password_hash = new_hash  # Argon2 재해시는 본 위치에서만 수행
        await db.commit()

    if user.totp_secret:
        # 2단계 실패 횟수는 웹 로그인과 같은 계정 단위 예산을 쓴다(OTP 분산 대입 차단)
        if await security_policy.check_2fa_lock(user.id):
            return VerifyResponse(ok=False, reason="locked")
        if not otp:
            return VerifyResponse(ok=False, reason="totp_required")
        import pyotp

        if not pyotp.TOTP(user.totp_secret).verify(otp, valid_window=1):
            await security_policy.record_2fa_failure(user.id)
            return await _failed("totp_invalid")
        await security_policy.clear_2fa_failures(user.id)

    await security_policy.clear_failures(body.username)
    return VerifyResponse(
        ok=True,
        user_id=user.id,
        username=user.username,
        display_name=user.display_name or user.username,
        email=user.email or "",
        is_admin=bool(user.is_admin),
    )


def _temporary(wait: int) -> PlainTextResponse:
    """일시 거부 — dovecot lua 는 429 를 내부 오류로 반환하여 메일 앱이 비밀번호를 다시 묻지 않게 한다."""
    return PlainTextResponse("TEMP", status_code=429, headers={"Retry-After": str(max(1, int(wait)))})


async def _service_mailbox_login(db, pol, address: str, password: str, ip: str | None) -> PlainTextResponse:
    """사용자에 속하지 않는 사서함(noreply 등)의 로그인. ip 가 None 이면 실패를 집계하지 않는다(내부 주소)."""
    from app.mail import directory

    if ip and (wait := await security_policy.check_lockout(pol, address, "")):
        return _temporary(wait)
    # 시스템 메일의 계정(.env)은 비밀번호를 교체했을 때 디렉터리의 해시와 달라질 수 있으므로 .env 의 값도 인정한다
    route = await directory.service_mailbox(db, address)
    env_ok = (address == directory.norm(settings.smtp_user) and bool(settings.smtp_password)
              and hmac.compare_digest(password.encode(), settings.smtp_password.encode()))
    if route is not None and (env_ok or await asyncio.to_thread(directory.verify_mailbox_password, route.password_hash, password)):
        await security_policy.clear_failures(address)
        return PlainTextResponse("OK")
    if ip:
        await security_policy.record_failure(pol, address, "")
        await protocol_guard.record_ip_failure(pol, ip)
    return PlainTextResponse("DENY", status_code=403)


@router.post("/mail-auth")
@limiter.limit("60/minute", key_func=protocol_guard.rate_limit_key)
async def mail_auth(
    request: Request,
    email: str = Form(...),
    password: str = Form(...),
    x_internal_key: str | None = Header(None, alias="X-Internal-Key"),
    db: AsyncSession = Depends(get_db),
):
    """dovecot 이 IMAP/SMTP 로그인마다 호출한다.

    메일 비밀번호를 별도로 보관하여 동기화하는 대신, 여기서 워크스페이스
    비밀번호를 직접 검증한다. 따라서 동기화 대상이 없다 — 비밀번호를 변경하면
    즉시 메일에도 새 비밀번호가 적용된다.

    응답은 dovecot 의 lua 스크립트가 처리하기 쉽도록 최소한으로 유지한다.
      200 OK    인증 성공
      403 NO    판단하지 않음 — 다음 passdb(메일서버 계정 파일)가 이어서 검증한다. 워크스페이스 사용자가 아닌 공용·
                시스템 사서함, 메일서버에 직접 지정한 비밀번호를 사용하는 사서함이 이에 해당한다
      403 DENY  거부 확정 — 계정 파일로 넘기지 않는다. 정지된 계정, 비밀번호는 맞으나 OTP 가 없거나 틀린 경우,
                2단계 인증 필수 정책에 해당하는 경우. 계정 파일에는 비밀번호 변경 시 동기화한 동일 비밀번호가 있으므로
                넘기면 정지·2단계 인증이 메일에서 우회된다. 삭제된 사용자의 사서함도 계정 파일에 이전 비밀번호가 남아 있으므로
                거부한다
      429 TEMP  접속 IP 차단·계정 잠금 중 — 비밀번호를 검증하지 않는다(app/auth/protocol_guard.py)

    메일 디렉터리 방식(X-Mail-Directory: on — 메일서버가 실제로 동작하는 방식)에서는 계정 파일이 없으므로 NO 도 거부이며,
    서비스 사서함의 비밀번호를 여기서 검증한다. 판정하지 못한 로그인은 모두 실패로 집계한다.
    """
    _require_internal_key(x_internal_key)
    from app.mail import directory

    final = (request.headers.get("x-mail-directory") or "").strip().lower() == "on"

    # 본문은 폼 인코딩으로 수신한다. dovecot 의 lua 스크립트가 JSON 을 생성하려면
    # 백슬래시 이스케이프가 필요한데, 해당 백슬래시는 쉘 heredoc 을 여러 겹 거치면서
    # 소실되기 쉽다. 퍼센트 인코딩은 백슬래시를 사용하지 않아 해당 문제가 없다.
    email = (email or "").strip().lower()
    undecided = PlainTextResponse("NO", status_code=403)
    denied = PlainTextResponse("DENY", status_code=403)
    if not email or not password:
        return undecided

    if final and not await directory.ready(db):
        return _temporary(30)       # 계정을 가져오기 전 — 비밀번호 오류로 응답하지 않는다

    # 내부 주소(backend 의 웹메일·시스템 메일)는 차단·잠금의 집계·판정에서 제외한다. 접속 IP 를 모르는 경우(이전 버전의
    # lua)도 제외한다 — 웹메일 접속과 구분할 수 없어, 집계하면 웹메일을 사용하는 것만으로 계정이 잠긴다.
    ip = protocol_guard.client_ip(request)
    guarded = bool(ip) and not protocol_guard.trusted(ip)
    pol = await security_policy.get_policy_cached(db)
    if guarded and (wait := await protocol_guard.ip_blocked(pol, ip)):
        return _temporary(wait)

    # 로그인 이름은 사서함 주소이다. 계정 파일 방식에서는 사서함 주소가 기록되지 않은 기존 계정을 이메일로 조회한다
    # (directory.builtin_address 와 같은 기준). 사서함 주소가 따로 있는 계정은 그 주소로만 로그인한다
    rows = (await db.execute(select(User).where(func.lower(User.mail_address) == email))).scalars().all()
    if not rows and not final:
        rows = (await db.execute(
            select(User).where(func.lower(User.email) == email, User.mail_address.is_(None)).limit(2))).scalars().all()
    if len(rows) > 1:
        logger.warning("[mail-auth] 같은 메일 주소의 계정이 둘 이상이라 판정하지 않음: %s", email)
    user = rows[0] if len(rows) == 1 else None
    if user is None and final:
        return await _service_mailbox_login(db, pol, email, password, ip if guarded else None)
    if user is None:
        if await directory.is_retired(db, email):
            return denied
        return undecided            # 공용·시스템 사서함 — 계정 파일이 검증하므로 실패로 집계하지 않는다
    if guarded and (wait := await security_policy.check_lockout(pol, user.username, "")):
        return _temporary(wait)

    async def _failed(resp: PlainTextResponse) -> PlainTextResponse:
        if guarded:
            await security_policy.record_failure(pol, user.username, "")
            await protocol_guard.record_ip_failure(pol, ip)
        return resp

    if not user.is_active:
        return await _failed(denied)

    # 앱 비밀번호(설정 › 연결된 앱) — 메일 앱용 별도 비밀번호. 2단계 인증 사용자도 OTP 없이 사용한다.
    from app.auth.me_security import verify_app_password
    if await verify_app_password(db, user, password, "mail"):
        await security_policy.clear_failures(user.username)
        return PlainTextResponse("OK")
    if not user.password_hash:
        if final:
            return await _failed(denied)
        return undecided            # 외부 디렉터리 계정 등 — 메일서버에 직접 지정한 비밀번호를 사용할 수 있다

    secret = password
    otp = ""
    if user.totp_secret and len(secret) > 6 and secret[-6:].isdigit():
        # 메일 클라이언트는 2FA 입력을 요구할 수 없다. LDAP 경로와 동일한 관행으로,
        # 비밀번호 뒤에 OTP 6자리를 덧붙이는 방식만 허용한다.
        secret, otp = secret[:-6], secret[-6:]

    # argon2 는 의도적으로 느린 해시(수십 ms·19MiB)이므로 이벤트 루프를 차단하지 않도록 스레드에서 수행한다
    ok, new_hash = await asyncio.to_thread(verify_and_upgrade, secret, user.password_hash)
    if not ok and otp:
        # 6자리 숫자로 끝나는 비밀번호를 OTP 없이 입력한 경우 — 비밀번호가 맞으면 아래에서 OTP 누락으로 거부한다
        ok, new_hash = await asyncio.to_thread(verify_and_upgrade, password, user.password_hash)
        otp = "" if ok else otp
    # 외부 디렉터리(LDAP)로 전환된 계정의 이전 로컬 비밀번호는 허용하지 않는다(로그인과 동일한 규칙)
    if not await _local_password_allowed(db, user):
        return await _failed(denied) if ok or final else undecided
    if not ok:
        return await _failed(undecided)
    if not await protocol_guard.account_password_permitted(db, pol, user):
        return await _failed(denied)
    if new_hash:
        user.password_hash = new_hash
        await db.commit()

    if user.totp_secret:
        # 2단계 실패 횟수는 웹 로그인과 같은 계정 단위 예산을 쓴다(OTP 분산 대입 차단)
        if wait := await security_policy.check_2fa_lock(user.id):
            return _temporary(wait)
        if not otp:
            return await _failed(denied)
        import pyotp

        if not pyotp.TOTP(user.totp_secret).verify(otp, valid_window=1):
            await security_policy.record_2fa_failure(user.id)
            return await _failed(denied)
        await security_policy.clear_2fa_failures(user.id)

    await security_policy.clear_failures(user.username)
    return PlainTextResponse("OK")


@router.get("/mail-directory/lookup")
async def mail_directory_lookup(
    map: str,  # noqa: A002 — Postfix 의 표 이름과 같은 용어
    key: str,
    x_internal_key: str | None = Header(None, alias="X-Internal-Key"),
    db: AsyncSession = Depends(get_db),
):
    """메일서버가 주소를 판정할 때 호출한다(Postfix 의 socketmap 데몬, Dovecot 의 userdb).

    map: domain | mailbox | alias | sender | user. 응답은 {"found": bool, "value": ...} 이다. 계정 파일을 가져오기 전에는
    503 으로 응답하여 메일서버가 일시 오류(451)로 처리하게 한다. 수신 메일마다 호출되므로 속도 제한을 적용하지 않는다.
    """
    _require_internal_key(x_internal_key)
    from app.mail import directory

    lookup = {"domain": directory.lookup_domain, "mailbox": directory.lookup_mailbox, "alias": directory.lookup_alias,
              "sender": directory.lookup_sender, "user": directory.lookup_user}.get(map)
    if lookup is None:
        raise HTTPException(status_code=400, detail="unknown map")
    if not await directory.ready(db):
        raise HTTPException(status_code=503, detail="mail directory is not imported")
    value = await lookup(db, key[:320])
    return {"found": value is not None, "value": value}


class SessionRevokeRequest(BaseModel):
    sid: str
    user_id: str


@router.post("/sessions/revoke")
async def revoke_session_internal(body: SessionRevokeRequest, x_internal_key: str | None = Header(None, alias="X-Internal-Key")):
    """ws-sso 의 SAML 단일 로그아웃 — 해당 세션을 종료한다(OIDC 백채널 로그아웃도 함께 전송된다). 세션의 소유자가 다르면 거부한다."""
    _require_internal_key(x_internal_key)
    from app.auth import sessions as sess_mod

    try:
        rec = await sess_mod.get_session(body.sid)
    except Exception as e:  # noqa: BLE001
        logger.warning("[internal] 세션 조회 실패: %s", e)
        return {"ok": False}
    if rec is None:
        return {"ok": True}         # 이미 종료되었다
    if rec.get("user_id") != body.user_id:
        return {"ok": False}
    return {"ok": await sess_mod.revoke_session(body.sid)}


class SessionCheckRequest(BaseModel):
    cookie: str


@router.post("/sessions/check")
async def check_session_internal(
    body: SessionCheckRequest,
    x_internal_key: str | None = Header(None, alias="X-Internal-Key"),
    db: AsyncSession = Depends(get_db),
):
    """ws-sso(SAML IdP)가 ws_session 쿠키의 유효성을 backend 와 같은 규칙으로 판정받는다.

    서명·token_version·sid 레지스트리(Redis 장애 시 fail-open)·유휴 로그아웃(deps.verify_session_data)에 더해
    2단계 인증 등록 강제 대상 여부(security_policy.mfa_setup_required)를 반환한다. 규칙을 ws-sso 에 복제하면 한쪽에서
    종료한 세션이 다른 쪽에서 유효한 상태로 남는다. SAML 요청마다 호출되므로 속도 제한을 적용하지 않는다(내부 키 필수).

    응답: {"valid": true, "user_id", "sid", "mfa_setup_required", "mfa"}. mfa 는 세션이 2단계 인증을 거쳤는지 여부이다. 무효이면 {"valid": false}.
    """
    _require_internal_key(x_internal_key)
    from app.auth.deps import SessionInvalid, session_amr, unsign_value, verify_session_data

    data = unsign_value(body.cookie or "")
    if not data:
        return {"valid": False}
    try:
        user, sid, rec, pol = await verify_session_data(db, data)
    except SessionInvalid:
        return {"valid": False}
    return {"valid": True, "user_id": user.id, "sid": sid,
            "mfa_setup_required": bool(security_policy.mfa_setup_required(pol, user, session_amr(rec, data))),
            "mfa": "mfa" in session_amr(rec, data)}
