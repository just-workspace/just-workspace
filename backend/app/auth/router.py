"""Auth API routes: login, me, logout, register, profile, password management, 2FA."""

import hashlib
import logging
import secrets
from datetime import datetime, timezone
from pathlib import Path

import pyotp
from fastapi import APIRouter, Cookie, Depends, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, Response
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.rate_limit import limiter
from app.auth.deps import (
    SESSION_COOKIE,
    SESSION_MAX_AGE_DEFAULT,
    SESSION_MAX_AGE_REMEMBER,
    get_current_user,
    get_session_max_age_default,
    get_session_max_age_remember,
    sign_value,
    unsign_value,
)
from app.auth import password_policy
from app.auth.password import hash_password, verify_and_upgrade, verify_password
from app.auth.oauth_store import revoke_user_refresh_tokens
from app.admin.settings import builtin_mailserver_enabled
from app.auth.schemas import (
    ChangePasswordRequest,
    ForgotPasswordRequest,
    LoginRequest,
    ProfileUpdateRequest,
    RegisterRequest,
    ResendVerificationRequest,
    ResetPasswordRequest,
    TwoFactorDisableRequest,
    TwoFactorEnableRequest,
    TwoFactorVerifyRequest,
    UserResponse,
)

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/api/auth", tags=["auth"])


# ── Helper: session cookie response ──────────────────────────


def _is_web_origin(request: Request) -> bool:
    """요청이 본 서비스의 웹 화면(동일 출처)에서 왔는지 여부 — Origin(없으면 Referer)이 APP_URL 또는 요청 Host 와 동일한지 확인한다."""
    from urllib.parse import urlsplit

    raw = request.headers.get("origin") or request.headers.get("referer") or ""
    try:
        p = urlsplit(raw)
    except ValueError:
        return False
    if not p.scheme or not p.netloc:
        return False
    origin = f"{p.scheme.lower()}://{p.netloc.lower()}"
    try:
        a = urlsplit(settings.app_url)
        mine = {f"{a.scheme.lower()}://{a.netloc.lower()}"}
    except ValueError:
        mine = set()
    host = (request.headers.get("host") or "").lower()
    if host:
        mine |= {f"https://{host}", f"http://{host}"}
    return origin in mine


async def _session_response(
    request: Request,
    user: User,
    body: dict | None = None,
    max_age: int = SESSION_MAX_AGE_DEFAULT,
    response: Response | None = None,
    *,
    amr: list[str] | None = None,
    mfa_at: int | None = None,
    login_at: int | None = None,
) -> Response:
    """세션을 발급하고 쿠키를 설정한 응답을 반환한다. response 를 지정하면(리다이렉트 등) 그 응답에 쿠키만 설정한다."""
    from app.auth import sessions as sess_mod
    ip = sess_mod.client_ip(request)
    hostname = await sess_mod.resolve_hostname(ip)
    ua = request.headers.get("user-agent", "")
    sid = await sess_mod.create_session(user.id, ip, hostname, ua, max_age, amr=amr, mfa_at=mfa_at, login_at=login_at)
    session_data = sign_value(session_cookie_payload(user, sid, amr, mfa_at))
    # 접속 로그(AccessLogMiddleware)는 요청 쿠키에서 사용자를 조회하는데, 로그인 요청에는 아직 쿠키가 없다.
    # 방금 세션이 발급된 사용자를 요청 상태에 기록하여 관리 대시보드 "최근 로그인"이 누락되지 않게 한다.
    try:
        request.state.login_user_id = user.id
        request.state.login_sid = sid
    except Exception:  # noqa: BLE001 — 테스트용 가짜 요청 등 state 가 없는 경우
        pass
    if response is None:
        # 번들 SPA 앱(cross-origin, 쿠키 불가)용: 동일 서명값을 토큰으로도 반환 → Bearer 사용.
        # 웹(본 서비스 출처에서 온 요청)은 httpOnly 쿠키만 사용 — 본문에 토큰을 포함하지 않는다(스크립트가 세션값을 읽지 못하도록).
        out = dict(body or {"status": "ok"})
        if not _is_web_origin(request):
            out["token"] = session_data
        response = JSONResponse(content=out)
    set_session_cookie(response, session_data, max_age)
    return response


def session_cookie_payload(user: User, sid: str, amr: list[str] | None = None, mfa_at: int | None = None) -> dict:
    """서명 세션값의 내용. amr(인증 방식)·mt(마지막 2단계 인증 시각)가 없는 이전 쿠키는 ["pwd"]·0 으로 해석한다."""
    data = {"user_id": user.id, "tv": user.token_version, "sid": sid, "amr": list(amr or ["pwd"])}
    if mfa_at:
        data["mt"] = int(mfa_at)
    return data


def set_session_cookie(response: Response, session_data: str, max_age: int) -> None:
    is_https = settings.app_url.startswith("https://")
    response.set_cookie(
        SESSION_COOKIE,
        session_data,
        httponly=True,
        secure=is_https,
        samesite="lax",
        max_age=max_age,
        path="/",
    )


async def finalize_login(
    request: Request, db: AsyncSession, user: User, *, remember_me: bool, amr: list[str], details: dict | None = None,
    break_glass: bool = False, notice: str | None = None, response: Response | None = None,
) -> Response:
    """1·2차 인증을 마친 사용자에게 세션을 발급한다. 비밀번호·외부 IdP·OTP 앱·Duo 로그인이 모두 이 함수로 끝난다.

    notice 는 로그인 직후 한 번 표시할 안내(duo_failopen·break_glass)이며 응답 본문에 포함한다.
    """
    import time

    from app.auth import mfa, security_policy
    from app.auth import sessions as sess_mod

    user.last_login_at = datetime.now(timezone.utc)
    # 로그인 성공 기록 — 로그인 시각 갱신과 동일한 커밋
    _stage_self_audit(db, request, user, "auth.login", {"amr": amr, **(details or {})})
    await db.commit()
    if user.is_admin:
        # 웹의 최초 설정을 완료하지 않고 이탈한 신규 설치 — 유예가 지났으면 관리자 2단계 필수를 기록한다
        try:
            if await security_policy.apply_pending_install_2fa(db):
                await db.commit()
                security_policy.invalidate_cache()
        except Exception as e:  # noqa: BLE001 — 기본값의 기록 실패가 로그인을 막지 않는다
            logger.warning("[auth] 신규 설치의 2단계 인증 기본값을 기록하지 못했습니다: %s", type(e).__name__)
            await db.rollback()
            await db.refresh(user)
    ip = sess_mod.client_ip(request)
    await security_policy.note_login_device(
        await security_policy.get_policy_cached(db), user, request.headers.get("user-agent", ""), ip)
    max_age = await (get_session_max_age_remember if remember_me else get_session_max_age_default)(db)
    resp = await _session_response(
        request, user, {"status": "ok", "notice": notice} if notice else None, max_age, response,
        amr=amr, mfa_at=int(time.time()) if mfa.is_mfa(amr) else None, login_at=int(time.time()),
    )
    if break_glass:
        await mfa.record_break_glass_session(user, request.state.login_sid, ip)
    return resp


# ── POST /api/auth/login ─────────────────────────────────────


TEMP_TOKEN_MAX_AGE = 300  # 5 minutes for 2FA temp tokens


async def _ldap_link_verdict(db: AsyncSession, user: User, dn: str | None) -> str | None:
    """디렉터리 항목(dn)으로 인증한 사람을 기존 워크스페이스 계정 user 로 받을 수 있으면 None, 아니면 거부 사유.

    - 관리자가 그 계정에 이 DN 을 지정해 둔 경우(external_id 일치) — 허용. 로컬 계정(관리자 포함)을 LDAP 로 전환하는
      유일한 경로이며 서버에서 `python -m app.cli link-ldap` 으로 지정한다.
    - 이미 LDAP 계정 — 연결된 DN 이 같거나 비어 있으면(DN 기록 이전 계정) 허용한다. 다르면 조직 단위 이동으로 확인된
      경우(항목 이름이 같고 이전 DN 이 디렉터리에 더 이상 없음)에만 허용한다. 이전 DN 이 남아 있으면 다른 사람의 항목이다.
    - 그 밖의 로컬 계정 — 거부한다. 사용자명만 같다는 사실은 같은 사람이라는 근거가 아니다. 허용하면 디렉터리에 같은 이름의
      항목을 둔 사람이 로컬 계정을 넘겨받고, 반대로 이름을 선점해 가입한 사람이 디렉터리 사용자의 계정을 공유하게 된다.
      이 배포판의 로컬 계정은 최초 관리자를 제외하면 전부 자가 가입 계정이므로 자동 연결 설정은 두지 않는다.
    """
    from app.auth import ldap_client

    if ldap_client.same_dn(user.external_id, dn):
        return None
    if is_local_account(user):
        return "local_account"
    if not (user.external_id or "").strip() or not dn:
        return None
    if ldap_client.same_rdn(user.external_id, dn) and await ldap_client.dn_absent(db, user.external_id):
        return None
    return "dn_mismatch"


