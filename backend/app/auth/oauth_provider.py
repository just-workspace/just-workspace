"""Portal OIDC provider — exposes authorize/token/userinfo for Gitea etc."""

import base64
import binascii
import hashlib
import hmac
import json
import logging
import secrets
import time
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Cookie, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse
from itsdangerous import BadSignature
import jwt
from jwt import PyJWTError as JWTError   # 기존 python-jose 의 JWTError 대체
from pydantic import BaseModel
from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from urllib.parse import parse_qs, parse_qsl, quote, unquote_plus, urlencode, urlparse

from app.config import get_settings
from app.rate_limit import limiter
from app.db.models import OAuthConsent, OAuthDynamicClient, User
from app.db.session import get_db
from app.auth import backchannel
from app.auth import jwks as jwks_mod
from app.auth import mfa as mfa_mod
from app.auth import sessions as sess_mod
from app.auth import sso_apps
from app.auth.deps import SESSION_COOKIE, signer, unsign_value
from app.auth.oauth_store import (
    CODE_TTL,
    REFRESH_TOKEN_TTL,
    AuthorizationCode,
    RefreshReuseError,
    consume_code_async,
    hash_client_secret,
    hash_refresh_token,
    issue_refresh_token,
    mark_code_used,
    pop_used_code,
    revoke_refresh_by_hash,
    rotate_refresh_token,
    store_code_async,
)

logger = logging.getLogger(__name__)
settings = get_settings()
router = APIRouter(prefix="/oauth", tags=["oauth-provider"])
# Root-level discovery routes (no prefix) — RFC 8414 / RFC 9728 require issuer
# to be the app root, so these are registered separately in main.py.
root_router = APIRouter(tags=["oauth-discovery"])

# 서명 알고리즘.
#   OIDC Discovery 1.0 은 id_token_signing_alg_values_supported 에 RS256 을
#   MUST 로 규정한다. 대칭키(HS256)로는 표준 RP 가 서명을 검증할 수 없다.
#   서명·검증 모두 RS256(app/auth/jwks.py 의 키)만 사용한다.
JWT_ALGORITHM = "RS256"
ACCESS_TOKEN_TTL = 3600  # 1 hour

# Scopes the provider advertises / recognises.
SUPPORTED_SCOPES = ["openid", "profile", "email", "groups", "mcp:read", "mcp:write"]
MCP_SCOPES = {"mcp:read", "mcp:write"}

# ID 토큰·UserInfo 가 반환할 수 있는 클레임(OIDC Discovery claims_supported).
CLAIMS_SUPPORTED = [
    "iss", "sub", "aud", "exp", "iat", "nonce", "sid",
    "preferred_username", "name", "email", "groups",
    # 인증 시각과 인증 방식(RFC 8176 amr, app/auth/mfa.py)
    "auth_time", "amr", "acr",
]

# 하위 호환용 관리자 표식. 기존부터 groups 는 ["admin"] 또는 [] 였으며, 기존 RP 가 이 값으로
# 관리자를 판별할 수 있다. 따라서 워크스페이스 그룹 중 이름이 이 값과 동일한 것은 반환하지
# 않는다. 비관리자가 "admin" 이라는 이름의 그룹에 속한 것만으로 관리자 표식이 생성되어서는 안 된다.
ADMIN_GROUP_MARKER = "admin"


def _mcp_resource(sub: str = "") -> str:
    """Canonical MCP resource URL. Must match the connector URL char-for-char
    (no trailing slash) — used both in metadata and as token ``aud``."""
    base = (settings.mcp_public_url or settings.app_url).rstrip("/")
    return f"{base}/api/mcp/{sub}" if sub else f"{base}/api/mcp"


# RFC 9068 — JWT 액세스 토큰 헤더 typ
ACCESS_TOKEN_TYP = "at+jwt"


def _authorization_server_metadata() -> dict:
    """Shared payload for all three discovery routes (root + legacy delegate)."""
    base = settings.app_url
    return {
        "issuer": base,
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "userinfo_endpoint": f"{base}/oauth/userinfo",
        "revocation_endpoint": f"{base}/oauth/revoke",
        # RFC 7662
        "introspection_endpoint": f"{base}/oauth/introspect",
        "introspection_endpoint_auth_methods_supported": ["client_secret_post", "client_secret_basic"],
        # OpenID Connect RP-Initiated Logout 1.0
        "end_session_endpoint": f"{base}/oauth/logout",
        # RFC 7591 Dynamic Client Registration — claude.ai auto-registers here so
        # the user needs no manual Client ID/Secret (login-only UX).
        "registration_endpoint": f"{base}/oauth/register",
        "response_types_supported": ["code"],
        "grant_types_supported": ["authorization_code", "refresh_token", "client_credentials"],
        "subject_types_supported": ["public"],
        # OIDC Discovery 1.0: jwks_uri 는 REQUIRED, RS256 은 MUST.
        "jwks_uri": f"{base}/oauth/jwks.json",
        "id_token_signing_alg_values_supported": [JWT_ALGORITHM],
        "scopes_supported": SUPPORTED_SCOPES,
        "claims_supported": CLAIMS_SUPPORTED,
        "code_challenge_methods_supported": ["S256"],
        # OIDC Core §3.1.2.1 — 실제로 처리하는 값만 광고한다.
        "prompt_values_supported": ["none", "consent", "login"],
        # OIDC Discovery §3 — acr_values 로 2단계 인증 세션을 요구할 수 있다(미충족 시 재인증)
        "acr_values_supported": mfa_mod.ACR_VALUES_SUPPORTED,
        # RFC 9207 — authorization response 에 iss 를 포함한다.
        "authorization_response_iss_parameter_supported": True,
        # OpenID Connect Back-Channel Logout 1.0 §2.1 — 워크스페이스 세션 종료 시
        # 정적 클라이언트의 backchannel_logout_uri 로 logout_token 을 송신한다. sid 를 함께
        # 포함하므로 session_supported 도 참이다(ID 토큰에도 동일한 sid 를 포함한다).
        "backchannel_logout_supported": True,
        "backchannel_logout_session_supported": True,
        "token_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "private_key_jwt",   # RFC 7523 — 정적 클라이언트에 공개키(jwks)를 등록한 경우
            "none",   # 공개 클라이언트(데스크톱 앱) — PKCE 로 증명한다
        ],
        "token_endpoint_auth_signing_alg_values_supported": ["RS256", "ES256"],
        "revocation_endpoint_auth_methods_supported": [
            "client_secret_post",
            "client_secret_basic",
            "none",
        ],
        # OIDC Discovery §3 — 기본값(query·fragment)과 다르므로 명시한다. code 응답은 query 만 사용한다.
        "response_modes_supported": ["query"],
        # 기본값이 true 이므로 명시하지 않으면 request_uri 를 지원한다고 공표하는 것이 된다.
        "request_uri_parameter_supported": False,
        "request_parameter_supported": False,
        "claims_parameter_supported": False,
    }


# RFC 6749 §5.1 — 토큰 엔드포인트 응답에는 no-store 가 REQUIRED 이다.
# 누락 시 중간 프록시나 브라우저가 액세스/리프레시 토큰을 캐시할 수 있다.
NO_STORE = {"Cache-Control": "no-store", "Pragma": "no-cache"}


def _token_response(content: dict, status: int = 200) -> JSONResponse:
    """토큰 엔드포인트 전용 응답 — 항상 no-store 를 포함한다."""
    return JSONResponse(status_code=status, content=content, headers=NO_STORE)


def _oauth_error(error: str, description: str, status: int = 400) -> JSONResponse:
    """RFC 6749 §5.2 token-endpoint error response."""
    return _token_response(
        {"error": error, "error_description": description}, status
    )


# ── Helpers ──────────────────────────────────────────────────


# 코어와 함께 배포하는 1st-party 클라이언트. 사이트별로 .env 에 수동 등록하지 않아도
# 데스크톱 앱(apps/desktop)이 로그인할 수 있어야 한다. 동일 id 가 OAUTH_CLIENTS_JSON 에
# 있으면 해당 설정이 우선한다.
BUILTIN_CLIENTS = {
    "desktop-app": {
        "public": True,
        "trusted": True,
        "client_name": "Just Workspace 데스크톱",
        "scopes": ["openid", "profile", "email"],
        # 루프백: 포트는 앱이 매번 선택한다(RFC 8252 §7.3, _redirect_uri_allowed 가 포트를 무시)
        "redirect_uris": ["http://127.0.0.1/callback"],
    },
}


def _get_clients() -> dict:
    return {**BUILTIN_CLIENTS, **json.loads(settings.oauth_clients_json)}


# Scopes a DCR (RFC 7591) client may ever hold. mcp:write 는 관리자가 AI 쓰기를 허용한 경우로 한정한다
# (app.mcp.access.write_enabled). 쓰기 도구는 토큰에 mcp:write 가 있을 때만 노출되며,
# high 위험 작업은 승인 대기함을 경유한다. 읽기 전용 주소(/api/mcp/read)는 쓰기 스코프가 있어도 읽기 도구만 노출한다.
DCR_ALLOWED_SCOPES = {"mcp:read"}
DCR_WRITE_SCOPES = {"mcp:read", "mcp:write"}


def static_client_cfg(client_id: str, cfg: dict) -> dict:
    """OAUTH_CLIENTS_JSON 형식의 항목 → _lookup_client 의 정규화된 형태. 앱 등록부(app/auth/sso_apps.py)도 같은 형식을 사용한다."""
    return {
        "redirect_uris": cfg.get("redirect_uris", []),
        "scopes": cfg.get("scopes"),
        "secret": cfg.get("secret"),
        "secret_hash": None,
        "dynamic": False,
        # 1st-party 클라이언트만 동의를 생략한다(OAUTH_CLIENTS_JSON 에 명시).
        "trusted": bool(cfg.get("trusted")),
        # 이 클라이언트의 액세스 토큰으로 일반 API 를 호출할 수 있는지 여부(client_api_access). 생략하면 공개 1st-party 앱만 허용한다
        "api_access": cfg.get("api_access"),
        "client_name": cfg.get("client_name") or client_id,
        # 공개 클라이언트 = 비밀키를 안전하게 보관할 수 없는 네이티브 앱(RFC 8252).
        # PKCE 로만 증명한다.
        "public": bool(cfg.get("public")),
        # PKCE 를 전송하지 못하는 기존 RP 에만 명시적으로 지정한다(공개 클라이언트·MCP 스코프는 예외 불가)
        "pkce_optional": bool(cfg.get("pkce_optional")),
        # RP-Initiated Logout — 로그아웃 후 복귀할 주소(정확히 일치하는 경우만 허용)
        "post_logout_redirect_uris": list(cfg.get("post_logout_redirect_uris") or []),
        # client_credentials 등 추가 grant 허용(명시한 정적 클라이언트만 해당)
        "grant_types": list(cfg.get("grant_types") or ["authorization_code", "refresh_token"]),
        # private_key_jwt 용 공개키(JWK 배열, 인라인 지정만 허용 — 외부 URL 을 조회하지 않는다)
        "jwks": list((cfg.get("jwks") or {}).get("keys") or []) if isinstance(cfg.get("jwks"), dict) else [],
        # RFC 8707 — 해당 클라이언트가 추가로 요청할 수 있는 resource
        "resources": list(cfg.get("resources") or []),
    }


