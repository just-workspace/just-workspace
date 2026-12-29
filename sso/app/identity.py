"""사용자 원장 접근 + 세션 검증.

**ws-sso 는 사용자를 소유하지 않는다.** users 테이블은 backend 가 기록하고 여기서는
읽기만 한다. 이전 버전은 Authentik 을 원장으로 두는 구조였으나 폐기되었으며,
동일한 오류의 재발을 방지하기 위한 경계이다.

  ws-sso   : 프로토콜(SAML/SCIM/OIDC) — 인증을 수행하지 않는다
  backend  : users 테이블 · 로그인 UI · Argon2id · TOTP · 승인제 가입

세션 검증은 backend 와 **동일한 규칙**을 사용한다. 규칙이 불일치하면 한쪽에서 폐기한
세션이 다른 쪽에서 유효한 상태로 남는다(실제로 backend 의 /oauth/authorize 가
token_version 을 확인하지 않아 해당 상태가 발생한 바 있다).
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime

import httpx
from itsdangerous import BadSignature, URLSafeTimedSerializer
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import settings

logger = logging.getLogger(__name__)

SESSION_COOKIE = "ws_session"
# 서명 검증 상한 — backend(deps.SESSION_MAX_AGE, 로그인 기억 기간의 최댓값 365일)와 동일하다.
# 실제 수명은 backend 세션 레지스트리(Redis TTL)가 정하며, 그 판정은 backend 내부 API 로 받는다.
SESSION_MAX_AGE = 86400 * 365
# backend 의 판정을 받지 못한 경우(키 미설정·연결 실패)의 서명 상한
FALLBACK_MAX_AGE = 86400 * 30
SESSION_CHECK_TIMEOUT = 3.0

_signer = URLSafeTimedSerializer(settings.secret_key)

# 상한 5 + 5 — backend 의 연결 수와 합하여 PostgreSQL 의 max_connections 를 넘지 않게 한다(backend/app/db/session.py)
engine = create_async_engine(settings.database_url, pool_pre_ping=True, pool_size=5, max_overflow=5)
Session = async_sessionmaker(engine, expire_on_commit=False)


async def get_db():
    """FastAPI 의존성. 테스트는 dependency_overrides 로 교체한다."""
    async with Session() as db:
        yield db


@dataclass(frozen=True)
class Identity:
    id: str
    username: str
    display_name: str
    email: str
    is_admin: bool
    is_active: bool


# ORM 모델을 복제하지 않고 필요한 컬럼만 직접 조회한다. backend 의 models.py 를
# 가져오면 스키마 변경 시마다 두 서비스의 동시 배포가 강제된다.
_USER_COLS = (
    "id, username, coalesce(display_name, username) AS display_name, "
    "coalesce(email, '') AS email, is_admin, is_active, token_version"
)


async def get_user_by_id(db: AsyncSession, user_id: str) -> tuple[Identity, int] | None:
    row = (
        await db.execute(
            text(f"SELECT {_USER_COLS} FROM users WHERE id = :i"), {"i": user_id}
        )
    ).mappings().first()
    return _to_identity(row) if row else None


async def get_user_by_username(db: AsyncSession, username: str) -> tuple[Identity, int] | None:
    row = (
        await db.execute(
            text(f"SELECT {_USER_COLS} FROM users WHERE lower(username) = lower(:u)"),
            {"u": username},
        )
    ).mappings().first()
    return _to_identity(row) if row else None


async def list_users(db: AsyncSession, *, active_only: bool = True) -> list[Identity]:
    q = f"SELECT {_USER_COLS} FROM users"
    if active_only:
        q += " WHERE is_active"
    q += " ORDER BY username"
    rows = (await db.execute(text(q))).mappings().all()
    return [_to_identity(r)[0] for r in rows]


def _to_identity(row) -> tuple[Identity, int]:
    return (
        Identity(
            id=row["id"],
            username=row["username"],
            display_name=row["display_name"],
            email=row["email"],
            is_admin=bool(row["is_admin"]),
            is_active=bool(row["is_active"]),
        ),
        int(row["token_version"]),
    )


@dataclass(frozen=True)
class SessionInfo:
    """검증을 통과한 세션. signed_at 은 쿠키 서명 시각이다(backend 가 로그인 시 서명한다)."""

    identity: Identity
    signed_at: datetime
    sid: str
    # 보안 정책상 2단계 인증 등록이 필수이나 미등록 상태 — 어설션을 발급하지 않는다.
    mfa_setup_required: bool = False
    # 이 세션이 2단계 인증을 거쳤는지 여부
    mfa: bool = False


async def check_backend_session(cookie: str) -> dict | None:
    """backend 내부 API(/api/internal/sessions/check)에 세션 판정을 요청한다.

    반환: backend 응답(valid 키를 포함한 dict) 또는 None(판정 불가 — 키 미설정·연결 실패·오류 응답).
    """
    if not settings.internal_api_key:
        logger.warning("INTERNAL_API_KEY 가 없어 세션 폐기 여부를 확인할 수 없음 — 서명·token_version 만 검사")
        return None
    try:
        async with httpx.AsyncClient(timeout=SESSION_CHECK_TIMEOUT) as client:
            r = await client.post(
                f"{settings.backend_url.rstrip('/')}/api/internal/sessions/check",
                json={"cookie": cookie},
                headers={"X-Internal-Key": settings.internal_api_key},
            )
        if r.status_code != 200:
            logger.warning("세션 판정 API 응답 이상: HTTP %s", r.status_code)
            return None
        body = r.json()
        return body if isinstance(body, dict) and "valid" in body else None
    except Exception as exc:  # noqa: BLE001
        logger.warning("세션 판정 API 호출 실패: %s", type(exc).__name__)
        return None


async def get_system_setting(db: AsyncSession, key: str) -> str | None:
    """backend 의 system_settings 값 하나(읽기 전용)."""
    return (await db.execute(text("SELECT value FROM system_settings WHERE key = :k"), {"k": key})).scalar_one_or_none()


async def local_mfa_setup_required(db: AsyncSession | None, identity: Identity) -> bool:
    """backend 의 판정을 받지 못한 경우의 2단계 등록 강제 판정 — backend security_policy.totp_setup_required 와 같은 규칙.

    auth.require_2fa(off|admins|all) 대상이면서 OTP 앱(users.totp_secret)이 없으면 참. 읽지 못하면 거짓(정책 기본값 off).
    """
    if db is None:
        return False
    try:
        policy = (await get_system_setting(db, "auth.require_2fa")) or "off"
        if policy != "all" and not (policy == "admins" and identity.is_admin):
            return False
        has_totp = (
            await db.execute(text("SELECT totp_secret IS NOT NULL AND totp_secret <> '' FROM users WHERE id = :i"),
                             {"i": identity.id})
        ).scalar_one_or_none()
    except Exception as exc:  # noqa: BLE001
        logger.warning("2단계 등록 정책 조회 실패: %s", type(exc).__name__)
        await db.rollback()
        return False
    return not has_totp


async def resolve_session_info(db: AsyncSession, cookie: str | None) -> SessionInfo | None:
    """backend 가 발급한 ws_session 쿠키를 검증하여 세션 정보를 반환한다.

    서명 검증 → 사용자 조회 → **token_version 대조** → backend 의 세션 판정(내부 API) 순으로 수행한다.
    backend 의 판정은 기기별 로그아웃(sid 레지스트리)·유휴 로그아웃·2단계 인증 등록 강제를 포함한다. tv 만 검사하면
    개별로 종료한 세션이나 유휴 만료된 쿠키로 SP 로그인이 계속된다.

    backend 의 판정을 받지 못하면(키 미설정·연결 실패) 서명·tv 만 검사하되, 서명 상한을 FALLBACK_MAX_AGE(30일)로
    줄이고 2단계 등록 강제는 DB 를 직접 조회하여 판정한다. backend 가 Redis 장애 시 tv 만으로 통과시키는 것과 같은 선택이다.
    """
    if not cookie:
        return None
    try:
        data, signed_at = _signer.loads(cookie, max_age=SESSION_MAX_AGE, return_timestamp=True)
    except BadSignature:
        return None
    if not isinstance(data, dict) or "user_id" not in data:
        return None
    if data.get("purpose"):
        # 2단계 인증 임시 토큰 등 목적 토큰은 세션이 아니다(backend verify_session_data 와 동일)
        return None

    found = await get_user_by_id(db, data["user_id"])
    if not found:
        return None
    identity, token_version = found
    if not identity.is_active:
        return None
    if data.get("tv") != token_version:
        logger.info("세션 거부: token_version 불일치 user=%s", identity.username)
        return None

    verdict = await check_backend_session(cookie)
    if verdict is not None:
        if not verdict.get("valid") or verdict.get("user_id") != identity.id:
            logger.info("세션 거부: backend 판정 무효(폐기·유휴 만료 등) user=%s", identity.username)
            return None
        mfa_setup = bool(verdict.get("mfa_setup_required"))
        mfa = bool(verdict.get("mfa"))
    else:
        if (datetime.now(signed_at.tzinfo) - signed_at).total_seconds() > FALLBACK_MAX_AGE:
            return None
        mfa = "mfa" in (data.get("amr") or [])
        # 쿠키의 amr 은 backend 가 서명한 값이다. 외부 IdP 나 Duo 로 2단계를 거친 세션은 OTP 앱이 없어도 등록을 요구하지 않는다
        mfa_setup = not mfa and await local_mfa_setup_required(db, identity)
    return SessionInfo(identity=identity, signed_at=signed_at, sid=str(data.get("sid") or ""),
                       mfa_setup_required=mfa_setup, mfa=mfa)


async def resolve_logout_identity(db: AsyncSession, cookie: str | None) -> Identity | None:
    """로그아웃을 전파할 사용자. 서명과 token_version 만 확인한다.

    유휴 로그아웃 등으로 워크스페이스 세션이 먼저 종료되어도 SP 에는 세션이 남아 있으므로, 그 경우에도 전파해야 한다.
    전파는 SP 의 세션을 종료하는 동작이므로 같은 사용자의 서명된 쿠키만 확인하면 충분하다.
    """
    try:
        data = _signer.loads(cookie or "", max_age=SESSION_MAX_AGE)
    except BadSignature:
        return None
    if not isinstance(data, dict) or "user_id" not in data or data.get("purpose"):
        return None
    found = await get_user_by_id(db, data["user_id"])
    return found[0] if found and data.get("tv") == found[1] else None


async def resolve_session(db: AsyncSession, cookie: str | None) -> Identity | None:
    """resolve_session_info 의 결과에서 신원만 반환한다."""
    info = await resolve_session_info(db, cookie)
    return info.identity if info else None


async def get_group_names(db: AsyncSession, user_id: str) -> list[str]:
    """사용자가 속한 워크스페이스 그룹 이름(groups·group_members 는 backend 소유, 읽기 전용)."""
    rows = (
        await db.execute(
            text(
                "SELECT g.name FROM groups g "
                "JOIN group_members m ON m.group_id = g.id "
                "WHERE m.user_id = :u"
            ),
            {"u": user_id},
        )
    ).scalars().all()
    return sorted({r for r in rows if r})


async def get_group_ids(db: AsyncSession, user_id: str) -> set[str]:
    """사용자가 속한 워크스페이스 그룹 id."""
    return set((await db.execute(text("SELECT group_id FROM group_members WHERE user_id = :u"), {"u": user_id})).scalars().all())


async def get_saml_registry(db: AsyncSession) -> list[dict] | None:
    """관리 화면에 등록한 SAML SP(backend 의 sso_apps 표, 읽기 전용).

    backend 가 표를 만들기 전이거나 DB 에 장애가 있으면 None 이다. 호출자는 직전의 등록부를 유지한다.
    """
    try:
        rows = await db.execute(text(
            "SELECT entity_id, name, enabled, config, allowed_groups FROM sso_apps WHERE protocol = 'saml' ORDER BY entity_id"))
        return [dict(r) for r in rows.mappings().all()]
    except Exception as exc:  # noqa: BLE001
        logger.warning("SP 등록부 조회 실패: %s", type(exc).__name__)
        await db.rollback()
        return None


async def revoke_backend_session(sid: str, user_id: str) -> bool:
    """backend 내부 API 로 워크스페이스 세션을 종료한다. 실패하면 False."""
    if not settings.internal_api_key or not sid:
        return False
    try:
        async with httpx.AsyncClient(timeout=SESSION_CHECK_TIMEOUT) as client:
            r = await client.post(
                f"{settings.backend_url.rstrip('/')}/api/internal/sessions/revoke",
                json={"sid": sid, "user_id": user_id},
                headers={"X-Internal-Key": settings.internal_api_key},
            )
        return r.status_code == 200 and bool(r.json().get("ok"))
    except Exception as exc:  # noqa: BLE001
        logger.warning("세션 종료 API 호출 실패: %s", type(exc).__name__)
        return False