async def _ldap_email_usable(db: AsyncSession, username: str, email: str, *, exclude_user_id: str | None) -> bool:
    """디렉터리의 mail 값을 users.email 에 반영할 수 있는지 여부.

    users.email 은 메일 로그인(mail-auth)이 사서함을 결정하는 값이고 OIDC 제공자가 email_verified=true 로 내보내는
    값이다. 다른 사용자의 주소, 시스템 발송 주소, 이미 존재하는 다른 사서함(공용·보존 사서함)과 겹치면 반영하지 않는다.
    자기 이름의 주소(<사용자명>@<기본 도메인>)는 관리자가 사서함을 미리 만들어 두는 절차가 있으므로 사서함이 있어도 허용한다.
    """
    from email.utils import parseaddr
    from sqlalchemy import func

    e = (email or "").strip().lower()
    local, _, domain = e.partition("@")
    if not local or not domain:
        return False
    q = select(User.id).where(func.lower(User.email) == e)
    if exclude_user_id:
        q = q.where(User.id != exclude_user_id)
    if (await db.execute(q)).first() is not None:
        return False
    ours = domain == (settings.domain or "").strip().lower()
    if ours and local in RESERVED_USERNAMES:
        return False
    try:
        from app.admin.settings import get_smtp_config
        cfg = await get_smtp_config(db)
        if e in {parseaddr(v or "")[1].strip().lower() for v in (cfg.user, cfg.from_addr)}:
            return False
        if await builtin_mailserver_enabled(db):
            from app.admin.router import mailbox_exists
            from app.mail.directory import address_conflict, directory_on

            own = ours and local == username
            conflict = await address_conflict(db, e, exclude_user_id=exclude_user_id)
            if conflict in ("alias", "retired") or (conflict == "mailbox" and not (own and not directory_on())):
                return False
            return own or not await mailbox_exists(e)
    except Exception as err:  # noqa: BLE001 — 확인할 수 없으면 반영하지 않는다(다음 로그인에서 다시 판정)
        logger.warning("[ldap] 메일 주소 확인 실패(%s): %s", e, err)
        return False
    return True


async def _find_ldap_user(db: AsyncSession, typed: str, dn: str | None) -> tuple[User | None, bool]:
    """로그인 이름으로 기존 계정을 조회한다 — (계정, 모호함 여부).

    디렉터리는 대소문자를 구분하지 않으므로 워크스페이스에서도 대소문자를 무시하고 조회한다. 이전 버전은 구분하여
    조회했으므로 한 사람의 계정이 대소문자만 다르게 둘 이상 있을 수 있다. 우선순위는 DN 일치 → 입력한 이름과 정확히
    일치 → 소문자 이름 → 후보가 하나뿐인 경우이며, 기존에 로그인하던 계정이 바뀌지 않도록 입력한 이름을 먼저 본다.
    """
    from sqlalchemy import func

    from app.auth import ldap_client

    uname = typed.lower()
    rows = list((await db.execute(
        select(User).where(func.lower(User.username) == uname).order_by(User.created_at)
    )).scalars().all())
    if not rows:
        return None, False
    rows.sort(key=lambda u: (u.username != typed, u.username != uname))      # 안정 정렬 — 나머지는 가입 순
    for u in rows:
        if ldap_client.same_dn(u.external_id, dn):
            return u, False
    if rows[0].username in (typed, uname) or len(rows) == 1:
        return rows[0], False
    return None, True


async def _try_ldap_login(db: AsyncSession, username: str, password: str):
    """LDAP/AD 폴백 — 성공 시 User(find-or-create) 반환, 아니면 None. (로컬 인증 실패 시에만 호출)"""
    from app.admin import audit
    from app.auth import ldap_client
    try:
        if not await ldap_client.is_enabled(db):
            return None
        attrs = await ldap_client.authenticate(db, username, password)
    except Exception:
        return None
    if not attrs:
        return None
    typed = (username or "").strip()
    uname = typed.lower()
    dn = attrs.get("dn")
    user, ambiguous = await _find_ldap_user(db, typed, dn)
    if ambiguous:
        logger.warning("[ldap] 대소문자만 다른 계정이 여럿이라 연결하지 않음: %s", uname)
        return None
    email = str(attrs.get("email") or "").strip()
    if user is None:
        if not await ldap_client.auto_provision(db):
            return None
        if email and not await _ldap_email_usable(db, uname, email, exclude_user_id=None):
            logger.warning("[ldap] 디렉터리 이메일이 기존 주소와 겹쳐 반영하지 않음: %s", uname)
            email = ""
        user = User(
            username=uname,
            email=email or f"{uname}@ldap.local",
            display_name=attrs.get("name") or uname,
            password_hash=None, auth_source="ldap",
            external_id=dn, is_active=True, email_verified=True,
        )
        db.add(user)
        await db.flush()
        # 계정 생성 기록 — 생성과 동일한 커밋(2단계 인증이 남은 로그인에서도 계정과 기록이 함께 남는다)
        audit.stage_action(db, None, "user.create", "user", user.id,
                           {"username": uname, "source": "ldap_jit", "dn": dn})
        await _assign_directory_mailbox(db, user)
        await db.commit()
        return user

    refused = await _ldap_link_verdict(db, user, dn)
    if refused:
        logger.warning("[ldap] 기존 계정 '%s' 에 연결하지 않음(%s) — 같은 사람이면 서버에서 "
                       "python -m app.cli link-ldap 으로 DN 을 지정하십시오", user.username, refused)
        await audit.log_action(db, None, "auth.ldap.link_refused", "user", user.id,
                               {"username": user.username, "reason": refused, "dn": dn})
        return None
    if email and email.lower() != (user.email or "").strip().lower():
        if await _ldap_email_usable(db, user.username.lower(), email, exclude_user_id=user.id):
            user.email = email
        else:
            logger.warning("[ldap] 디렉터리 이메일이 다른 주소와 겹쳐 반영하지 않음: %s", user.username)
    if attrs.get("name"):
        user.display_name = attrs["name"]
    if is_local_account(user) or not ldap_client.same_dn(user.external_id, dn):
        audit.stage_action(db, None, "auth.ldap.link", "user", user.id,
                           {"username": user.username, "dn": dn, "previous_dn": user.external_id,
                            "converted": is_local_account(user)})
    user.auth_source = "ldap"
    user.external_id = dn or user.external_id
    await _assign_directory_mailbox(db, user)
    await db.commit()
    return user


async def _assign_directory_mailbox(db: AsyncSession, user: User) -> None:
    """디렉터리(LDAP) 계정의 사서함 — 메일 디렉터리 방식에서 이메일이 <사용자명>@<DOMAIN> 일 때만 부여한다.

    계정 파일 방식(off)에서는 관리자가 메일서버에 직접 등록하는 기존 절차를 유지한다. 실패해도 로그인은 계속한다.
    """
    from app.mail import directory

    if not directory.directory_on() or user.mail_address or not user.is_active:
        return
    try:
        if await builtin_mailserver_enabled(db):
            await directory.assign_mailbox(db, user)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ldap] 사서함 부여 실패(%s): %s", user.username, type(e).__name__)


def _client_ip_or_none(request) -> str | None:
    from app.auth import sessions as _sess_mod

    try:
        return (_sess_mod.client_ip(request) if request is not None else "") or None
    except Exception:  # noqa: BLE001 — 테스트용 가짜 요청
        return None


def _stage_self_audit(db: AsyncSession, request, user: User, action: str, details: dict | None = None) -> None:
    """본인 보안 설정 변경(비밀번호·2단계 인증)·로그인의 감사 행을 호출자의 커밋에 포함한다."""
    from app.admin import audit

    audit.stage_action(db, user.id, action, "user", user.id,
                       {"username": user.username, **(details or {})}, _client_ip_or_none(request))


def _token_digest(token: str) -> str:
    """이메일 인증·비밀번호 재설정 토큰의 저장형(SHA-256).

    토큰을 DB 에 평문으로 저장하면 DB 덤프 하나로 임의 계정 탈취가 가능하다.
    토큰 자체는 secrets.token_urlsafe(32)(256비트)이므로 무차별 대입은 비현실적이며,
    솔트 없는 단순 해시로 충분하다(느린 KDF 가 필요한 비밀번호와 다르다).
    """
    return hashlib.sha256(token.encode()).hexdigest()


def _token_match(column, token: str):
    """저장형(해시)으로만 조회한다 — 토큰 원문은 DB 에 없다."""
    return column == _token_digest(token)


_dummy_hash: str | None = None


def _burn_password_check(password: str) -> None:
    """미존재 계정에도 해시 검증을 1회 수행 — 응답 시간으로 계정 존재 여부를 판별하지 못하게 한다(결과는 폐기)."""
    global _dummy_hash
    if _dummy_hash is None:
        _dummy_hash = hash_password(secrets.token_urlsafe(16))
    verify_password(password, _dummy_hash)


def is_local_account(user: User) -> bool:
    """로컬 비밀번호로 인증하는 계정 여부. auth_source 가 비어 있는 기존 계정은 로컬로 간주한다."""
    return (user.auth_source or "local") == "local"