async def _lookup_client(db: AsyncSession, client_id: str) -> dict | None:
    """Resolve a client_id: builtin → SSO app registry (sso_apps) → static map → dynamic (RFC 7591 DCR) table.
    Returns a normalized cfg dict, or None if unknown. 등록부에서 끈 앱은 .env 에 같은 항목이 있어도 None 이다.

    Normalized shape (both sources):
      - ``redirect_uris``: list[str] (exact-match whitelist, no wildcards)
      - ``scopes``: list[str] | None  (None = legacy client, unrestricted)
      - ``secret``: plaintext secret (static clients only)
      - ``secret_hash``: SHA-256 hex (registry and dynamic clients)
      - ``dynamic``: bool
      - ``app_id``·``skip_consent``·``allowed_groups``: registry apps only
    """
    if client_id not in BUILTIN_CLIENTS and (app := await sso_apps.get_oidc(db, client_id)):
        return sso_apps.client_cfg(app) if app.enabled else None
    cfg = _get_clients().get(client_id)
    if cfg is not None:
        return static_client_cfg(client_id, cfg)

    row = (
        await db.execute(
            select(OAuthDynamicClient).where(
                OAuthDynamicClient.client_id == client_id
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return None
    return {
        "redirect_uris": json.loads(row.redirect_uris),
        "scopes": json.loads(row.scopes),
        "secret": None,
        "secret_hash": row.client_secret_hash,
        "dynamic": True,
        # DCR 클라이언트는 누구나 등록할 수 있으므로 절대 신뢰하지 않는다.
        "trusted": False,
        # DCR 은 누구나 등록할 수 있으므로 공개 클라이언트로 승격하지 않는다.
        "public": False,
        "client_name": row.client_name or client_id,
        "logo_uri": row.logo_uri,
        "client_uri": row.client_uri,
        "policy_uri": row.policy_uri,
        "tos_uri": row.tos_uri,
    }


async def _touch_dynamic_client(db: AsyncSession, client_id: str) -> None:
    """Best-effort last_used_at bump for a dynamic client (on token issuance)."""
    await db.execute(
        update(OAuthDynamicClient)
        .where(OAuthDynamicClient.client_id == client_id)
        .values(last_used_at=datetime.now(timezone.utc))
    )
    await db.commit()


# ── 동적 등록(DCR) 클라이언트 정리 ─────────────────────────
# /oauth/register 는 인증 없이 공개되므로, 토큰을 한 번도 받지 않은 등록이 전역 상한
# (oauth_dynamic_clients_max)을 채우면 정상 MCP 커넥터 등록이 계속 거부된다.
# 정리 대상은 "한 번도 토큰을 발급받지 않았고(last_used_at 없음) 일정 시간이 지난" 행뿐이다.
# 토큰을 한 번이라도 받은 클라이언트(실사용 커넥터)는 관리자가 직접 지우기 전까지 남는다.


async def purge_unused_dynamic_clients(db: AsyncSession, older_than: timedelta,
                                       limit: int | None = None) -> int:
    """토큰을 한 번도 받지 않고 ``older_than`` 이 지난 DCR 클라이언트를 오래된 순으로 지운다.

    ``limit`` 이 있으면 그 수만큼만 지운다(상한 도달 시 밀어내기용). 지운 행의 동의 기록도 함께 지운다.
    반환: 지운 클라이언트 수. 커밋은 호출부가 한다.
    """
    cutoff = datetime.now(timezone.utc) - older_than
    q = (select(OAuthDynamicClient.client_id)
         .where(OAuthDynamicClient.last_used_at.is_(None), OAuthDynamicClient.created_at < cutoff)
         .order_by(OAuthDynamicClient.created_at))
    if limit is not None:
        q = q.limit(max(0, int(limit)))
    ids = list((await db.execute(q)).scalars().all())
    if not ids:
        return 0
    await db.execute(delete(OAuthConsent).where(OAuthConsent.client_id.in_(ids)))
    await db.execute(delete(OAuthDynamicClient).where(OAuthDynamicClient.client_id.in_(ids)))
    return len(ids)


async def delete_dynamic_client(db: AsyncSession, client_id: str) -> bool:
    """관리자 삭제 — DCR 클라이언트 행과 동의 기록을 지우고 남은 리프레시 토큰을 폐기한다.

    이미 발급된 액세스 토큰(수명 1시간)은 만료까지 남는다. 커밋은 호출부가 한다.
    """
    from app.db.models import OAuthRefreshToken

    row = (await db.execute(select(OAuthDynamicClient).where(
        OAuthDynamicClient.client_id == client_id))).scalar_one_or_none()
    if row is None:
        return False
    now = datetime.now(timezone.utc)
    await db.execute(update(OAuthRefreshToken)
                     .where(OAuthRefreshToken.client_id == client_id, OAuthRefreshToken.revoked_at.is_(None))
                     .values(revoked_at=now))
    await db.execute(delete(OAuthConsent).where(OAuthConsent.client_id == client_id))
    await db.delete(row)
    return True


async def run_dcr_cleanup() -> None:
    """한 시간마다 미사용 DCR 클라이언트 정리 — 한 워커만(Redis 락). Redis 가 없으면 이번 회차는 건너뛴다."""
    import asyncio

    from app.db.session import async_session
    while True:
        try:
            from app.chat.redis_client import get_redis
            r = await get_redis()
            if await r.set("oauth:dcr:cleanup", "1", nx=True, ex=3000):
                async with async_session() as db:
                    n = await purge_unused_dynamic_clients(
                        db, timedelta(hours=max(1, settings.oauth_dcr_unused_ttl_hours)))
                    await db.commit()
                if n:
                    logger.info("DCR: 미사용 동적 클라이언트 %d개 정리", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[dcr] 미사용 동적 클라이언트 정리 실패: %s", e)
        await asyncio.sleep(3600)


async def _sign(db: AsyncSession, payload: dict, typ: str | None = None) -> str:
    """활성 RSA 키로 서명한다. ``kid`` 헤더가 있어야 RP 가 JWKS 에서 키를 선택할 수 있다.

    ``typ`` 은 토큰 종류를 헤더로 구분한다(액세스 토큰 at+jwt, 로그아웃 토큰 logout+jwt 등).
    동일 키로 서명한 다른 종류의 토큰이 다른 용도로 사용되는 것을 방지한다.
    """
    key = await jwks_mod.get_active_key(db)
    headers = {"kid": key.kid}
    if typ:
        headers["typ"] = typ
    return jwt.encode(payload, key.private_pem, algorithm=key.algorithm, headers=headers)


async def _create_access_token(
    db: AsyncSession, user_id: str, scope: str | None = None,
    aud: str | None = None, client_id: str | None = None,
    tv: int | None = None, auth_info: dict | None = None,
) -> str:
    now = int(time.time())
    payload = {
        "sub": user_id,
        "iss": settings.app_url,
        "iat": now,
        "exp": now + ACCESS_TOKEN_TTL,
        # RFC 9068 §2.2 — jti 필수. 개별 토큰 폐기·재사용 추적의 기준이 된다.
        "jti": secrets.token_urlsafe(16),
        # 전환 기간 호환용(기존 검증부가 이 값을 확인한다). 판정 기준은 헤더 typ=at+jwt 이다.
        "type": "workspace_oauth",
    }
    # RFC 9068 §2.2 — aud 필수. resource 를 지정한 토큰(MCP)은 해당 resource, 그 외는 워크스페이스 API.
    # API 대상 토큰은 MCP 엔드포인트(aud 가 MCP resource 와 일치해야 함)에서 계속 거부된다.
    payload["aud"] = aud or api_audience()
    if scope:
        payload["scope"] = scope
    # RFC 9068 §2.2 — 발급 대상 클라이언트를 기록한다(감사/철회에 필요).
    if client_id:
        payload["client_id"] = client_id
    # 발급 시점의 사용자 token_version. 비밀번호 변경·강제 로그아웃으로 값이 증가하면 해당 토큰을
    # 일반 API 에서 거부한다(app.auth.deps). 클레임이 없는 기존 토큰은 그대로 허용한다. 배포 시점에
    # 기발급된 토큰(데스크톱 앱·MCP 커넥터)이 일괄 무효화되는 것을 방지하기 위함이다.
    if tv is not None:
        payload["tv"] = tv
    # RFC 9068 §2.2.1 — 인증 정보(auth_time·amr·acr). 인가 코드로 발급할 때만 포함한다. 리프레시로 받은 토큰의 발급 시점에는
    # 사용자의 인증이 없었다
    payload.update({k: v for k, v in (auth_info or {}).items() if v})
    return await _sign(db, payload, typ=ACCESS_TOKEN_TYP)


# ── 액세스 토큰 폐기 목록(RFC 7009) — jti 를 만료 시각까지 Redis 에 보관한다 ──
_AT_DENY = "oauth:at:deny:"


async def deny_access_token(payload: dict) -> None:
    jti, exp = payload.get("jti"), int(payload.get("exp") or 0)
    ttl = exp - int(time.time())
    if not jti or ttl <= 0:
        return
    try:
        from app.chat.redis_client import get_redis
        await (await get_redis()).setex(_AT_DENY + str(jti), ttl + 30, "1")
    except Exception as e:  # noqa: BLE001
        logger.warning("[oauth] 액세스 토큰 폐기 기록 실패: %s", e)


async def access_token_denied(payload: dict) -> bool:
    """폐기된 jti 인지 판정한다. Redis 장애 시에는 통과시킨다(세션 레지스트리와 동일한 fail-open)."""
    jti = payload.get("jti")
    if not jti:
        return False
    try:
        from app.chat.redis_client import get_redis
        return bool(await (await get_redis()).get(_AT_DENY + str(jti)))
    except Exception:  # noqa: BLE001
        return False


def api_audience() -> str:
    """resource 없이 발급한 액세스 토큰의 aud — 워크스페이스 API."""
    return f"{settings.app_url}/api"


def is_access_token(token: str, payload: dict) -> bool:
    """본 서버가 발급한 액세스 토큰인지 판정한다 — 헤더 typ=at+jwt(RFC 9068). 전환 기간에는 기존 type 클레임도 인정한다.

    ID 토큰·로그아웃 토큰 등은 동일 키로 서명되어 있어도 여기서 제외된다.
    """
    try:
        typ = (jwt.get_unverified_header(token).get("typ") or "").lower()
    except JWTError:
        typ = ""   # 서명 검증은 호출자가 이미 수행했다 — 헤더를 읽을 수 없으면 클레임으로만 판정한다
    if typ in (ACCESS_TOKEN_TYP, "application/at+jwt"):
        return True
    return payload.get("type") == "workspace_oauth" and not payload.get("nonce")


async def verify_access_token(db: AsyncSession, token: str, *, allow_retired: bool = False, **kw) -> dict:
    """발행한 서명 키(RS256, 교체 중이면 복수)로 검증한다. 일치하는 키가 없으면 JWTError.

    활성·다음 키와 폐기 후 토큰 수명 이내의 키만 사용한다(jwks.get_verification_keys). ``allow_retired`` 는 만료된 토큰도
    허용하는 로그아웃 id_token_hint 와 같이 권한을 부여하지 않는 식별 용도에만 사용한다.
    """
    keys = (await jwks_mod.get_all_keys(db)) if allow_retired else (await jwks_mod.get_verification_keys(db))
    try:
        kid = jwt.get_unverified_header(token).get("kid")
    except JWTError:
        kid = None
    if kid:   # RFC 7515 — kid 가 있으면 해당 키로만 검증한다
        keys = [k for k in keys if k.kid == kid]
    last: Exception | None = None
    for k in keys:
        try:
            return jwt.decode(token, k.public_pem, algorithms=[k.algorithm], **kw)
        except JWTError as e:
            last = e
    raise last or JWTError("no usable key")


def _parse_basic_auth(header: str) -> tuple[str, str] | None:
    if not header.startswith("Basic "):
        return None
    try:
        decoded = base64.b64decode(header[6:]).decode()
        client_id, client_secret = decoded.split(":", 1)
        # RFC 6749 §2.3.1 — Basic 의 id·secret 은 application/x-www-form-urlencoded 로 인코딩되어 전달된다.
        return unquote_plus(client_id), unquote_plus(client_secret)
    except (binascii.Error, UnicodeDecodeError, ValueError):
        return None


# ── Consent ──────────────────────────────────────────────────
#
# /oauth/authorize 가 세션만 확인하고 즉시 code 를 발급하면, 공개 DCR(/oauth/register)과
# 결합해 "링크 한 번 클릭 → 무음 인가" 가 성립한다. 공격자가 클라이언트 본인이므로
# PKCE 와 state 모두 방어 수단이 되지 않는다. 따라서 코드 발급 전에 사용자 동의를 받는다.

# 동의 요청 토큰의 서명 salt — 세션 쿠키와 동일한 serializer 를 사용하되 salt 로 용도를
# 분리하여, 한쪽 토큰을 다른 쪽에 사용할 수 없게 한다.
CONSENT_SALT = "oauth-consent-request"
CONSENT_REQUEST_TTL = 600  # 10분

# 사용자가 읽을 수 있는 스코프 설명(동의 화면에 그대로 표시된다).
SCOPE_DESCRIPTIONS = {
    "openid": "로그인 정보(사용자 식별자)",
    "profile": "이름·표시이름",
    "email": "이메일 주소",
    "groups": "소속 그룹 이름",
    "mcp:read": "파일·메일·노트 등 워크스페이스 데이터 읽기",
    "mcp:write": "워크스페이스 데이터 쓰기·수정",
}


def _client_is_trusted(client_cfg: dict) -> bool:
    """동의를 생략할 수 있는 1st-party 클라이언트 여부.

    정적 클라이언트(OAUTH_CLIENTS_JSON)에 ``"trusted": true`` 가 있는 경우에만 참.
    DCR 클라이언트는 누구나 등록할 수 있으므로 **절대** 신뢰하지 않는다.
    """
    return bool(client_cfg.get("trusted")) and not client_cfg.get("dynamic")


def client_api_access(client_cfg: dict) -> bool:
    """이 클라이언트에 발급한 액세스 토큰을 워크스페이스 일반 API 의 인증으로 허용할지 여부.

    ``trusted`` 는 동의 화면을 생략한다는 의미이다. 이 값만으로 허용하면 로그인만 연동한 서비스(Git 구역의 Gitea 등)가 받은 토큰으로
    해당 사용자의 메일·파일·관리 API 를 호출할 수 있다. 비밀값을 사용하는 클라이언트는 ``"api_access": true`` 를 명시한 경우에만
    허용하고, 생략하면 1st-party 공개 클라이언트(데스크톱 앱 등 네이티브 앱)만 허용한다.
    """
    if not _client_is_trusted(client_cfg):
        return False
    if client_cfg.get("api_access") is not None:
        return client_cfg["api_access"] is True
    return bool(client_cfg.get("public"))


async def _has_consent(db: AsyncSession, user_id: str, client_id: str,
                       requested: list[str]) -> bool:
    """요청 스코프가 기존 동의에 모두 포함되는지 여부."""
    row = (
        await db.execute(
            select(OAuthConsent).where(
                OAuthConsent.user_id == user_id,
                OAuthConsent.client_id == client_id,
                OAuthConsent.revoked_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        return False
    granted = set((row.scopes or "").split())
    return all(s in granted for s in requested)


async def _record_consent(db: AsyncSession, user_id: str, client_id: str,
                          requested: list[str]) -> None:
    """동의를 저장한다. 기존 동의가 있으면 스코프를 합집합으로 확장한다."""
    row = (
        await db.execute(
            select(OAuthConsent).where(
                OAuthConsent.user_id == user_id,
                OAuthConsent.client_id == client_id,
            )
        )
    ).scalar_one_or_none()
    if row is None:
        db.add(OAuthConsent(user_id=user_id, client_id=client_id,
                            scopes=" ".join(sorted(set(requested)))))
    else:
        merged = set((row.scopes or "").split()) | set(requested)
        row.scopes = " ".join(sorted(merged))
        row.revoked_at = None
        row.granted_at = datetime.now(timezone.utc)
    await db.commit()


def _client_display_name(client_id: str, client_cfg: dict) -> str:
    return client_cfg.get("client_name") or client_id


# ── OIDC / OAuth Discovery ───────────────────────────────────


@router.get("/.well-known/openid-configuration")
async def openid_configuration_legacy():
    """Legacy path — kept as a thin delegate so existing Gitea SSO config that
    points here keeps working."""
    return _authorization_server_metadata()


@root_router.get("/.well-known/oauth-authorization-server")
async def oauth_authorization_server():
    return _authorization_server_metadata()


@root_router.get("/.well-known/openid-configuration")
async def openid_configuration_root():
    return _authorization_server_metadata()


# ── WebFinger(RFC 7033) — OIDC 발급자 발견(OpenID Connect Discovery 1.0 §2) ──

OIDC_ISSUER_REL = "http://openid.net/specs/connect/1.0/issuer"


@root_router.get("/.well-known/webfinger", include_in_schema=False)
@limiter.limit("60/minute")
async def webfinger(request: Request, db: AsyncSession = Depends(get_db)):
    """이메일 주소로 발급자를 찾는 앱(Tailscale 등)을 위한 응답.

    이 서버의 메일 도메인에 속한 acct: 자원에만 응답하며, 사용자의 존재 여부와 관계없이 같은 내용을 반환한다(계정 열거 방지).
    등록부에 사용 중인 OIDC 앱이 없으면 제공하지 않는다(404).
    """
    headers = {"Access-Control-Allow-Origin": "*"}
    resource = (request.query_params.get("resource") or "").strip()
    if not resource:
        return JSONResponse({"error": "resource parameter is required"}, status_code=400, headers=headers)
    local, _, domain = resource.removeprefix("acct:").rpartition("@")
    if (not resource.startswith("acct:") or not local or len(resource) > 512
            or domain.lower().rstrip(".") != settings.domain.lower() or not await sso_apps.any_oidc_enabled(db)):
        return JSONResponse({"error": "unknown resource"}, status_code=404, headers=headers)
    rels = request.query_params.getlist("rel")
    links = [{"rel": OIDC_ISSUER_REL, "href": settings.app_url}] if not rels or OIDC_ISSUER_REL in rels else []
    return JSONResponse({"subject": resource, "links": links}, media_type="application/jrd+json", headers=headers)


@router.get("/jwks.json")
async def jwks(db: AsyncSession = Depends(get_db)):
    """RFC 7517 JWK Set — 공개키만 반환한다.

    회전된 키도 함께 포함한다. 이전 키로 서명된 토큰이 아직 유효한 상태에서 JWKS 에서
    제거하면 RP 가 검증에 실패한다.
    """
    return await jwks_mod.jwks_document(db)


# ── Protected Resource Metadata (RFC 9728) ───────────────────


def _protected_resource_metadata(resource: str, scopes: list[str]) -> dict:
    return {
        "resource": resource,
        "authorization_servers": [settings.app_url],
        "scopes_supported": scopes,
        "bearer_methods_supported": ["header"],
    }


@root_router.get("/.well-known/oauth-protected-resource")
async def protected_resource_root():
    return _protected_resource_metadata(
        _mcp_resource(), ["mcp:read", "mcp:write"]
    )


@root_router.get("/.well-known/oauth-protected-resource/api/mcp")
async def protected_resource_unified():
    # RFC 9728 §3.1 — 리소스 경로를 접미사로 붙인 형식. 루트 문서와 내용이 같다
    return _protected_resource_metadata(_mcp_resource(), ["mcp:read", "mcp:write"])


@root_router.get("/.well-known/oauth-protected-resource/api/mcp/read")
async def protected_resource_read():
    return _protected_resource_metadata(_mcp_resource("read"), ["mcp:read"])


@root_router.get("/.well-known/oauth-protected-resource/api/mcp/write")
async def protected_resource_write():
    # 쓰기 커넥터는 읽기 도구도 함께 사용한다 → 두 스코프를 모두 광고한다
    return _protected_resource_metadata(_mcp_resource("write"), ["mcp:read", "mcp:write"])


# ── Dynamic Client Registration (RFC 7591) ───────────────────


class ClientRegistrationRequest(BaseModel):
    """RFC 7591 §2 client metadata. Only the fields we honour are declared;
    unknown members are ignored (``extra`` not forbidden)."""

    redirect_uris: list[str]
    client_name: str | None = None
    grant_types: list[str] | None = None
    token_endpoint_auth_method: str | None = None
    scope: str | None = None
    # RFC 7591 §2 가 "동의 화면 표시용"으로 정의한 필드. 수신하지 않으면
    # 사용자는 client_id 문자열만으로 승인 여부를 판단해야 한다.
    logo_uri: str | None = None
    client_uri: str | None = None
    policy_uri: str | None = None
    tos_uri: str | None = None


def _safe_display_uri(uri: str | None) -> str | None:
    """동의 화면에 렌더링할 URI 는 https 만 허용한다.

    logo_uri 는 <img src> 로, 나머지는 <a href> 로 출력된다. javascript:/data: 를
    허용하면 동의 화면 자체가 공격면이 된다. 클라이언트가 등록 시 임의로
    지정하는 값이므로 여기서 차단해야 한다.
    """
    if not uri or not isinstance(uri, str) or len(uri) > 1024:
        return None
    try:
        parsed = urlparse(uri)
    except ValueError:
        return None
    return uri if parsed.scheme == "https" and parsed.netloc else None


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "[::1]"}


def _redirect_uri_allowed(uri: str, allowed: list[str]) -> bool:
    """등록된 redirect_uri 목록과 대조한다.

    기본은 완전 일치. 루프백만 포트를 무시한다(RFC 8252 §7.3) — 네이티브 앱은
    사용 가능한 임의 포트를 열어 콜백을 수신하기 때문이다. 스킴·호스트·경로는 그대로
    비교하므로 ``http://127.0.0.1:*/callback`` 이외의 주소로는 절대 전달되지 않는다.
    """
    if uri in allowed:
        return True
    try:
        u = urlparse(uri)
    except ValueError:
        return False
    if u.hostname not in _LOOPBACK_HOSTS:
        return False
    for a in allowed:
        try:
            b = urlparse(a)
        except ValueError:
            continue
        if (b.hostname in _LOOPBACK_HOSTS
                and u.scheme == b.scheme
                and (u.path or "/") == (b.path or "/")):
            return True
    return False


def _valid_redirect_uri(uri: str) -> bool:
    """https-only, no wildcards, must have a host (exact-match whitelist entry)."""
    if not isinstance(uri, str) or "*" in uri:
        return False
    try:
        parsed = urlparse(uri)
    except ValueError:
        return False
    return parsed.scheme == "https" and bool(parsed.netloc)


@router.post("/register", status_code=201)
@limiter.limit("10/minute")
async def register_client(
    request: Request,
    body: ClientRegistrationRequest,
    db: AsyncSession = Depends(get_db),
):
    """RFC 7591 Dynamic Client Registration — public, open registration.

    Safeguards: rate-limited (10/min per IP), global cap on dynamic clients,
    https-only exact-match redirect_uris, and scope clamped to ``mcp:read``
    (plus ``mcp:write`` only while the administrator allows connector writes). Secret is returned once, stored hashed.
    """
    # Global cap (abuse safeguard for open registration).
    count = (
        await db.execute(select(func.count()).select_from(OAuthDynamicClient))
    ).scalar_one()
    if count >= settings.oauth_dynamic_clients_max:
        # 상한 도달 시 먼저 정리한다 — ① 보관 기한이 지난 미사용분 전부, ② 그래도 초과이면 최소 유지 시간
        # (oauth_dcr_evict_min_age_minutes)이 지난 미사용분을 오래된 순으로 대체한다. 정상 클라이언트는 등록 직후
        # 인가·토큰 교환을 마치므로 그 시간 이내에 last_used_at 이 기록된다.
        purged = await purge_unused_dynamic_clients(
            db, timedelta(hours=max(1, settings.oauth_dcr_unused_ttl_hours)))
        over = count - purged - settings.oauth_dynamic_clients_max + 1
        if over > 0:
            purged += await purge_unused_dynamic_clients(
                db, timedelta(minutes=max(1, settings.oauth_dcr_evict_min_age_minutes)), limit=over)
        if purged:
            await db.commit()
            logger.info("DCR: 상한 도달 — 미사용 동적 클라이언트 %d개 정리", purged)
        count -= purged
    if count >= settings.oauth_dynamic_clients_max:
        return _oauth_error(
            "invalid_client_metadata",
            "Dynamic client registration limit reached",
            400,
        )

    # redirect_uris — REQUIRED, https-only, no wildcard (RFC 7591 §3.2.2).
    if not body.redirect_uris:
        return _oauth_error(
            "invalid_redirect_uri", "redirect_uris is required", 400
        )
    for uri in body.redirect_uris:
        if not _valid_redirect_uri(uri):
            return _oauth_error(
                "invalid_redirect_uri",
                f"redirect_uri must be https and non-wildcard: {uri}",
                400,
            )

    # Scope — clamp to the DCR allowlist (mcp:read only). Default mcp:read.
    from app.mcp.access import write_enabled

    allowed_scopes = DCR_WRITE_SCOPES if await write_enabled(db) else DCR_ALLOWED_SCOPES
    # scope 를 전송하지 않는 클라이언트(claude.ai 등)는 허용 범위 전부를 등록한다. 실제 토큰 스코프는
    # authorize 시 요청·리소스로 결정되며, 사용자 동의 화면에 쓰기 권한이 표시된다.
    requested = [s for s in (body.scope or " ".join(sorted(allowed_scopes))).split() if s]
    granted = [s for s in requested if s in allowed_scopes]
    if not granted:
        granted = ["mcp:read"]

    grant_types = body.grant_types or ["authorization_code", "refresh_token"]
    auth_method = body.token_endpoint_auth_method or "client_secret_post"

    client_id = "dcr_" + secrets.token_urlsafe(24)
    client_secret = secrets.token_urlsafe(32)
    issued_at = int(time.time())

    row = OAuthDynamicClient(
        client_id=client_id,
        client_secret_hash=hash_client_secret(client_secret),
        redirect_uris=json.dumps(body.redirect_uris),
        scopes=json.dumps(granted),
        client_name=body.client_name,
        grant_types=json.dumps(grant_types),
        token_endpoint_auth_method=auth_method,
        logo_uri=_safe_display_uri(body.logo_uri),
        client_uri=_safe_display_uri(body.client_uri),
        policy_uri=_safe_display_uri(body.policy_uri),
        tos_uri=_safe_display_uri(body.tos_uri),
        created_at=datetime.now(timezone.utc),
    )
    db.add(row)
    await db.commit()

    logger.info("DCR: registered dynamic client %s (%s)", client_id, body.client_name)

    resp_body = {
        "client_id": client_id,
        "client_secret": client_secret,
        "client_id_issued_at": issued_at,
        "client_secret_expires_at": 0,  # never expires
        "redirect_uris": body.redirect_uris,
        "grant_types": grant_types,
        "token_endpoint_auth_method": auth_method,
        "scope": " ".join(granted),
    }
    if body.client_name:
        resp_body["client_name"] = body.client_name
    return JSONResponse(status_code=201, content=resp_body)


# ── Authorization Endpoint ───────────────────────────────────


@router.get("/authorize")
async def authorize(
    request: Request,
    response_type: str,
    client_id: str,
    redirect_uri: str,
    state: str = "",
    scope: str = "openid",
    nonce: str | None = None,
    code_challenge: str | None = None,
    code_challenge_method: str | None = None,
    resource: str | None = None,
    prompt: str | None = None,
    max_age: str | None = None,
    acr_values: str | None = None,
    ws_session: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    # Validate client — static map first, then dynamic (DCR) table (§DCR).
    client_cfg = await _lookup_client(db, client_id)
    if not client_cfg:
        raise HTTPException(status_code=400, detail="Unknown client")

    # redirect_uri whitelist — exact match only (no wildcard/prefix, 금지사항 7)
    # 예외: 루프백(127.0.0.1 / [::1])은 **포트를 무시하고** 비교한다.
    # RFC 8252 §7.3 — 네이티브 앱은 임의 포트를 열어 콜백을 수신하므로 포트를 사전에
    # 등록할 수 없다. 포트를 고정하면 해당 포트가 이미 사용 중인 기기에서 로그인이 불가하다.
    # 호스트는 여전히 엄격히 검사하므로 외부로 유출되는 경로는 발생하지 않는다.
    if not _redirect_uri_allowed(redirect_uri, client_cfg.get("redirect_uris", [])):
        raise HTTPException(status_code=400, detail="Invalid redirect_uri")

    # ── 이 지점부터는 client_id 와 redirect_uri 가 검증된 상태이다 ──
    # RFC 6749 §4.1.2.1: 이 시점 이후의 오류는 **redirect_uri 로 error 를 반환해야**
    # 한다. 400 JSON 을 반환하면 사용자에게는 빈 화면이 표시되고 클라이언트는 어떤 통보도
    # 수신하지 못한다. (redirect_uri 자체가 잘못된 경우에만 위와 같이 400 으로 차단한다)
    def _redirect_error(err: str, desc: str = ""):
        params = {"error": err}
        if desc:
            params["error_description"] = desc
        if state:
            params["state"] = state
        # RFC 9207 — 응답을 발급한 AS 를 명시하여 믹스업 공격을 방지한다.
        params["iss"] = settings.app_url
        return RedirectResponse(
            url=f"{redirect_uri}?{urlencode(params)}", status_code=302
        )

    if response_type != "code":
        return _redirect_error(
            "unsupported_response_type", "only 'code' is supported"
        )

    # Per-client scope restriction — reject scopes exceeding the client's
    # allowlist. Absent/empty "scopes" means legacy client (OIDC only) → allow.
    requested_scopes = [s for s in scope.split() if s]
    allowed_scopes = client_cfg.get("scopes")
    if allowed_scopes is not None:
        requested_scopes = _narrow_mcp_scopes(requested_scopes, allowed_scopes, resource)
        scope = " ".join(requested_scopes)
        excess = [s for s in requested_scopes if s not in allowed_scopes]
        if excess:
            return _redirect_error(
                "invalid_scope", f"not allowed for client: {' '.join(excess)}"
            )

    # RFC 8707 — resource 는 알려진 대상만 허용한다(MCP 엔드포인트·워크스페이스 API·클라이언트별 추가 대상).
    if resource is not None and not _resource_allowed(resource, client_cfg):
        return _redirect_error("invalid_target", "unknown resource")

    # PKCE — OAuth 2.1 은 모든 클라이언트에 요구한다. S256 만 허용한다.
    # code_challenge_method 를 생략하면 RFC 7636 기본값이 plain 이므로 S256 을 명시해야 한다.
    # 예외는 PKCE 를 전송하지 못하는 기존 정적 클라이언트에 "pkce_optional": true 를 명시한 경우뿐이다
    # (공개 클라이언트·동적 등록 클라이언트·MCP 스코프는 예외 불가).
    if code_challenge:
        if code_challenge_method != "S256":
            return _redirect_error(
                "invalid_request", "code_challenge_method=S256 is required"
            )
    else:
        wants_mcp = any(s in MCP_SCOPES for s in requested_scopes)
        exempt = (bool(client_cfg.get("pkce_optional")) and not client_cfg.get("dynamic")
                  and not client_cfg.get("public") and not wants_mcp)
        if not exempt:
            return _redirect_error("invalid_request", "PKCE (S256) required")
        # 예외 적용 기록 — 이 로그가 더 이상 발생하지 않으면 pkce_optional 을 제거할 수 있다.
        logger.info("[oauth] PKCE 없이 인가(pkce_optional): client=%s", client_id)

    # OIDC Core §3.1.2.1 prompt 파라미터.
    #   none    → UI 를 일절 표시하지 않는다. 로그인/동의가 필요하면 오류를 반환한다.
    #   consent → 기존 동의가 있어도 재확인한다.
    prompts = {p for p in (prompt or "").split() if p}
    silent = "none" in prompts

    def _prompt_error(err: str):
        """prompt=none 인데 상호작용이 필요한 경우 — redirect_uri 로 오류를 반환한다."""
        return _redirect_error(err)

    # Check session
    current_url = f"/oauth/authorize?{request.url.query}"

    if not ws_session:
        if silent:
            return _prompt_error("login_required")
        return RedirectResponse(
            url=f"/login?redirect={quote(current_url)}", status_code=302
        )

    data = unsign_value(ws_session)
    if not data or "user_id" not in data:
        if silent:
            return _prompt_error("login_required")
        return RedirectResponse(
            url=f"/login?redirect={quote(current_url)}", status_code=302
        )

    # 세션 판정은 일반 API 와 동일한 규칙(deps.verify_session_data)을 사용한다 — token_version·sid 레지스트리
    # (Redis 장애 시 fail-open)·유휴 로그아웃을 한 곳에서 판정한다. 별도로 tv·sid 만 검사하면 유휴 로그아웃으로
    # 종료되었어야 할 세션이 연동 앱의 인가 코드를 계속 받는다.
    from app.auth.deps import SessionInvalid, verify_session_data

    try:
        user, sid, _rec, _pol = await verify_session_data(db, data)
    except SessionInvalid:
        if silent:
            return _prompt_error("login_required")
        return RedirectResponse(
            url=f"/login?redirect={quote(current_url)}", status_code=302
        )

    # 2단계 인증 필수 정책 대상이면서 미등록 상태 — 일반 API 가 403 으로 차단하는 것과 같이 연동 앱에도 인가하지
    # 않는다. 화면 요청이면 등록 화면(설정 › 보안)으로 이동시키고, 등록 후 같은 인가 요청으로 복귀하도록 next 를 싣는다.
    from app.auth import security_policy
    from app.auth.deps import session_amr

    sess_amr = session_amr(_rec, data)
    if security_policy.mfa_setup_required(_pol, user, sess_amr):
        if silent:
            return _prompt_error("interaction_required")
        return RedirectResponse(url=f"/settings/security?enroll=1&next={quote(current_url, safe='')}", status_code=302)

    auth_time = int(_rec["created"]) if isinstance(_rec, dict) and _rec.get("created") else None

    # OIDC Core §3.1.2.1 — prompt=login·max_age: 현재 세션의 인증 시각이 기준보다 이전이면 재로그인을 요구한다.
    # 복귀 주소에서 prompt=login 을 제거하고 기준 시각(_la)을 추가한다 — 새로 로그인한 세션은 그 이후에 생성된다.
    reauth_after = None
    if "login" in prompts:
        reauth_after = int(time.time())
    if max_age is not None:
        try:
            reauth_after = max(reauth_after or 0, int(time.time()) - max(0, int(max_age)))
        except ValueError:
            return _redirect_error("invalid_request", "max_age must be an integer")
    try:
        la = int(request.query_params.get("_la") or 0)
    except ValueError:
        la = 0
    if la and "login" in prompts:
        reauth_after = None   # 이미 한 번 재로그인으로 보낸 요청 — 아래 _la 비교로 판정한다
    need = max(reauth_after or 0, la)
    # prompt=login 최초 요청은 인증 시각과 무관하게 재로그인을 요구한다(동일 초에 생성된 세션도 재사용하지 않는다)
    first_login_prompt = "login" in prompts and not la
    # _la 와 함께 복귀한 요청은 해당 시각 "이후"에 생성된 세션이어야 한다(재로그인 이전 세션의 재사용 방지)
    stale = auth_time is None or auth_time < need or (bool(la) and auth_time <= la)
    if need and (first_login_prompt or stale):
        if silent:
            return _prompt_error("login_required")
        qs = [(k, v) for k, v in request.query_params.multi_items() if k not in ("prompt", "_la")]
        rest = " ".join(p for p in prompts if p != "login")
        if rest:
            qs.append(("prompt", rest))
        qs.append(("_la", str(need)))
        back = f"/oauth/authorize?{urlencode(qs)}"
        return RedirectResponse(url=f"/login?force=1&redirect={quote(back)}", status_code=302)

    # 접근 허용 그룹(관리 › 로그인·보안 › SSO 앱) — 동의 화면을 표시하기 전에 거부한다
    if not await sso_apps.user_allowed(db, user, client_cfg.get("allowed_groups")):
        logger.info("[oauth] 접근 허용 그룹에 속하지 않아 거부: client=%s user=%s", client_id, user.username)
        return _redirect_error("access_denied", "user is not permitted to use this application")

    # ── acr_values(OIDC Core §3.1.2.1) — 연동 앱이 2단계 인증 세션을 요구하는 경우 ──
    acr_ok, sess_acr = mfa_mod.acr_satisfied((acr_values or "").split(), sess_amr)
    if not acr_ok:
        if silent:
            return _prompt_error("interaction_required")
        from app.auth import stepup

        if not set((await stepup.user_methods(db, user))["methods"]) - {"password"}:
            # 사용할 수 있는 2단계 수단이 없어 재인증으로 충족할 수 없다(OpenID Connect Core Error Code
            # unmet_authentication_requirements)
            return _redirect_error("unmet_authentication_requirements",
                                   "multi-factor authentication is not available for this account")
        return RedirectResponse(url=f"/login?stepup=1&redirect={quote(current_url)}", status_code=302)

    # ── 동의 게이트 ──
    # 이 지점 도달은 "로그인된 사용자" 임을 의미할 뿐, "이 클라이언트에게 권한을
    # 주겠다" 는 의사 표시는 아니다. 둘을 구분하지 않으면 로그인 상태에서 링크를
    # 클릭하게 하는 것만으로 인가가 완료된다(공개 DCR 과 결합 시 계정 데이터 유출).
    force_consent = "consent" in prompts
    if not (_client_is_trusted(client_cfg) or client_cfg.get("skip_consent")) and (
        force_consent
        or not await _has_consent(db, user.id, client_id, requested_scopes)
    ):
        if silent:
            return _prompt_error("consent_required")
        rq = signer.dumps(
            {
                "user_id": user.id,
                "client_id": client_id,
                "redirect_uri": redirect_uri,
                "scope": scope,
                # 원본 authorize 쿼리를 그대로 보관하고 승인 후 해당 요청으로 복귀한다.
                "q": request.url.query,
            },
            salt=CONSENT_SALT,
        )
        return RedirectResponse(
            # 프런트엔드 라우트는 /consent 이다 — nginx 가 /oauth/ 를 백엔드로 전달하므로
            # 그 하위에는 프런트엔드 페이지를 둘 수 없다.
            url=f"/consent?rq={quote(rq)}", status_code=302
        )

    # Generate authorization code
    code = secrets.token_urlsafe(32)
    await store_code_async(
        code,
        AuthorizationCode(
            user_id=user.id,
            client_id=client_id,
            redirect_uri=redirect_uri,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
            nonce=nonce,
            resource=resource,
            expires_at=time.time() + CODE_TTL,
            # 백채널 로그아웃: 이 코드를 발급한 워크스페이스 세션 식별용.
            session_id=sid,
            auth_time=auth_time,
            amr=sess_amr,
            acr=sess_acr,
        ),
    )

    # RFC 9207 — authorization response 에 iss 를 포함하여 믹스업 공격을 방지한다.
    # 복수의 AS 를 사용하는 클라이언트가 응답의 발급처를 확인할 수 있어야 한다.
    params = {"code": code, "iss": settings.app_url}
    if state:
        params["state"] = state
    return RedirectResponse(
        url=f"{redirect_uri}?{urlencode(params)}", status_code=302
    )


# ── Consent Endpoints ────────────────────────────────────────


def _load_consent_request(rq: str) -> dict | None:
    try:
        return signer.loads(rq, salt=CONSENT_SALT, max_age=CONSENT_REQUEST_TTL)
    except BadSignature:
        return None


async def _consent_user(rq_data: dict, ws_session: str | None,
                        db: AsyncSession) -> User | None:
    """동의 요청 토큰의 주체와 현재 세션이 동일 사용자인지 확인.

    토큰만 신뢰하면 타인의 동의 요청을 대신 승인하게 할 수 있으므로 세션과 대조한다.
    """
    if not ws_session:
        return None
    data = unsign_value(ws_session)
    if not data or data.get("user_id") != rq_data.get("user_id"):
        return None
    user = await db.get(User, rq_data["user_id"])
    if not user or not user.is_active:
        return None
    # authorize 와 동일한 세션 무효화 검사.
    if data.get("tv") != user.token_version:
        return None
    return user


@router.get("/consent/info")
async def consent_info(
    rq: str,
    ws_session: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """동의 화면에 표시할 내용 — 요청 앱과 해당 앱이 요구하는 권한."""
    data = _load_consent_request(rq)
    if not data:
        raise HTTPException(status_code=400, detail="만료되었거나 유효하지 않은 요청입니다")
    user = await _consent_user(data, ws_session, db)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")

    client_cfg = await _lookup_client(db, data["client_id"])
    if not client_cfg:
        raise HTTPException(status_code=400, detail="알 수 없는 클라이언트입니다")

    scopes = [x for x in (data.get("scope") or "").split() if x]
    return {
        "client_id": data["client_id"],
        "client_name": _client_display_name(data["client_id"], client_cfg),
        # 동적 등록 클라이언트는 화면에서 명확히 경고한다.
        "dynamic": bool(client_cfg.get("dynamic")),
        "redirect_uri": data["redirect_uri"],
        "scopes": [
            {"name": s, "description": SCOPE_DESCRIPTIONS.get(s, s)} for s in scopes
        ],
        "username": user.username,
        # RFC 7591 표시용 메타데이터 — 저장 시 https 로 검증된 값만 포함된다.
        "logo_uri": client_cfg.get("logo_uri"),
        "client_uri": client_cfg.get("client_uri"),
        "policy_uri": client_cfg.get("policy_uri"),
        "tos_uri": client_cfg.get("tos_uri"),
    }


class ConsentDecision(BaseModel):
    rq: str
    approve: bool


@router.post("/consent/decide")
@limiter.limit("30/minute")
async def consent_decide(
    request: Request,
    body: ConsentDecision,
    ws_session: str | None = Cookie(None),
    db: AsyncSession = Depends(get_db),
):
    """동의/거부 처리. 승인 시 원래 authorize URL 을 반환하며 프런트엔드가 이동한다."""
    data = _load_consent_request(body.rq)
    if not data:
        raise HTTPException(status_code=400, detail="만료되었거나 유효하지 않은 요청입니다")
    user = await _consent_user(data, ws_session, db)
    if not user:
        raise HTTPException(status_code=401, detail="로그인이 필요합니다")

    if not body.approve:
        # RFC 6749 §4.1.2.1 — 거부 시 redirect_uri 로 access_denied 를 반환한다.
        params = {"error": "access_denied",
                  "error_description": "User denied the request"}
        # RFC 6749 §4.1.2.1 — 요청에 state 가 있었으면 그대로 반환한다. RFC 9207 의 iss 도 함께 반환한다.
        st = (parse_qs(data.get("q") or "").get("state") or [""])[0]
        if st:
            params["state"] = st
        params["iss"] = settings.app_url
        return {"redirect": f"{data['redirect_uri']}?{urlencode(params)}"}

    scopes = [x for x in (data.get("scope") or "").split() if x]
    await _record_consent(db, user.id, data["client_id"], scopes)
    logger.info(
        "OAuth consent granted: user=%s client=%s scopes=%s",
        user.username, data["client_id"], " ".join(scopes),
    )
    # 방금 처리한 강제 동의(prompt=consent)만 제거한다 — 그대로 되돌리면 같은 동의 화면이 무한 반복된다.
    # 재진입 시에도 authorize 가 현재 사용자의 클라이언트별 동의와 요청 스코프를 다시 확인하므로
    # 별도 우회 표식은 필요 없다.
    query = []
    for key, value in parse_qsl(data["q"], keep_blank_values=True):
        if key == "prompt":
            value = " ".join(p for p in value.split() if p != "consent")
            if not value:
                continue
        query.append((key, value))
    return {"redirect": f"/oauth/authorize?{urlencode(query)}"}


# ── 표준 클레임 ──────────────────────────────────────────────


def _at_hash(access_token: str) -> str:
    """OIDC Core §3.1.3.6 — RS256 이므로 SHA-256 해시 왼쪽 절반의 base64url."""
    d = hashlib.sha256(access_token.encode("ascii")).digest()
    return base64.urlsafe_b64encode(d[: len(d) // 2]).rstrip(b"=").decode()


def _profile_claims(user: User | None, scopes: set[str]) -> dict:
    """OIDC Core §5.4 — profile·email 스코프가 부여된 경우에만, 값이 있는 클레임만 포함한다."""
    out: dict = {}
    if not user:
        return out
    if "profile" in scopes:
        out["preferred_username"] = user.username
        out["name"] = user.display_name or user.username
    if "email" in scopes and user.email:
        out["email"] = user.email
        out["email_verified"] = bool(getattr(user, "email_verified", False))
    return out


# ── groups 클레임 ────────────────────────────────────────────


async def _groups_claim(db: AsyncSession, user: User | None, scopes: set[str]) -> list[str]:
    """``groups`` 클레임 값.

    - 관리자이면 항상 "admin" 을 맨 앞에 둔다(기존 RP 호환 — 기존 값과 동일).
    - ``groups`` 스코프가 부여된 토큰에만 실제 워크스페이스 그룹 이름을 추가한다.
      해당 스코프를 요청하지 않은 기존 클라이언트(Gitea·MCP·데스크톱)는 기존과 동일한 값을 수신한다.
    - 그룹 이름이 "admin"(대소문자 무시)인 것은 제외하여 관리자 표식과 혼동되지 않게 한다.
    """
    if not user:
        return []
    out = [ADMIN_GROUP_MARKER] if user.is_admin else []
    if "groups" not in scopes:
        return out
    from app.groups.models import Group, GroupMember

    names = (
        await db.execute(
            select(Group.name)
            .join(GroupMember, GroupMember.group_id == Group.id)
            .where(GroupMember.user_id == user.id)
        )
    ).scalars().all()
    for n in sorted(set(names)):
        if n and n.strip().lower() != ADMIN_GROUP_MARKER:
            out.append(n)
    return out


# ── Token Endpoint ───────────────────────────────────────────


async def _authenticate_client(
    request: Request, data: dict, db: AsyncSession
) -> tuple[str, dict] | None:
    """Validate client credentials from form body or Basic auth.

    Resolves static clients first, then dynamic (RFC 7591 DCR) clients. Secret
    verification is constant-time: static clients compare plaintext, dynamic
    clients compare the SHA-256 hash of the presented secret against the stored
    hash. Returns (client_id, client_cfg) on success, or None on auth failure
    (caller responds with invalid_client / 401).
    """
    if data.get("client_assertion") or data.get("client_assertion_type"):
        return await _authenticate_private_key_jwt(request, data, db)
    client_id = data.get("client_id", "")
    client_secret = data.get("client_secret", "")
    parsed = _parse_basic_auth(request.headers.get("authorization", ""))
    if parsed and client_secret:
        # RFC 6749 §2.3 — 한 요청에 두 가지 인증 방식을 동시에 사용할 수 없다.
        return None
    if parsed:
        if client_id and client_id != parsed[0]:
            return None
        client_id, client_secret = parsed

    client_cfg = await _lookup_client(db, client_id)
    if not client_cfg:
        return None

    # ── 공개 클라이언트 (RFC 8252 · OAuth 2.1) ──
    # 데스크톱/모바일 앱은 비밀키를 안전하게 보관할 수 없다. 배포본을 분해하면
    # 누구나 추출할 수 있으므로 비밀키의 기밀성이 성립하지 않는다. 따라서 secret 을 요구하지
    # 않고 **PKCE 로 대신 증명**한다(코드 교환 시 code_verifier 검증).
    # 해당 클라이언트는 정적 설정에 "public": true 로 표시한다.
    if client_cfg.get("public"):
        if client_secret:
            # 공개 클라이언트가 secret 을 전송하면 설정 오류이다. 로그 없이 통과시키면
            # 이후 secret 이 무시되는 원인을 파악하기 어렵다.
            logger.info("공개 클라이언트가 client_secret 을 보냈다 — 무시: %s", client_id)
        return client_id, client_cfg

    # Client Secret 이 등록되지 않은 비공개 클라이언트(private_key_jwt 전용 등)는 이 방식으로 인증할 수 없다. 확인하지 않으면
    # 빈 값끼리 일치하여 client_id 만으로 통과한다
    if not client_secret or not (client_cfg.get("secret_hash") or client_cfg.get("secret")):
        return None
    if client_cfg.get("secret_hash"):
        ok = hmac.compare_digest(
            str(client_cfg["secret_hash"]),
            hash_client_secret(str(client_secret)),
        )
    else:
        ok = hmac.compare_digest(
            str(client_cfg.get("secret") or ""), str(client_secret or "")
        )
    if not ok:
        return None
    return client_id, client_cfg


def _issues_refresh(scope: str, client_cfg: dict | None = None) -> bool:
    """리프레시 토큰 발급 여부를 판정한다.

    다음 두 경우에만 발급한다.

    1. MCP 스코프 — 장기 유지되는 커넥터이므로 갱신이 필요하다.
    2. **1st-party 네이티브 앱** — 데스크톱 클라이언트가 해당한다. 액세스 토큰의
       수명이 1시간이므로, 리프레시가 없으면 사용자가 1시간마다 브라우저로 이동하여
       재로그인해야 한다. RFC 8252 가 네이티브 앱에 리프레시 토큰을
       권장하는 이유이며(§6), 공개 클라이언트라도 **강제 회전 + 재사용 탐지**
       가 적용되어 있으면 된다는 것이 RFC 9700 의 요구이다 — 본 프로젝트는 둘 다 적용한다.

    Gitea SSO(portal-gitea) 같은 비-trusted 정적 클라이언트와 DCR 클라이언트는
    그대로 제외한다. 응답 형태를 변경하면 기존 연동이 동작하지 않는다.
    """
    if any(s in MCP_SCOPES for s in (scope or "").split()):
        return True
    return bool(client_cfg) and _client_is_trusted(client_cfg)


@router.post("/token")
async def token(request: Request, db: AsyncSession = Depends(get_db)):
    # Parse body (form-encoded per OAuth spec — keep request.form())
    form = await request.form()
    data = dict(form)

    grant_type = data.get("grant_type")

    # Client authentication (shared by both grants). Failure → invalid_client/401.
    authed = await _authenticate_client(request, data, db)
    if authed is None:
        return _oauth_error("invalid_client", "Invalid client credentials", 401)
    client_id, client_cfg = authed

    if grant_type == "authorization_code":
        resp = await _grant_authorization_code(db, data, client_id, client_cfg)
    elif grant_type == "refresh_token":
        resp = await _grant_refresh_token(db, data, client_id, client_cfg)
    elif grant_type == "client_credentials":
        resp = await _grant_client_credentials(db, data, client_id, client_cfg)
    else:
        return _oauth_error(
            "unsupported_grant_type", f"Unsupported grant_type: {grant_type}"
        )

    # Track usage of dynamic (DCR) clients on successful token issuance.
    if client_cfg.get("dynamic") and resp.status_code == 200:
        await _touch_dynamic_client(db, client_id)
    if client_cfg.get("app_id") and grant_type == "authorization_code" and resp.status_code == 200:
        await sso_apps.touch_login(db, client_cfg["app_id"])
    return resp


async def _grant_authorization_code(
    db: AsyncSession, data: dict, client_id: str, client_cfg: dict
) -> JSONResponse:
    code = data.get("code", "")
    redirect_uri = data.get("redirect_uri", "")
    code_verifier = data.get("code_verifier")

    # Consume authorization code (one-time)
    auth_code = await consume_code_async(code)
    if not auth_code:
        used = await pop_used_code(code) if code else None
        if used:
            # RFC 6749 §4.1.2 — 사용된 코드가 재제시되면 해당 코드로 발급한 토큰을 폐기한다(코드 탈취 대응).
            if used.get("refresh_hash"):
                await revoke_refresh_by_hash(db, used["refresh_hash"])
                await db.commit()
            if used.get("jti"):
                await deny_access_token({"jti": used["jti"], "exp": used.get("exp")})
            logger.warning("[oauth] 인가 코드 재사용 — 발급 토큰 폐기: client=%s", client_id)
        return _oauth_error("invalid_grant", "Code expired or invalid")

    if auth_code.client_id != client_id:
        return _oauth_error("invalid_grant", "Client mismatch")

    # 인가 시 저장한 값과 **정확히** 일치해야 한다. 루프백 포트 완화는 화이트리스트
    # 대조에만 적용되며, 여기서는 동일 요청 여부를 확인하므로 완전 일치를 요구한다.
    if auth_code.redirect_uri != redirect_uri:
        return _oauth_error("invalid_grant", "redirect_uri mismatch")

    # PKCE verification (only S256 accepted — enforced at /authorize)
    if auth_code.code_challenge:
        if not code_verifier:
            return _oauth_error("invalid_grant", "code_verifier required for PKCE")
        digest = hashlib.sha256(code_verifier.encode()).digest()
        computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        if not hmac.compare_digest(computed, auth_code.code_challenge or ""):
            return _oauth_error("invalid_grant", "Invalid code_verifier")

    # aud/scope bound to the code. aud is None for legacy Gitea flow.
    aud = auth_code.resource
    scope = auth_code.scope
    user = await db.get(User, auth_code.user_id)
    access_token = await _create_access_token(
        db, auth_code.user_id, scope=scope, aud=aud, client_id=client_id,
        tv=(user.token_version or 0) if user else None,
        auth_info={"auth_time": auth_code.auth_time, "amr": auth_code.amr, "acr": auth_code.acr},
    )

    # Build id_token (OpenID Connect)
    now = int(time.time())
    granted_scopes = set((scope or "").split())
    id_claims = {
        "iss": settings.app_url,
        "sub": auth_code.user_id,
        "aud": client_id,
        "iat": now,
        "exp": now + ACCESS_TOKEN_TTL,
        # OIDC Core §3.1.3.6 — 액세스 토큰과 동일한 응답에서 발급된 ID 토큰임을 결속한다
        "at_hash": _at_hash(access_token),
        **_profile_claims(user, granted_scopes),
        "groups": await _groups_claim(db, user, granted_scopes),
    }
    if auth_code.auth_time:
        id_claims["auth_time"] = auth_code.auth_time
    if auth_code.nonce:
        id_claims["nonce"] = auth_code.nonce
    # Back-Channel Logout §2.1 — 세션 식별자. logout_token 의 sid 와 동일한 값이다.
    if auth_code.session_id:
        id_claims["sid"] = backchannel.oidc_sid(auth_code.session_id)
    # OIDC Core §2 — amr(RFC 8176)·acr. 업데이트 직전에 저장된 코드에는 값이 없으므로 생략한다
    if auth_code.amr:
        id_claims.update(amr=auth_code.amr, acr=auth_code.acr)
    id_token = await _sign(db, id_claims)
    await backchannel.track(auth_code.user_id, client_id, auth_code.session_id)
    _used = {"jti": jwt.decode(access_token, options={"verify_signature": False}).get("jti"),
             "exp": now + ACCESS_TOKEN_TTL}

    body = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL,
        "scope": scope,
        "id_token": id_token,
    }
    if _issues_refresh(scope, client_cfg):
        refresh = await issue_refresh_token(
            db,
            user_id=auth_code.user_id,
            client_id=client_id,
            scope=scope,
            resource=aud,
        )
        await db.commit()
        body["refresh_token"] = refresh
        _used["refresh_hash"] = hash_refresh_token(refresh)
    await mark_code_used(code, _used)
    return _token_response(body)


async def _grant_refresh_token(
    db: AsyncSession, data: dict, client_id: str, client_cfg: dict
) -> JSONResponse:
    presented = data.get("refresh_token", "")
    if not presented:
        return _oauth_error("invalid_grant", "Missing refresh_token")

    try:
        old = await rotate_refresh_token(db, presented, client_id=client_id)
    except RefreshReuseError:
        await db.commit()  # chain revocation must persist
        return _oauth_error("invalid_grant", "Refresh token reuse detected")

    if old is None:
        await db.commit()
        return _oauth_error("invalid_grant", "Refresh token expired or invalid")

    if old.client_id != client_id:
        await db.commit()
        return _oauth_error("invalid_grant", "Client mismatch")

    # Verify the user is still active (deactivated/deleted → invalid_grant).
    user = await db.get(User, old.user_id)
    if not user or not user.is_active:
        await db.commit()
        return _oauth_error("invalid_grant", "User inactive")
    if not await sso_apps.user_allowed(db, user, client_cfg.get("allowed_groups")):
        await db.commit()
        return _oauth_error("invalid_grant", "User is not permitted to use this application")

    # Optionally allow narrowing scope on refresh (RFC 6749 §6); default = same.
    requested = data.get("scope")
    scope = old.scope
    if requested:
        req_set = [s for s in requested.split() if s]
        granted = set(old.scope.split())
        if any(s not in granted for s in req_set):
            # RFC 6749 §5.2 — invalid_scope 는 리프레시 토큰을 무효화할 사유가 아니다. 위의 소비 표시를 취소하여
            # 클라이언트가 같은 토큰으로 재시도할 수 있게 한다(커밋하면 재시도가 재사용으로 판정되어 체인 전체가 폐기된다)
            await db.rollback()
            return _oauth_error("invalid_scope", "Requested scope exceeds grant")
        scope = " ".join(req_set)

    # Mandatory rotation — mint successor linked to the consumed token.
    new_refresh = await issue_refresh_token(
        db,
        user_id=old.user_id,
        client_id=client_id,
        scope=scope,
        resource=old.resource,
        rotated_from=old.token_hash,
    )
    await db.commit()

    access_token = await _create_access_token(
        db, old.user_id, scope=scope, aud=old.resource, client_id=client_id,
        tv=user.token_version or 0,
    )
    return _token_response({
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL,
        "scope": scope,
        "refresh_token": new_refresh,
    })


# ── Revocation Endpoint (RFC 7009) ───────────────────────────


@router.post("/revoke")
async def revoke(request: Request, db: AsyncSession = Depends(get_db)):
    """Revoke a refresh token (RFC 7009). Always returns 200 per spec, even for
    unknown tokens, to avoid leaking token validity."""
    form = await request.form()
    data = dict(form)

    authed = await _authenticate_client(request, data, db)
    if authed is None:
        return _oauth_error("invalid_client", "Invalid client credentials", 401)
    client_id, _ = authed

    presented = data.get("token", "")
    # 액세스 토큰(JWT)이면 jti 를 폐기 목록에 등록한다 — 발급 대상 클라이언트의 요청인 경우만.
    if presented.count(".") == 2:
        try:
            at = await verify_access_token(db, presented, options={"verify_aud": False})
        except JWTError:
            at = None
        if at and is_access_token(presented, at) and at.get("client_id") == client_id:
            await deny_access_token(at)
        return _token_response({})
    if presented:
        from datetime import datetime, timezone

        from sqlalchemy import select as _select

        from app.db.models import OAuthRefreshToken
        from app.auth.oauth_store import hash_refresh_token

        row = (
            await db.execute(
                _select(OAuthRefreshToken).where(
                    OAuthRefreshToken.token_hash == hash_refresh_token(presented)
                )
            )
        ).scalar_one_or_none()
        # Only the owning client may revoke; silently ignore mismatches.
        if row is not None and row.client_id == client_id and row.revoked_at is None:
            row.revoked_at = datetime.now(timezone.utc)
            await db.commit()
            # MCP 는 해제 시각 이전에 발급된 액세스 토큰도 거부한다(app.mcp.revocation — Redis 부재 시 생략)
            from app.mcp import revocation

            await revocation.mark(row.user_id, client_id)

    return _token_response({})


# ── UserInfo Endpoint ────────────────────────────────────────


def _bearer_error(status: int, error: str | None, desc: str) -> HTTPException:
    """RFC 6750 §3 — 401/403 응답에 WWW-Authenticate 를 포함한다."""
    v = 'Bearer realm="workspace"'
    if error:
        v += f', error="{error}", error_description="{desc}"'
    return HTTPException(status_code=status, detail=desc, headers={"WWW-Authenticate": v})


@router.api_route("/userinfo", methods=["GET", "POST"])   # OIDC Core §5.3.1 — GET·POST 모두 허용
async def userinfo(request: Request, db: AsyncSession = Depends(get_db)):
    auth_header = request.headers.get("authorization", "")
    if not auth_header.startswith("Bearer "):
        raise _bearer_error(401, None, "Missing token")

    # aud 검증을 비활성화하여 수신한다. 기존에는 audience 를 전달하지 않아 JWT 라이브러리가
    # "aud 클레임은 있는데 기대값이 없다" 는 JWTClaimsError 를 발생시켰고, 그 결과
    # **aud 를 가진 MCP 토큰이 전부 401** 이었다(Gitea SSO 토큰만 통과).
    try:
        payload = await verify_access_token(
            db, auth_header[7:], options={"verify_aud": False}
        )
    except (JWTError, KeyError, ValueError):
        raise _bearer_error(401, "invalid_token", "Invalid token")
    # ID 토큰 등 액세스 토큰이 아닌 토큰은 거부한다(RFC 9068 typ).
    if not is_access_token(auth_header[7:], payload):
        raise _bearer_error(401, "invalid_token", "Not an access token")
    if await access_token_denied(payload):
        raise _bearer_error(401, "invalid_token", "Token revoked")

    # OIDC Core §5.3.1 — UserInfo 는 openid 스코프를 가진 토큰에만 응답한다.
    scopes = set((payload.get("scope") or "").split())
    if scopes and "openid" not in scopes:
        raise _bearer_error(403, "insufficient_scope", "openid scope required")

    user = await db.get(User, payload["sub"])
    if not user or not user.is_active:
        raise _bearer_error(401, "invalid_token", "User inactive")
    # 비밀번호 변경·강제 로그아웃 이전에 발급된 토큰을 거부한다 — 일반 API 와 동일한 규칙
    if "tv" in payload and payload.get("tv") != (user.token_version or 0):
        raise _bearer_error(401, "invalid_token", "Token revoked")

    # 스코프 클레임이 없는 기존 토큰에는 종전과 같이 모든 클레임을 반환한다
    granted = scopes or {"openid", "profile", "email"}
    return {
        "sub": user.id,
        **_profile_claims(user, granted),
        "groups": await _groups_claim(db, user, scopes),
    }


# ── Introspection (RFC 7662) ─────────────────────────────────


@router.post("/introspect")
async def introspect(request: Request, db: AsyncSession = Depends(get_db)):
    """토큰 상태 조회. 클라이언트 인증 필수이며, 요청 클라이언트에게 발급된 토큰만 active 로 응답한다
    (비밀값·서명으로 인증한 1st-party trusted 정적 클라이언트만 리소스 서버 역할로 모든 토큰을 조회할 수 있다)."""
    data = dict(await request.form())
    authed = await _authenticate_client(request, data, db)
    if authed is None:
        return _oauth_error("invalid_client", "Invalid client credentials", 401)
    caller, caller_cfg = authed
    inactive = _token_response({"active": False})
    token = data.get("token", "")
    if not token:
        return inactive

    def _visible(owner: str | None) -> bool:
        # 공개 클라이언트(desktop-app 등)는 client_id 만으로 통과하므로 자신에게 발급된 토큰만 조회한다
        return owner == caller or (not caller_cfg.get("dynamic") and not caller_cfg.get("public")
                                   and _client_is_trusted(caller_cfg))

    if token.count(".") == 2:
        try:
            p = await verify_access_token(db, token, options={"verify_aud": False}, issuer=settings.app_url)
        except JWTError:
            return inactive
        if not is_access_token(token, p) or await access_token_denied(p) or not _visible(p.get("client_id")):
            return inactive
        user = await db.get(User, p.get("sub"))
        if not user or not user.is_active or ("tv" in p and p.get("tv") != (user.token_version or 0)):
            return inactive
        out = {"active": True, "token_type": "Bearer", "username": user.username}
        for k in ("scope", "client_id", "sub", "aud", "iss", "exp", "iat", "jti"):
            if p.get(k) is not None:
                out[k] = p[k]
        return _token_response(out)

    from app.db.models import OAuthRefreshToken
    row = (await db.execute(select(OAuthRefreshToken).where(
        OAuthRefreshToken.token_hash == hash_refresh_token(token)))).scalar_one_or_none()
    if row is None or row.revoked_at is not None or not _visible(row.client_id):
        return inactive
    exp = row.expires_at if row.expires_at.tzinfo else row.expires_at.replace(tzinfo=timezone.utc)
    if exp < datetime.now(timezone.utc):
        return inactive
    user = await db.get(User, row.user_id)
    if not user or not user.is_active:
        return inactive
    return _token_response({"active": True, "token_type": "refresh_token", "client_id": row.client_id,
                            "sub": row.user_id, "username": user.username, "scope": row.scope,
                            "exp": int(exp.timestamp()), "iss": settings.app_url})


# ── RP-Initiated Logout 1.0 ──────────────────────────────────

_LOGOUT_PAGE = """<!doctype html><html lang="ko"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>로그아웃</title>
<style>:root{color-scheme:light dark}body{font-family:system-ui,sans-serif;display:grid;place-items:center;
min-height:100dvh;margin:0;background:Canvas;color:CanvasText}main{max-width:360px;padding:24px;text-align:center}
button{font:inherit;padding:8px 18px;margin:4px;border-radius:8px;border:1px solid GrayText;background:transparent;color:inherit;cursor:pointer}
button.p{background:#2563eb;border-color:#2563eb;color:#fff}</style></head><body><main>
<h1 style="font-size:18px">워크스페이스에서 로그아웃하시겠습니까?</h1>
<p style="color:GrayText;font-size:14px">{client} 에서 로그아웃을 요청했습니다.</p>
<form method="post" action="/oauth/logout">{fields}<input type="hidden" name="confirm" value="1">
<button class="p" type="submit">로그아웃</button></form>
<form method="get" action="/"><button type="submit">취소</button></form></main></body></html>"""


async def _logout_client(db: AsyncSession, params: dict) -> tuple[dict | None, str | None, dict | None]:
    """(id_token_hint 클레임, 클라이언트 ID, 클라이언트 설정)을 반환한다. hint 는 서명·iss 만 검증한다(만료되어도 유효 — 규격)."""
    hint = params.get("id_token_hint") or ""
    claims = None
    if hint:
        try:
            claims = await verify_access_token(db, hint, allow_retired=True,
                                               options={"verify_aud": False, "verify_exp": False},
                                               issuer=settings.app_url)
        except JWTError:
            claims = None
        if claims is not None and is_access_token(hint, claims):
            claims = None   # ID 토큰만 허용한다
    cid = params.get("client_id") or ""
    if claims is not None:
        aud = claims.get("aud")
        aud_id = aud[0] if isinstance(aud, list) and aud else aud
        if cid and cid != aud_id:
            return None, None, None
        cid = aud_id or cid
    cfg = await _lookup_client(db, cid) if cid else None
    return claims, (cid if cfg else None), cfg


@router.api_route("/logout", methods=["GET", "POST"])
async def end_session(request: Request, ws_session: str | None = Cookie(None), db: AsyncSession = Depends(get_db)):
    """OpenID Connect RP-Initiated Logout 1.0.

    - post_logout_redirect_uri 는 클라이언트 설정 post_logout_redirect_uris 와 정확히 일치해야 한다(불일치 시 400).
    - 유효한 id_token_hint 의 사용자가 현재 세션의 사용자와 같으면 즉시 로그아웃하고, 그 외에는 확인 화면을 거친다
      (GET 요청 하나로 타인의 세션을 종료시키는 강제 로그아웃 방지).
    - 세션 폐기는 revoke_session 을 경유하므로 다른 RP 로의 백채널 로그아웃도 함께 전송된다.
    """
    params = dict(request.query_params)
    if request.method == "POST":
        params.update({k: v for k, v in (await request.form()).items() if isinstance(v, str)})
    claims, cid, cfg = await _logout_client(db, params)
    if params.get("id_token_hint") and claims is None:
        raise HTTPException(status_code=400, detail="Invalid id_token_hint")
    plr = params.get("post_logout_redirect_uri") or ""
    if plr:
        if not cfg or plr not in (cfg.get("post_logout_redirect_uris") or []):
            raise HTTPException(status_code=400, detail="Invalid post_logout_redirect_uri")

    sess = unsign_value(ws_session) if ws_session else None
    sess_uid = (sess or {}).get("user_id")
    confirmed = request.method == "POST" and params.get("confirm") == "1"
    if sess_uid and not confirmed and not (claims and claims.get("sub") == sess_uid):
        import html as _html
        keep = {k: params[k] for k in ("id_token_hint", "client_id", "post_logout_redirect_uri", "state", "ui_locales") if params.get(k)}
        fields = "".join(f'<input type="hidden" name="{k}" value="{_html.escape(v, quote=True)}">' for k, v in keep.items())
        name = _html.escape((cfg or {}).get("client_name") or cid or "연결된 서비스")
        return HTMLResponse(_LOGOUT_PAGE.replace("{client}", name).replace("{fields}", fields),
                            headers={"Cache-Control": "no-store"})

    if sess and sess.get("sid"):
        await sess_mod.revoke_session(sess["sid"])
        logger.info("[oauth] RP 로그아웃: user=%s client=%s", sess_uid, cid)
    if plr:
        q = {"state": params["state"]} if params.get("state") else {}
        url = plr + (("&" if "?" in plr else "?") + urlencode(q) if q else "")
    else:
        url = "/login"
    resp = RedirectResponse(url=url, status_code=302)
    resp.delete_cookie(SESSION_COOKIE, path="/")
    return resp


def _narrow_mcp_scopes(requested: list[str], allowed: list[str], resource: str | None) -> list[str]:
    """허용되지 않은 MCP 스코프를 요청에서 제외한다(RFC 6749 §3.3 — 발급한 스코프는 토큰 응답에 표시된다).

    통합 주소는 읽기·쓰기 스코프를 함께 알리므로, 읽기만 허용된 클라이언트(관리자가 커넥터 쓰기를 껐거나 scopes 가
    mcp:read 인 정적 클라이언트)도 두 스코프를 모두 요청한다. 요청 전체를 거부하면 읽기 연결도 할 수 없다.
    제외한 후 그 주소를 사용할 수 없게 되는 경우(쓰기 전용 주소의 mcp:write 등)에는 제외하지 않고 호출부가 거부하게 한다.
    """
    kept = [s for s in requested if s in allowed or s not in MCP_SCOPES]
    needed = "mcp:write" if resource == _mcp_resource("write") else "mcp:read"
    return kept if needed in kept else requested


# ── RFC 8707 resource 허용 목록 ───────────────────────────────


def _resource_allowed(resource: str, client_cfg: dict) -> bool:
    known = {_mcp_resource(), _mcp_resource("read"), _mcp_resource("write"), api_audience()}
    return resource in known or resource in (client_cfg.get("resources") or [])


# ── private_key_jwt (RFC 7523 §2.2, OIDC Core §9) ────────────

_ASSERTION_TYPE = "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"


async def _authenticate_private_key_jwt(request: Request, data: dict, db: AsyncSession) -> tuple[str, dict] | None:
    """client_assertion 검증 — iss=sub=client_id, aud 에 토큰(또는 발급자·introspection·revoke) 주소, exp 필수,
    jti 1회용(Redis), 등록된 공개키(jwks, 인라인)로 서명을 확인한다. HMAC·none 은 거부한다."""
    if data.get("client_assertion_type") != _ASSERTION_TYPE or not data.get("client_assertion"):
        return None
    assertion = data["client_assertion"]
    try:
        hdr = jwt.get_unverified_header(assertion)
        unverified = jwt.decode(assertion, options={"verify_signature": False})
    except JWTError:
        return None
    cid = unverified.get("iss") or ""
    if not cid or unverified.get("sub") != cid or (data.get("client_id") and data["client_id"] != cid):
        return None
    cfg = await _lookup_client(db, cid)
    if not cfg or cfg.get("dynamic") or cfg.get("public") or not cfg.get("jwks"):
        return None
    alg = hdr.get("alg")
    if alg not in ("RS256", "ES256"):
        return None
    base = settings.app_url
    audiences = [base, f"{base}/oauth/token", f"{base}/oauth/introspect", f"{base}/oauth/revoke"]
    jwk_list = [k for k in cfg["jwks"] if not hdr.get("kid") or k.get("kid") == hdr.get("kid")]
    for jwk in jwk_list:
        try:
            key = jwt.PyJWK.from_dict(jwk).key
            claims = jwt.decode(assertion, key, algorithms=[alg], audience=audiences,
                                options={"require": ["exp", "iss", "sub", "aud", "jti"]})
        except (JWTError, ValueError, TypeError):
            continue
        if claims.get("exp", 0) - int(time.time()) > 600:   # 장기 assertion 거부(만료 10분 이내만 허용)
            return None
        try:
            from app.chat.redis_client import get_redis
            if not await (await get_redis()).set(f"oauth:cajti:{cid}:{claims['jti']}", "1", nx=True,
                                                 ex=max(60, claims["exp"] - int(time.time()) + 60)):
                logger.warning("[oauth] client_assertion jti 재사용: client=%s", cid)
                return None
        except Exception:  # noqa: BLE001 — Redis 장애 시 재사용 검사만 생략한다(만료가 10분 이내이므로 위험이 제한된다)
            pass
        return cid, {**cfg, "auth_method": "private_key_jwt"}
    return None


# ── client_credentials (RFC 6749 §4.4) ───────────────────────


async def _grant_client_credentials(db: AsyncSession, data: dict, client_id: str, client_cfg: dict) -> JSONResponse:
    """서버 간 호출용 — 사용자 없이 클라이언트 자신(sub=client_id)의 액세스 토큰을 발급한다. 리프레시·ID 토큰은 없다.

    grant_types 에 client_credentials 를 명시한 비공개 정적 클라이언트만 허용한다. 스코프는 해당 클라이언트의
    scopes 범위 내로 한정한다(mcp:* 등 사용자 데이터를 전제한 스코프는 사용자 토큰 전용이므로 제외).
    """
    if client_cfg.get("public") or client_cfg.get("dynamic") or "client_credentials" not in (client_cfg.get("grant_types") or []):
        return _oauth_error("unauthorized_client", "client_credentials not allowed for this client")
    allowed = [s for s in (client_cfg.get("scopes") or []) if s not in MCP_SCOPES and s not in ("openid", "profile", "email", "groups")]
    req = [s for s in (data.get("scope") or "").split() if s] or allowed
    if any(s not in allowed for s in req):
        return _oauth_error("invalid_scope", "Requested scope not allowed")
    resource = data.get("resource")
    if resource is not None and not _resource_allowed(resource, client_cfg):
        return _oauth_error("invalid_target", "unknown resource")
    scope = " ".join(req)
    token = await _create_access_token(db, client_id, scope=scope or None, aud=resource, client_id=client_id)
    logger.info("[oauth] client_credentials 발급: client=%s scope=%s", client_id, scope)
    body = {"access_token": token, "token_type": "Bearer", "expires_in": ACCESS_TOKEN_TTL}
    if scope:
        body["scope"] = scope
    return _token_response(body)