async def local_password_allowed(db, user: User) -> bool:
    """해당 계정의 로컬 비밀번호 인증 허용 여부. LDAP 계정은 LDAP 이 활성화된 동안에만 차단한다 —
    LDAP 비활성화 또는 디렉터리 연동 중단 시 LDAP 으로 전환되었던 계정(관리자 포함)이 영구히 잠기지 않게 한다.
    외부 IdP 가 만든 계정도 연결된 IdP 가 켜져 있는 동안에만 차단한다. IdP 를 끄거나 삭제하면 관리자가 발급한 재설정 링크로
    로컬 비밀번호를 설정하여 로그인할 수 있다."""
    if is_local_account(user):
        return True
    if user.auth_source == "oidc":
        from app.auth import external_idp

        return not any(lk["enabled"] for lk in await external_idp.user_links(db, user.id))
    try:
        from app.auth import ldap_client

        return not await ldap_client.is_enabled(db)
    except Exception:  # noqa: BLE001 — 설정 조회 실패 시 차단
        return False


async def _try_local_login(db: AsyncSession, username: str, password: str):
    """로컬 인증 — 성공 시 User 반환, 아니면 None."""
    user = (await db.execute(select(User).where(User.username == username))).scalar_one_or_none()
    # 외부 디렉터리(LDAP) 계정은 로컬 비밀번호를 허용하지 않는다. LDAP 으로 전환된 계정에 남은 이전
    # password_hash 가 계속 유효하면, 디렉터리에서 퇴사 처리해도 이전 비밀번호로 로그인할 수 있다.
    if not user or not user.password_hash or not await local_password_allowed(db, user):
        _burn_password_check(password)
        return None
    ok, upgraded = verify_and_upgrade(password, user.password_hash)
    if not ok:
        return None
    # 구 스킴(bcrypt / bcrypt_sha256) 해시는 로그인 성공 시 사용자 개입 없이 Argon2id 로 재해싱한다.
    if upgraded:
        user.password_hash = upgraded
        await db.commit()
    return user


async def _audit_login_failure(db: AsyncSession, username: str, reason: str, ip: str, *, user: User | None = None) -> None:
    """1차 로그인 실패·거부를 감사 기록에 남긴다(최선 노력 — 기록 실패가 로그인 응답을 변경하지 않는다).

    reason: bad_credentials | locked | inactive | email_unverified | local_login_blocked. 비밀번호는 기록하지 않는다.
    Redis 잠금 카운터는 TTL 경과 시 소멸하고 접속 로그에는 사용자명이 없으므로, 특정 계정을 노린 대입을
    사후에 추적하려면 이 기록이 필요하다.
    """
    from app.admin import audit

    try:
        await audit.log_action(
            db, user.id if user is not None else None, "auth.login.fail", "user",
            user.id if user is not None else None,
            {"username": (username or "")[:64], "reason": reason}, ip or None,
        )
    except Exception:  # noqa: BLE001
        logger.exception("[auth] 로그인 실패 감사 기록 실패")


async def begin_second_factor(
    request: Request, db: AsyncSession, user: User, *, remember_me: bool, primary_amr: list[str], details: dict | None = None,
    break_glass: bool = False,
) -> tuple[dict, dict | None]:
    """1차 인증(비밀번호·외부 IdP) 후의 2단계 — (계획, 2단계가 필요하면 화면에 전달할 응답).

    계획은 app/auth/mfa.plan_second_factor 의 결과에 notice(로그인 직후 표시할 안내)를 더한 것이다. failclosed 이면 호출자가
    로그인을 거부한다. break_glass 는 비밀번호 로그인이 차단되었으나 비상 계정이라 허용한 경우이다.
    """
    from app.admin import audit
    from app.auth import mfa

    ip = _client_ip_or_none(request)
    plan = await mfa.plan_second_factor(db, user)

    async def _record(action: str) -> None:
        await audit.log_action(db, user.id, action, "user", user.id, {"username": user.username, "methods": plan["methods"]}, ip)

    if plan["break_glass"]:
        await _record("auth.duo.break_glass")
    if break_glass:
        await _record("auth.local_login.break_glass")
    plan["break_glass"] = plan["break_glass"] or break_glass
    if plan["break_glass"]:
        mfa.notify_break_glass(user, ip)
    if plan["failclosed"]:
        await _record("auth.duo.failclosed")
    if plan["failopen"]:
        await _record("auth.duo.failopen")
    plan["notice"] = "break_glass" if plan["break_glass"] else "duo_failopen" if plan["failopen"] else None
    if not plan["methods"]:
        return plan, None
    return plan, {
        "requires_2fa": True,
        "temp_token": sign_value({
            "user_id": user.id,
            "purpose": "2fa",
            "remember_me": remember_me,
            "amr": primary_amr,
            "details": details or {},
            "methods": plan["methods"],
            "break_glass": plan["break_glass"],
        }),
        "methods": plan["methods"],
        "default": plan["default"],
    }


def mask_email(addr: str | None) -> str:
    """화면에 표시할 주소 — 앞 두 글자와 도메인만 남긴다. 신청자가 주소를 잘못 입력했는지 확인할 수 있는 최소한의 정보이다."""
    local, at, domain = (addr or "").strip().rpartition("@")
    if not at or not local:
        return ""
    keep = local[:2] if len(local) > 2 else local[:1]
    return f"{keep}{'*' * max(3, len(local) - len(keep))}@{domain}"


@router.post("/login")
@limiter.limit("10/minute")
async def login_post(request: Request, body: LoginRequest, db: AsyncSession = Depends(get_db)):
    """Authenticate per configurable source order (auth.order, 기본 local,ldap). 2FA→temp_token.

    외부 디렉터리(LDAP/AD)를 우선하려면 auth.order='ldap,local' — 부서/조직을 외부에서
    관리하는 조직용. 최초 성공 소스를 채택한다.
    """
    from app.setup import config_store as _cfg
    from app.auth import security_policy
    from app.auth import sessions as _sess_mod
    order_raw = await _cfg.get(db, "auth.order", "local,ldap")
    order = [s.strip() for s in (order_raw or "local,ldap").split(",") if s.strip()]

    # 로그인 보호 — 연속 실패 잠금(관리 › 로그인·보안 › 로그인 정책). 비활성화 시 no-op.
    pol = await security_policy.get_policy_cached(db)
    client = _sess_mod.client_ip(request)
    wait = await security_policy.check_lockout(pol, body.username, client)
    if wait:
        await _audit_login_failure(db, body.username, "locked", client)
        mins = max(1, (wait + 59) // 60)
        raise HTTPException(
            status_code=429,
            detail=f"로그인 시도가 너무 많습니다. {mins}분 후에 다시 시도하십시오",
            headers={"Retry-After": str(wait)},
        )

    from app.auth import external_idp, mfa

    user = None
    break_glass = False
    for src in order:
        if src == "local":
            user = await _try_local_login(db, body.username, body.password)
            if user is not None:
                # 비밀번호가 맞는 경우에만 차단 사유를 알린다. 먼저 알리면 계정의 존재와 비상 계정의 이름을 확인할 수 있다
                state = await external_idp.local_password_state(db, user)
                if state == "blocked":
                    await _audit_login_failure(db, body.username, "local_login_blocked", client, user=user)
                    return JSONResponse(status_code=403, content={
                        "detail": "이 계정은 비밀번호로 로그인할 수 없습니다. 외부 계정으로 로그인하십시오.",
                        "code": "local_login_blocked",
                    })
                break_glass = state == "break_glass"
        elif src == "ldap":
            user = await _try_ldap_login(db, body.username, body.password)
        if user is not None:
            break

    if user is None:
        await security_policy.record_failure(pol, body.username, client)
        await _audit_login_failure(db, body.username, "bad_credentials", client)
        raise HTTPException(status_code=401, detail="사용자명 또는 비밀번호가 올바르지 않습니다")
    await security_policy.clear_failures(body.username)

    # 승인 대기 중이며 복구 이메일을 인증하지 않은 사용자 — 승인 대기만 안내하면 인증이 필요한 사실과 재발송 방법을 알 수 없다.
    # 비밀번호가 맞는 경우에만 도달하므로 계정의 상태가 다른 사람에게 노출되지 않는다. 정지된 사용자는 아래의 안내를 유지한다.
    if (not user.is_active and not user.email_verified and user.recovery_email
            and user.suspended_at is None and user.last_login_at is None):
        await _audit_login_failure(db, body.username, "email_unverified", client, user=user)
        return JSONResponse(status_code=403, content={
            "detail": f"이메일 인증이 필요합니다. 복구 이메일({mask_email(user.recovery_email)})로 보낸 인증 링크를 여십시오. "
                      "인증한 후 관리자가 승인하면 로그인할 수 있습니다.",
            "code": "email_unverified",
        })

    if not user.is_active:
        await _audit_login_failure(db, body.username, "inactive", client, user=user)
        raise HTTPException(status_code=403, detail="계정이 비활성 상태입니다. 관리자 승인을 기다려 주십시오.")

    # 복구 이메일 인증을 완료해야 로그인할 수 있다. 기존에는 email_verified 를
    # 기록만 하고 어디에서도 확인하지 않아, 인증을 생략해도 로그인이 가능했다.
    # 프런트엔드가 "재발송" 버튼을 표시할 수 있도록 코드를 함께 반환한다.
    if not user.email_verified:
        await _audit_login_failure(db, body.username, "email_unverified", client, user=user)
        return JSONResponse(
            status_code=403,
            content={
                "detail": "이메일 인증이 필요합니다. 가입 시 입력한 복구 이메일의 인증 링크를 확인하십시오.",
                "code": "email_unverified",
            },
        )

    # 2단계 인증(OTP 앱·Duo, app/auth/mfa.py) — 필요하면 세션 대신 임시 토큰을 반환한다
    plan, challenge = await begin_second_factor(
        request, db, user, remember_me=body.remember_me, primary_amr=[mfa.AMR_PWD], break_glass=break_glass)
    if plan["failclosed"]:
        return JSONResponse(status_code=503, content={
            "detail": "2단계 인증 서비스(Duo)에 연결할 수 없어 로그인할 수 없습니다. 잠시 후 다시 시도하거나 관리자에게 문의하십시오.",
            "code": "duo_unavailable",
        })
    if challenge:
        return JSONResponse(content=challenge)
    return await finalize_login(
        request, db, user, remember_me=body.remember_me, amr=[mfa.AMR_PWD], break_glass=plan["break_glass"], notice=plan["notice"],
    )


# ── GET /api/auth/me ─────────────────────────────────────────


@router.get("/me", response_model=UserResponse)
async def me(
    request: Request = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return current authenticated user info."""
    from app.auth import security_policy
    resp = UserResponse.from_user(user)
    # 관리자 정책상 2단계 인증이 필수이나 미등록 상태이면 프런트엔드가 설정 › 보안으로 이동시킨다
    resp.totp_setup_required = security_policy.mfa_setup_required(
        await security_policy.get_policy_cached(db), user,
        getattr(request.state, "session_amr", None) if request is not None else None,
    )
    # 주사용(default) 메일계정 주소 — 외부 IMAP/Exchange 연동 시 compose From·프로필 표시용
    try:
        from app.mail.router import resolve_primary_email
        resp.primary_email = await resolve_primary_email(db, user)
    except Exception:
        resp.primary_email = user.email
    return resp


# ── POST /api/auth/logout ───────────────────────────────────


@router.post("/logout")
async def logout(request: Request, ws_session: str | None = Cookie(None)):
    """Clear session cookie + 레지스트리에서 현재 세션(sid) 제거.

    쿠키가 없으면 Authorization: Bearer 의 서명 세션값(번들 SPA 앱)을 사용한다 — get_current_user 와 동일한 규칙.
    쿠키만 읽으면 Bearer 클라이언트가 로그아웃해도 서버 세션이 유효하게 남는다.
    """
    token = ws_session
    if not token:
        header = request.headers.get("authorization", "")
        if header.startswith("Bearer "):
            token = header[7:].strip()
    if token:
        data = unsign_value(token)
        if isinstance(data, dict) and data.get("sid") and not data.get("purpose"):
            from app.auth import sessions as sess_mod
            await sess_mod.revoke_session(data["sid"])
    response = JSONResponse(content={"status": "ok"})
    response.delete_cookie(SESSION_COOKIE, path="/")
    return response


# ── POST /api/auth/register — 회원가입 ──────────────────────

# 사용자 계정으로 발급해서는 안 되는 이름 — 메일 표준 주소(RFC 2142)와 시스템이 사용하는 주소.
# 이 이름으로 가입 신청이 접수되면 해당 주소의 실제 사서함과 연결된다(승인 = 사서함 인계).
RESERVED_USERNAMES = frozenset({
    "postmaster", "abuse", "hostmaster", "webmaster", "mailer-daemon", "root", "admin", "administrator",
    "noreply", "no-reply", "security", "support", "info", "dmarc", "system", "daemon", "nobody",
})


async def _username_blocked(db: AsyncSession, username: str, email: str) -> str | None:
    """가입에 사용할 수 없는 이름이면 사용자에게 표시할 사유, 사용 가능하면 None."""
    from email.utils import parseaddr
    from app.admin.settings import get_smtp_config

    denied = "사용할 수 없는 사용자명입니다"
    if username in RESERVED_USERNAMES:
        return denied
    # 시스템 메일(인증·재설정·알림)을 송신하는 계정 주소
    try:
        cfg = await get_smtp_config(db)
        system = {parseaddr(v or "")[1].strip().lower() for v in (cfg.user, cfg.from_addr)}
        if email.lower() in system:
            return denied
    except Exception as e:  # noqa: BLE001 — 설정 조회 실패 시에도 가입은 차단하지 않는다
        logger.debug("system mail address check skipped: %s", e)
    # 내장 메일서버에 이미 존재하는 주소(수동 생성한 공용 사서함, 삭제된 사용자의 보존 사서함)
    try:
        if await builtin_mailserver_enabled(db):
            from app.admin.router import mailbox_exists
            from app.mail.directory import address_conflict
            # 디렉터리의 주소(서비스 사서함·별칭·삭제된 사용자의 예약 주소)와 계정 파일의 주소
            if await address_conflict(db, email) is not None or await mailbox_exists(email):
                return "이미 사용 중인 사용자명입니다"
    except Exception as e:  # noqa: BLE001
        logger.warning("mailbox existence check failed for %s: %s", email, e)
    return None


@router.post("/register", status_code=201)
@limiter.limit("5/minute")
async def register(request: Request, body: RegisterRequest, db: AsyncSession = Depends(get_db)):
    """Register a new user (respects registration_mode: open/approval/closed)."""
    from app.admin.settings import get_setting

    reg_mode = await get_setting(db, "auth.registration_mode") or "approval"
    invite = None
    if body.invite_token:
        from app.admin.users_ext import find_open_invite
        invite = await find_open_invite(db, body.invite_token)
        if invite is None:
            raise HTTPException(status_code=400, detail="초대 링크가 만료됐거나 이미 사용되었습니다")
    if reg_mode == "closed" and invite is None:
        raise HTTPException(status_code=403, detail="현재 회원가입이 비활성화되어 있습니다")

    email = f"{body.username}@{settings.domain}"

    # Check if username already exists in DB
    result = await db.execute(select(User).where(User.username == body.username))
    if result.scalar_one_or_none():
        raise HTTPException(status_code=409, detail="이미 사용 중인 사용자명입니다")

    # 기존 메일 주소(시스템 발송 계정·공용 사서함·삭제된 사용자의 보존 사서함)와 중복되는 이름은
    # 거부한다. 허용 시 승인 시점에 해당 사서함이 신규 사용자에게 전부 인계된다(activate_user 는 존재하면 재사용).
    blocked = await _username_blocked(db, body.username, email)
    if blocked:
        raise HTTPException(status_code=409, detail=blocked)

    # Generate email verification token
    verify_token = secrets.token_urlsafe(32)

    # Create DB record with bcrypt password hash
    is_active = reg_mode == "open"  # open: immediate activation, approval: pending
    user = User(
        username=body.username,
        display_name=body.display_name,
        email=email,
        recovery_email=body.recovery_email,
        password_hash=hash_password(body.password),
        email_verified=False,
        email_verify_token=_token_digest(verify_token),
        email_verify_sent_at=datetime.now(timezone.utc),
        is_active=is_active,
    )
    if invite is not None:
        # 초대는 1회 한정 — "미사용 초대일 때만 사용 표시"를 단일 문장으로 수행하여 선점한다. 기존에는 확인(위)과
        # 표시(아래) 사이에 간격이 있어, 동일 링크로 동시에 가입한 두 계정이 모두 승인되었다.
        # 사용자 생성과 동일 트랜잭션이므로 가입 실패 시 초대도 그대로 유지된다.
        from sqlalchemy import update as _update
        from app.db.models import UserInvite
        claimed = await db.execute(
            _update(UserInvite)
            .where(UserInvite.id == invite.id, UserInvite.used_at.is_(None), UserInvite.revoked_at.is_(None))
            .values(used_at=datetime.now(timezone.utc))
            .execution_options(synchronize_session=False)
        )
        if not claimed.rowcount:
            await db.rollback()
            raise HTTPException(status_code=400, detail="초대 링크가 만료됐거나 이미 사용되었습니다")
    db.add(user)
    await db.flush()
    # 계정 생성 기록 — 생성과 동일한 커밋. 승인 대기(approval) 가입은 승인 시 user.approve 가 별도로 남는다.
    _stage_self_audit(db, request, user, "user.create", {
        "source": "invite" if invite is not None else ("register_open" if is_active else "register_pending"),
        **({"invite_id": invite.id} if invite is not None else {}),
    })
    await db.commit()

    # ── 초대 링크 가입: 초대를 소모하고 즉시 승인(관리자가 이미 해당 사용자를 지정함) ──
    if invite is not None:
        from app.admin.router import activate_user
        invite.used_at = datetime.now(timezone.utc)
        invite.used_by = user.id
        if invite.group_id:
            from app.groups.models import GroupMember
            db.add(GroupMember(group_id=invite.group_id, user_id=user.id))
            from app.admin import audit as _audit
            _audit.stage_action(db, invite.invited_by, "group.member_add", "group", invite.group_id,
                                {"user_id": user.id, "username": user.username, "source": "invite"},
                                _client_ip_or_none(request))
        # 초대받은 주소를 그대로 복구 이메일로 사용한 경우 해당 주소는 확인된 것으로 간주한다
        if invite.email and invite.email.strip().lower() == body.recovery_email:
            user.email_verified = True
            user.email_verify_token = None
        await db.commit()
        try:
            await activate_user(db, user)
        except Exception as e:
            logger.warning("초대 가입 자동 승인 실패(%s): %s", user.username, e)
        if not user.email_verified:
            try:
                verify_url = f"{settings.app_url}/verify-email?token={verify_token}"
                await _send_verify_email(body.recovery_email, body.username, verify_url)
            except Exception as e:
                logger.warning("Failed to send verification email to %s: %s", body.recovery_email, e)
        return {"message": "가입이 완료되었습니다. 로그인하십시오.", "invited": True}

    # 메일 사서함은 여기서 생성하지 않는다. 승인 전 계정까지 사서함을 발급하면
    # 스팸 가입자가 즉시 본 도메인 주소를 보유하게 된다. approve_user 가
    # "없으면 생성" 을 이미 수행하므로 승인 시점으로 일원화한다.
    #
    # 단, "바로 가입(open)" 은 승인 단계가 없다 — 가입이 곧 승인이므로 여기서 동일한 처리를 수행한다.
    # 이 처리가 누락되어 open 모드 가입자는 사서함·기본 캘린더·주소록이 생성되지 않았다(수신 550,
    # 관리자가 승인을 눌러도 "이미 활성화된 사용자").
    if is_active:
        try:
            from app.admin.router import activate_user
            await activate_user(db, user, send_welcome=False)
        except Exception as e:
            logger.warning("바로 가입 계정 준비 실패(%s): %s", user.username, e)

    # Send verification email to recovery_email
    try:
        verify_url = f"{settings.app_url}/verify-email?token={verify_token}"
        await _send_verify_email(body.recovery_email, body.username, verify_url)
    except Exception as e:
        logger.warning("Failed to send verification email to %s: %s", body.recovery_email, e)

    # Notify admins of new registration
    try:
        await _send_admin_registration_notify(body.username, body.display_name, email, body.recovery_email)
    except Exception as e:
        logger.warning("Failed to send admin registration notification for %s: %s", body.username, e)

    if reg_mode == "open":
        return {"message": "가입이 완료되었습니다. 로그인하십시오."}
    return {"message": f"가입 신청이 완료되었습니다. 복구 이메일({mask_email(body.recovery_email)})로 보낸 인증 링크를 여십시오. "
                       "인증한 후 관리자가 승인하면 로그인할 수 있습니다. 메일이 보이지 않으면 스팸함을 확인하십시오."}


# ── GET /api/auth/invites/{token} — 초대 링크 확인(가입 화면 사전 입력) ──


@router.get("/invites/{token}")
@limiter.limit("20/minute")
async def check_invite(request: Request, token: str, db: AsyncSession = Depends(get_db)):
    """초대 링크 사용 가능 여부·수신 메일 주소. 인증 불요(가입 전 화면)."""
    from app.admin.users_ext import find_open_invite

    inv = await find_open_invite(db, token)
    if inv is None:
        return {"valid": False}
    return {"valid": True, "email": inv.email,
            "expires_at": inv.expires_at.isoformat() if inv.expires_at else None}


# ── GET /api/auth/verify-email — 이메일 인증 ────────────────


@router.get("/verify-email")
@limiter.limit("10/minute")
async def verify_email(request: Request, token: str = Query(...), db: AsyncSession = Depends(get_db)):
    """Verify recovery email via token link."""
    result = await db.execute(
        select(User).where(_token_match(User.email_verify_token, token))
    )
    user = result.scalar_one_or_none()

    if not user:
        raise HTTPException(status_code=400, detail="유효하지 않은 인증 링크입니다.")

    # Check token expiry (24 hours)
    if user.email_verify_sent_at:
        elapsed = (datetime.now(timezone.utc) - user.email_verify_sent_at).total_seconds()
        if elapsed > 86400:
            raise HTTPException(
                status_code=400,
                detail="인증 링크가 만료되었습니다. 로그인 화면에서 인증 메일 재발송을 누르십시오.",
            )

    user.email_verified = True
    user.email_verify_token = None
    await db.commit()

    # 이미 사용 가능한 계정(바로 가입·초대 가입·승인이 먼저 완료된 경우)에 "승인 후" 로 안내하면 잘못된 안내이다
    if user.is_active:
        return {"message": "이메일 인증이 완료되었습니다. 이제 로그인할 수 있습니다."}
    return {"message": "이메일 인증이 완료되었습니다. 관리자 승인 후 로그인이 가능합니다."}


# ── POST /api/auth/resend-verification — 인증메일 재발송 ────

# 재발송 쿨다운. 메일이 스팸함으로 분류되었거나 24시간 만료로 링크가 무효화된 경우
# 사용자가 직접 복구할 수 있어야 한다(기존에는 "다시 가입해주세요" 였으나
# username 이 이미 점유되어 재가입도 불가능했다).
RESEND_COOLDOWN_SEC = 60


async def issue_verification(user: User, db: AsyncSession) -> None:
    """새 인증 토큰을 발급하여 복구 이메일로 송신한다. 실패해도 예외를 전파하지 않는다."""
    token = secrets.token_urlsafe(32)
    user.email_verify_token = _token_digest(token)
    user.email_verify_sent_at = datetime.now(timezone.utc)
    await db.commit()
    if not user.recovery_email:
        return
    verify_url = f"{settings.app_url}/verify-email?token={token}"
    try:
        await _send_verify_email(user.recovery_email, user.username, verify_url)
    except Exception as e:
        logger.warning("Failed to send verification email to %s: %s", user.recovery_email, e)


@router.post("/resend-verification")
@limiter.limit("5/minute")
async def resend_verification(
    request: Request, body: ResendVerificationRequest, db: AsyncSession = Depends(get_db)
):
    """인증 메일 재발송. 계정 존재 여부가 노출되지 않도록 항상 동일한 응답을 반환한다."""
    success_msg = "인증 메일을 다시 보냈습니다. 복구 이메일을 확인하십시오."

    result = await db.execute(select(User).where(User.username == body.username))
    user = result.scalar_one_or_none()
    if not user or user.email_verified or not user.recovery_email:
        return {"message": success_msg}

    if user.email_verify_sent_at:
        elapsed = (datetime.now(timezone.utc) - user.email_verify_sent_at).total_seconds()
        if elapsed < RESEND_COOLDOWN_SEC:
            raise HTTPException(
                status_code=429,
                detail=f"잠시 후 다시 시도하십시오. ({int(RESEND_COOLDOWN_SEC - elapsed)}초 남음)",
            )

    await issue_verification(user, db)
    return {"message": success_msg}


# ── PATCH /api/auth/profile — 프로필 수정 ────────────────────


@router.patch("/profile")
async def update_profile(
    body: ProfileUpdateRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Update display name."""
    # 복구 이메일은 여기서 변경하지 않는다 — 비밀번호 재설정 링크의 수신 주소이므로, 세션만으로 변경 가능하면
    # 세션 탈취가 곧 계정 영구 탈취로 이어진다. 본인 확인 + 새 주소 인증을 거치는 app/auth/recovery_email.py 로만 변경한다.
    # (동일한 값을 그대로 전송하는 이전 화면은 허용한다.)
    if body.recovery_email is not None and body.recovery_email != (user.recovery_email or "").strip().lower():
        raise HTTPException(
            status_code=400,
            detail="복구 이메일은 현재 비밀번호 확인과 새 주소 인증을 거쳐야 변경할 수 있습니다",
        )

    if body.display_name is not None:
        user.display_name = body.display_name

    await db.commit()
    await db.refresh(user)
    return {"message": "프로필이 수정되었습니다"}


# ── POST /api/auth/avatar — 아바타 업로드 ────────────────────

AVATAR_DIR = Path(settings.storage_root) / "avatars"
AVATAR_MAX_BYTES = 5 * 1024 * 1024
AVATAR_ALLOWED_TYPES = {"image/jpeg", "image/png", "image/webp", "image/gif"}


@router.post("/avatar")
async def upload_avatar(
    file: UploadFile,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Upload or replace user profile avatar."""
    if file.content_type not in AVATAR_ALLOWED_TYPES:
        raise HTTPException(status_code=400, detail="jpg/png/webp/gif 이미지만 허용됩니다")

    data = await file.read()
    if len(data) > AVATAR_MAX_BYTES:
        raise HTTPException(status_code=413, detail="이미지 크기는 5MB 이하여야 합니다")

    import asyncio
    from io import BytesIO

    def _resize(raw: bytes) -> bytes:
        from PIL import Image
        img = Image.open(BytesIO(raw))
        img = img.convert("RGB")
        img.thumbnail((256, 256), Image.LANCZOS)
        buf = BytesIO()
        img.save(buf, format="JPEG", quality=85)
        return buf.getvalue()

    resized = await asyncio.to_thread(_resize, data)

    AVATAR_DIR.mkdir(parents=True, exist_ok=True)
    filename = f"{user.id}.jpg"
    (AVATAR_DIR / filename).write_bytes(resized)

    user.avatar_url = f"/api/auth/avatar/{filename}"
    await db.commit()

    return {"avatar_url": user.avatar_url}


# ── GET /api/auth/avatar/{filename} — 아바타 서빙 ────────────


@router.get("/avatar/{filename}")
async def serve_avatar(filename: str):
    """Serve avatar image file."""
    import re
    if not re.match(r'^[\w-]+\.jpg$', filename):
        raise HTTPException(status_code=400, detail="Invalid filename")
    path = AVATAR_DIR / filename
    if not path.is_file():
        raise HTTPException(status_code=404, detail="Avatar not found")
    return FileResponse(str(path), media_type="image/jpeg")


# ── POST /api/auth/password-check — 비밀번호 규칙 판정(저장 안 함) ──────────


@router.post("/password-check")
@limiter.limit("30/minute")
async def password_check(
    request: Request,
    body: dict,
    user: User = Depends(get_current_user),
):
    """설정 › 보안 체크 목록의 "흔한 비밀번호 아님"·"아이디·이메일과 다름" 판정.
    블록리스트는 서버에만 존재하므로 화면은 본 응답 수신 후에 표시한다. 비밀번호는 기록하지 않는다."""
    pw = body.get("password") if isinstance(body, dict) else None
    if not isinstance(pw, str) or len(pw) > password_policy.MAX_LENGTH:
        raise HTTPException(status_code=400, detail="password 가 필요합니다")
    return password_policy.check(pw, user.username, user.email)


# ── POST /api/auth/change-password — 비밀번호 변경 ──────────


@router.post("/change-password")
@limiter.limit("5/minute")
async def change_password(
    request: Request,
    body: ChangePasswordRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):  # noqa: E501
    """Change password (requires current password verification)."""
    from app.auth import sessions as _sess
    from app.auth.stepup import current_sid, require_recent_mfa_for

    await require_recent_mfa_for(request, db, user)
    if not user.password_hash or not verify_password(body.current_password, user.password_hash):
        raise HTTPException(
            status_code=400, detail="현재 비밀번호가 올바르지 않습니다"
        )

    # 사용자명·이메일이 그대로 포함된 비밀번호 차단(스키마 단계에서는 문맥을 알 수 없다)
    password_policy.validate(body.new_password, user.username, user.email)

    user.password_hash = hash_password(body.new_password)
    user.password_changed_at = datetime.now(timezone.utc)
    # 비밀번호 변경 시 기존 세션을 전부 종료한다(OWASP ASVS / NIST).
    # 세션을 탈취당한 사용자가 비밀번호를 변경해도 공격자 세션이 유효하면
    # 사고 대응이 무력화된다. 현재 기기만 아래에서 새 세션으로 재발급한다.
    user.token_version = (user.token_version or 0) + 1
    # 데스크톱 앱·MCP 커넥터의 리프레시 토큰도 함께 폐기한다(웹 세션만 종료하면 해당 경로는 유효한 상태로 남는다)
    await revoke_user_refresh_tokens(db, user.id)
    # 앱 비밀번호(메일·DAV)·MCP 개인 토큰 — 기본은 함께 폐기한다(세션 탈취 중 발급된 자격이 남지 않도록)
    revoked = {"app_passwords": 0, "mcp_tokens": 0}
    if body.revoke_app_passwords:
        from app.auth.me_security import revoke_user_app_credentials
        revoked = await revoke_user_app_credentials(db, user.id)
    _stage_self_audit(db, request, user, "auth.password.change", revoked)
    await db.commit()
    # 현재 세션의 인증 방식은 아래에서 재발급하는 세션으로 이전한다 — 비밀번호 변경이 2단계 인증 기록을 삭제하지 않는다
    try:
        sid = current_sid(request)
        prev = await _sess.get_session(sid) if sid else None
    except Exception:  # noqa: BLE001 — Redis 장애 시 비밀번호 세션으로 재발급한다
        prev = None
    try:
        await _sess.revoke_user_sessions(user.id)
    except Exception as e:
        logger.warning("Failed to revoke sessions after password change for %s: %s", user.username, e)

    # 메일서버의 계정 파일에 비밀번호를 동기화한다. 메일 디렉터리 방식(on)에서는 계정 파일을 사용하지 않는다
    from app.mail.directory import builtin_address, directory_on
    if not directory_on() and await builtin_mailserver_enabled(db):
        try:
            from app.mail.mailserver import update_password as mail_update_password
            await mail_update_password(builtin_address(user) or user.email, body.new_password)
        except Exception as e:
            logger.warning("Failed to sync password change to mail server for %s: %s", user.email, e)

    # 세션 재발급 — 위에서 token_version 을 증가시켜 기존 쿠키를 전부 무효화했으므로
    # 현재 기기에는 새 세션을 발급한다(OWASP: 비밀번호 변경 후 세션 ID 재생성).
    return await _session_response(
        request, user, {"message": "비밀번호가 변경되었습니다. 다른 기기의 세션은 모두 로그아웃되었습니다",
                        "app_passwords_revoked": revoked["app_passwords"],
                        "mcp_tokens_revoked": revoked["mcp_tokens"]},
        amr=_sess.session_amr(prev), mfa_at=(prev or {}).get("mfa_at"),
    )


# ── POST /api/auth/forgot-password — 비밀번호 찾기 ──────────


@router.post("/forgot-password")
@limiter.limit("3/minute")
async def forgot_password(
    request: Request, body: ForgotPasswordRequest, db: AsyncSession = Depends(get_db)
):
    """Send password reset link to recovery email."""
    result = await db.execute(
        select(User).where(User.username == body.username, User.is_active == True)
    )
    user = result.scalar_one_or_none()

    # Always return success to prevent username enumeration
    success_msg = "등록된 복구 이메일로 비밀번호 재설정 링크를 전송했습니다."

    # LDAP 계정은 비밀번호가 디렉터리에 있다. 여기서 링크를 발급하면 로컬 비밀번호가 새로 생성되어
    # 디렉터리에서 차단해도 로그인할 수 있게 된다(관리자 링크 발급도 동일한 사유로 차단한다).
    # 비밀번호 로그인이 차단된 계정(비상 계정 제외)에도 발급하지 않는다.
    from app.auth.external_idp import local_password_state

    if (not user or not user.recovery_email or not await local_password_allowed(db, user)
            or await local_password_state(db, user) == "blocked"):
        return {"message": success_msg}

    # Generate self-managed reset token
    token = secrets.token_urlsafe(32)
    user.password_reset_token = _token_digest(token)
    user.password_reset_sent_at = datetime.now(timezone.utc)
    await db.commit()

    reset_url = f"{settings.app_url}/reset-password?token={token}"
    try:
        await _send_recovery_email(user.recovery_email, user.username, reset_url)
    except Exception as e:
        logger.warning("Failed to send recovery email to %s: %s", user.recovery_email, e)

    return {"message": success_msg}


# ── POST /api/auth/reset-password — 비밀번호 재설정 ──────────


@router.post("/reset-password")
@limiter.limit("5/minute")
async def reset_password(request: Request, body: ResetPasswordRequest, db: AsyncSession = Depends(get_db)):
    """Reset password using a token from forgot-password email."""
    result = await db.execute(
        select(User).where(_token_match(User.password_reset_token, body.token))
    )
    user = result.scalar_one_or_none()

    if not user or not await local_password_allowed(db, user):
        raise HTTPException(status_code=400, detail="유효하지 않은 재설정 링크입니다")

    # Check expiry (1 hour)
    if user.password_reset_sent_at:
        elapsed = (datetime.now(timezone.utc) - user.password_reset_sent_at).total_seconds()
        if elapsed > 3600:
            raise HTTPException(status_code=400, detail="재설정 링크가 만료되었습니다")

    password_policy.validate(body.new_password, user.username, user.email)

    user.password_hash = hash_password(body.new_password)
    user.password_reset_token = None
    user.password_reset_sent_at = None
    user.password_changed_at = datetime.now(timezone.utc)
    # 재설정은 "비밀번호를 잊었다/탈취당했다" 정황이므로 전 세션을 종료한다.
    user.token_version = (user.token_version or 0) + 1
    await revoke_user_refresh_tokens(db, user.id)
    # 앱 비밀번호(메일·DAV)·MCP 개인 토큰도 폐기한다 — 탈취 기간에 공격자가 발급해 둔 자격이 남지 않도록
    from app.auth.me_security import revoke_user_app_credentials
    revoked = await revoke_user_app_credentials(db, user.id)
    _stage_self_audit(db, request, user, "auth.password.reset", revoked)
    await db.commit()
    try:
        from app.auth import sessions as _sess
        await _sess.revoke_user_sessions(user.id)
    except Exception as e:
        logger.warning("Failed to revoke sessions after password reset for %s: %s", user.username, e)

    # 메일서버의 계정 파일에 비밀번호를 동기화한다. 메일 디렉터리 방식(on)에서는 계정 파일을 사용하지 않는다
    from app.mail.directory import builtin_address, directory_on
    if not directory_on() and await builtin_mailserver_enabled(db):
        try:
            from app.mail.mailserver import update_password as mail_update_password
            await mail_update_password(builtin_address(user) or user.email, body.new_password)
        except Exception as e:
            logger.warning("Failed to sync password reset to mail server for %s: %s", user.email, e)

    return {"message": "비밀번호가 재설정되었습니다. 로그인하십시오."}


# ── GET /api/auth/users/search — 사용자 검색 ─────────────────


@router.get("/users/search")
async def search_users(
    q: str = Query(..., min_length=1, max_length=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Search active users by username or display_name (for meeting invitations etc.)."""
    safe_q = q.replace('%', '\\%').replace('_', '\\_')
    pattern = f"%{safe_q}%"
    result = await db.execute(
        select(User)
        .where(
            User.is_active == True,  # noqa: E712
            User.id != user.id,
            or_(
                User.username.ilike(pattern, escape='\\'),
                User.display_name.ilike(pattern, escape='\\'),
            ),
        )
        .limit(10)
    )
    users = result.scalars().all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name or u.username,
            "email": u.email,
        }
        for u in users
    ]


# ── POST /api/auth/link-token — 외부 링크 자동 로그인 토큰 ────


@router.post("/link-token")
async def create_link_token(
    user: User = Depends(get_current_user),
):
    """Create a one-time login token for opening web links from desktop client."""
    import secrets
    from app.chat.redis_client import get_redis

    token = secrets.token_urlsafe(32)
    redis = await get_redis()
    await redis.setex(f"link_token:{token}", 30, user.id)  # 30초 만료
    return {"token": token}


def safe_local_redirect(target: str) -> str:
    """본 사이트 내부 경로만 반환한다(아니면 "/").

    "/" 로 시작하는지만 확인하면 "//evil.example"(스킴 없는 타 호스트)이 통과한다. 브라우저는
    역슬래시도 "/" 로 해석하므로 해당 형태와 제어 문자도 차단한다.
    """
    t = target or ""
    if not t.startswith("/") or t[1:2] in ("/", chr(92)):
        return "/"
    if any(ord(c) < 0x20 for c in t):
        return "/"
    return t


async def _link_login(request: Request, token: str, redirect: str, db: AsyncSession):
    """일회용 링크 토큰 → 웹 세션. 데스크톱 앱이 임베드 뷰에 세션을 연결할 때 사용한다."""
    from starlette.responses import RedirectResponse
    from app.chat.redis_client import get_redis

    redis = await get_redis()
    # 조회와 삭제를 원자적으로 수행한다(1회용) — 두 요청이 동일 토큰으로 동시에 도달해도 하나만 통과한다.
    user_id = await redis.getdel(f"link_token:{token}") if token else None
    if not user_id:
        raise HTTPException(status_code=401, detail="토큰이 만료되었거나 유효하지 않습니다")

    user = await db.get(User, user_id.decode() if isinstance(user_id, bytes) else user_id)
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="사용자를 찾을 수 없습니다")

    safe_redirect = safe_local_redirect(redirect)
    # 다른 계정의 쿠키가 있어도 본 토큰의 계정으로 전환한다 — 데스크톱 앱은 셸을 열 때마다 이 경로로 웹 세션을 동기화하는데
    # (앱 로그아웃은 웹 쿠키를 삭제하지 않는다), 전환을 차단하면 앱은 B 계정인데 화면은 이전 사용자 A 로 열린다.
    # 토큰은 30초·1회용이며 이동 주소는 위에서 앱 내부 경로로 제한했다.

    # 세션 수명은 관리자 정책(auth.session_hours)을 따르고, 발급·서명은 일반 로그인과 동일한 _session_response 가 수행한다.
    response = RedirectResponse(url=safe_redirect, status_code=303)
    await _session_response(request, user, max_age=await get_session_max_age_default(db), response=response)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Referrer-Policy"] = "no-referrer"
    return response


@router.post("/link-login")
async def link_login_post(request: Request, db: AsyncSession = Depends(get_db)):
    """링크 로그인(권장) — 토큰을 POST 본문으로 수신한다. 주소에 남지 않으므로 접속 기록·Referer 로 유출되지 않는다.

    다른 사이트의 폼이 이 주소로 POST 하여 피해자 브라우저를 공격자 계정으로 전환하는 로그인 CSRF 를 방지하기 위해
    사용자 정의 헤더(X-JW-Link-Login)를 요구한다. HTML 폼·샌드박스 iframe 은 이 헤더를 추가할 수 없으며,
    데스크톱 앱은 loadURL 의 extraHeaders 로 추가한다. 브라우저가 시작한 이동이므로 Origin 이 null 일 수 있어
    Origin 검사로는 구분할 수 없다 — 따라서 쿠키 출처 검사의 예외로 두고 이 헤더로 차단한다.
    """
    if request.headers.get("x-jw-link-login") != "1":
        raise HTTPException(status_code=403, detail="허용되지 않은 요청입니다")
    form = await request.form()
    return await _link_login(request, str(form.get("token") or ""), str(form.get("redirect") or "/"), db)


# 구형 GET 링크 로그인이 허용하는 Sec-Fetch-Site 값. 데스크톱 앱(loadURL)이 시작한 이동은 "none" 이다.
# 다른 사이트(하위 도메인 포함)가 사용자의 브라우저를 이 주소로 보낸 이동은 "cross-site"·"same-site" 로 수신된다.
_LINK_LOGIN_GET_FETCH_SITES = ("none", "same-origin")


@router.get("/link-login")
async def link_login(
    request: Request,
    token: str = Query(...),
    redirect: str = Query("/"),
    db: AsyncSession = Depends(get_db),
):
    """링크 로그인(구형) — 토큰이 쿼리에 포함된다. POST 를 사용하는 데스크톱 앱 버전이 보급되면 제거한다.

    다른 사이트가 사용자의 브라우저를 이 주소로 최상위 이동시키면 공격자 계정으로 로그인시키는 로그인 CSRF 가 되므로,
    브라우저가 부착하는 Fetch Metadata(Sec-Fetch-Site)가 다른 사이트에서 시작한 이동이면 토큰을 소비하지 않고 거부한다.
    헤더가 없는 요청(Fetch Metadata 미지원 브라우저, https 가 아닌 설치)은 데스크톱 구버전 호환을 위해 허용한다.
    """
    site = (request.headers.get("sec-fetch-site") or "").strip().lower()
    if site and site not in _LINK_LOGIN_GET_FETCH_SITES:
        logger.warning("[auth] 구형 GET 링크 로그인 거부(Sec-Fetch-Site=%s)", site)
        raise HTTPException(status_code=403, detail="허용되지 않은 요청입니다")
    logger.info("[auth] 구형 GET 링크 로그인 사용(데스크톱 구버전, Sec-Fetch-Site=%s)", site or "-")
    return await _link_login(request, token, redirect, db)


# ── GET /api/auth/users — 워크스페이스 사용자 목록 ────────────


@router.get("/users")
async def list_workspace_users(
    q: str = Query("", max_length=50),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """List all active users in this workspace (for contacts/directory)."""
    stmt = select(User).where(User.is_active == True)  # noqa: E712
    if q.strip():
        safe_q = q.replace('%', '\\%').replace('_', '\\_')
        pattern = f"%{safe_q}%"
        stmt = stmt.where(or_(
            User.username.ilike(pattern, escape='\\'),
            User.display_name.ilike(pattern, escape='\\'),
            User.email.ilike(pattern, escape='\\'),
        ))
    stmt = stmt.order_by(User.display_name, User.username).limit(200)
    result = await db.execute(stmt)
    users = result.scalars().all()
    return [
        {
            "id": u.id,
            "username": u.username,
            "display_name": u.display_name or u.username,
            "email": u.email,
            "avatar_url": f"/api/auth/avatar/{u.id}.jpg" if u.avatar_url else None,
            "is_self": u.id == user.id,
        }
        for u in users
    ]


# ── 2FA (TOTP) endpoints ─────────────────────────────────────


@router.post("/2fa/setup")
async def setup_2fa(
    request: Request,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Generate a new TOTP secret and return the otpauth URI for QR code display."""
    if user.totp_secret:
        raise HTTPException(status_code=400, detail="2단계 인증이 이미 활성화되어 있습니다")
    # 등록에도 재인증을 적용한다. 적용하지 않으면 세션을 탈취한 사람이 자신의 OTP 앱을 등록하여 이후의 재인증을 통과한다
    from app.auth.stepup import require_enroll_confirm
    await require_enroll_confirm(request, db, user)

    secret = pyotp.random_base32()
    totp = pyotp.TOTP(secret)
    otpauth_url = totp.provisioning_uri(
        name=user.username,
        issuer_name=settings.app_name,
    )
    # 화면에 즉시 표시할 QR(PNG data URL) — 프런트엔드에 QR 라이브러리를 도입하지 않고 서버의 qrcode 로 생성한다
    qr_data_url = ""
    try:
        import base64
        import io

        import qrcode

        buf = io.BytesIO()
        qrcode.make(otpauth_url, box_size=6, border=2).save(buf, format="PNG")
        qr_data_url = "data:image/png;base64," + base64.b64encode(buf.getvalue()).decode()
    except Exception as e:  # noqa: BLE001 — QR 생성 실패 시에도 비밀키 직접 입력으로 등록 가능
        logger.warning("2FA QR render failed: %s", e)
    return {"secret": secret, "otpauth_url": otpauth_url, "qr_data_url": qr_data_url}


@router.post("/2fa/enable")
async def enable_2fa(
    body: TwoFactorEnableRequest,
    request: Request = None,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Verify a TOTP code against the pending secret and enable 2FA."""
    if user.totp_secret:
        raise HTTPException(status_code=400, detail="2단계 인증이 이미 활성화되어 있습니다")
    from app.auth import sessions as _sess
    from app.auth.stepup import current_sid, require_enroll_confirm
    if request is not None:
        await require_enroll_confirm(request, db, user)

    # Validate the code against the secret provided during setup
    totp = pyotp.TOTP(body.secret)
    if not totp.verify(body.code, valid_window=1):
        raise HTTPException(status_code=400, detail="인증 코드가 올바르지 않습니다")

    # Store the secret only after successful verification
    user.totp_secret = body.secret
    # 복구 코드 10개 — 평문은 본 응답에서 1회만 반환한다(저장은 HMAC 해시)
    from app.auth import two_factor
    codes = two_factor.issue_new_codes(user)
    _stage_self_audit(db, request, user, "auth.2fa.enable", {"method": "totp"})
    await db.commit()
    if request is not None and (sid := current_sid(request)):
        # 방금 OTP 앱 코드를 확인했으므로 이 세션의 재인증으로 인정한다(등록 직후의 작업에서 코드를 다시 요구하지 않는다)
        try:
            await _sess.update_session(sid, amr_add=["otp", "mfa"])
        except Exception:  # noqa: BLE001 — 기록하지 못하면 다음 보호 대상 작업에서 코드를 요구한다
            pass
    return {"message": "2단계 인증이 활성화되었습니다", "recovery_codes": codes}


@router.post("/2fa/disable")
@limiter.limit("5/minute")
async def disable_2fa(
    request: Request,
    body: TwoFactorDisableRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """2단계 인증 비활성화 — OTP 앱 코드 또는 복구 코드로 본인 확인(휴대폰 분실 시에도 비활성화 가능하도록)."""
    if not user.totp_secret:
        raise HTTPException(status_code=400, detail="2단계 인증이 활성화되어 있지 않습니다")

    from app.auth import security_policy, two_factor
    from app.auth.stepup import require_recent_mfa_for
    await two_factor.raise_if_2fa_locked(user.id)
    await require_recent_mfa_for(request, db, user)
    # 정책 검사를 선행 — 비활성화가 불가한 계정이면 복구 코드를 소모하지 않는다
    if security_policy.totp_required_for(await security_policy.get_policy_cached(db), user):
        raise HTTPException(status_code=400, detail="관리자 정책상 2단계 인증을 비활성화할 수 없습니다")

    code = (body.code or "").strip()
    totp = pyotp.TOTP(user.totp_secret)
    used = "totp"
    if not totp.verify(code.replace(" ", ""), valid_window=1):
        if not two_factor.consume(user, code):
            await security_policy.record_2fa_failure(user.id)
            raise HTTPException(status_code=400, detail="인증 코드가 올바르지 않습니다")
        used = "recovery"
    await security_policy.clear_2fa_failures(user.id)
    user.totp_secret = None
    two_factor.clear_codes(user)
    _stage_self_audit(db, request, user, "auth.2fa.disable", {"verified_with": used})
    await db.commit()
    return {"message": "2단계 인증이 비활성화되었습니다"}


async def load_temp_token(db: AsyncSession, token: str) -> tuple[dict, User]:
    """로그인 1차 인증이 발급한 임시 토큰 → (내용, 사용자). 만료·위조·정지된 사용자는 401."""
    data = unsign_value(token, max_age=TEMP_TOKEN_MAX_AGE)
    if not data or data.get("purpose") != "2fa" or "user_id" not in data:
        raise HTTPException(status_code=401, detail="유효하지 않거나 만료된 임시 토큰입니다")
    user = await db.get(User, data["user_id"])
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="유효하지 않은 사용자입니다")
    return data, user


@router.post("/2fa/verify")
@limiter.limit("3/minute")
async def verify_2fa(
    request: Request,
    body: TwoFactorVerifyRequest,
    db: AsyncSession = Depends(get_db),
):
    """Verify TOTP code during login flow using the temp_token."""
    data, user = await load_temp_token(db, body.temp_token)
    # 허용 수단은 임시 토큰에 기록되어 있다. Duo 필수 정책의 대상은 복구 코드만 사용할 수 있다.
    # methods 가 없는 토큰은 업데이트 직전에 이전 버전이 발급한 것이므로 이전과 같이 처리한다
    methods = data.get("methods", ["totp", "recovery"])
    allow_totp = "totp" in methods and bool(user.totp_secret)
    if not allow_totp and "recovery" not in methods:
        raise HTTPException(status_code=400, detail="이 로그인에는 코드를 사용할 수 없습니다")

    # 코드 대입 방지 — 계정 기준으로 연속 실패를 집계한다(IP 한도만으로는 IP 를 변경하며 대입할 수 있다)
    from app.auth import security_policy
    wait = await security_policy.check_2fa_lock(user.id)
    if wait:
        mins = max(1, (wait + 59) // 60)
        raise HTTPException(
            status_code=429,
            detail=f"인증 코드를 여러 번 잘못 입력했습니다. {mins}분 후에 다시 시도하십시오",
            headers={"Retry-After": str(wait)},
        )

    second = "totp"
    if not (allow_totp and pyotp.TOTP(user.totp_secret).verify((body.code or "").replace(" ", ""), valid_window=1)):
        # OTP 앱·Duo 를 사용할 수 없는 경우 — 복구 코드(xxxx-xxxx)를 1회 사용할 수 있다
        from app.auth import two_factor
        if not two_factor.consume(user, body.code):
            await security_policy.record_2fa_failure(user.id)
            raise await security_policy.two_factor_failed(user.id, "인증 코드가 올바르지 않습니다")
        second = "recovery"
    await security_policy.clear_2fa_failures(user.id)

    from app.auth import mfa
    broke_glass = bool(data.get("break_glass"))
    return await finalize_login(
        request, db, user, remember_me=bool(data.get("remember_me")), amr=mfa.login_amr(data.get("amr"), "totp"),
        details={"method": second, **(data.get("details") or {})}, break_glass=broke_glass, notice="break_glass" if broke_glass else None,
    )


# ── Email helpers ────────────────────────────────────────────


async def _send_verify_email(
    to_email: str, username: str, verify_url: str
) -> None:
    """Send email verification link via system SMTP."""
    import asyncio
    from email.mime.text import MIMEText
    from app.admin.settings import get_smtp_config, send_system_email
    from app.db.session import async_session

    async with async_session() as db:
        cfg = await get_smtp_config(db)

    msg = MIMEText(
        f"{username}님, 아래 링크를 클릭하여 이메일을 인증하십시오:\n\n"
        f"{verify_url}\n\n"
        f"이 링크는 24시간 후 만료됩니다.\n"
        f"본인이 요청하지 않은 경우 이 메일을 무시하십시오.",
        "plain",
        "utf-8",
    )
    msg["Subject"] = f"[{settings.domain}] 이메일 인증"
    msg["From"] = cfg.from_addr
    msg["To"] = to_email

    await asyncio.to_thread(send_system_email, cfg, msg)


async def _send_recovery_email(
    to_email: str, username: str, recovery_link: str
) -> None:
    """Send recovery email via system SMTP."""
    import asyncio
    from email.mime.text import MIMEText
    from app.admin.settings import get_smtp_config, send_system_email
    from app.db.session import async_session

    async with async_session() as db:
        cfg = await get_smtp_config(db)

    msg = MIMEText(
        f"{username}님, 아래 링크를 클릭하여 비밀번호를 재설정하십시오:\n\n"
        f"{recovery_link}\n\n"
        f"이 링크는 1시간 후 만료됩니다.\n"
        f"본인이 요청하지 않은 경우 이 메일을 무시하십시오.",
        "plain",
        "utf-8",
    )
    msg["Subject"] = f"[{settings.domain}] 비밀번호 재설정"
    msg["From"] = cfg.from_addr
    msg["To"] = to_email

    await asyncio.to_thread(send_system_email, cfg, msg)


async def _send_admin_registration_notify(
    username: str, display_name: str, email: str, recovery_email: str
) -> None:
    """Notify admins when a new user registers."""
    import asyncio
    from email.mime.text import MIMEText
    from app.admin.settings import get_smtp_config, send_system_email
    from app.db.session import async_session

    admin_list = [e.strip() for e in settings.admin_emails.split(",") if e.strip()]
    if not admin_list:
        return

    async with async_session() as db:
        cfg = await get_smtp_config(db)

    msg = MIMEText(
        f"새로운 가입 신청이 접수되었습니다.\n\n"
        f"  사용자명: {username}\n"
        f"  표시 이름: {display_name or '(없음)'}\n"
        f"  포털 메일: {email}\n"
        f"  복구 이메일: {recovery_email}\n\n"
        f"포털 관리 페이지에서 승인/거절하십시오:\n"
        f"{settings.app_url}/admin/users",
        "plain",
        "utf-8",
    )
    msg["Subject"] = f"[{settings.domain}] 새 가입 신청: {username}"
    msg["From"] = cfg.from_addr
    msg["To"] = ", ".join(admin_list)

    await asyncio.to_thread(send_system_email, cfg, msg)
