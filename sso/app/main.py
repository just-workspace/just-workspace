"""ws-sso — SSO 프로토콜 계층 (SAML 2.0 IdP · SCIM 2.0).

경계: 이 서비스는 **인증을 수행하지 않는다.** 사용자 원장과 로그인 UI 는 backend 에
유지하고, 여기서는 backend 가 발급한 세션을 검증해 신원을 확인한 뒤 각 프로토콜
형식으로 재발행한다. 상세 사유는 app/identity.py 참고.

현재 단계: 신원 조회 경계 + SAML 2.0 IdP(app/saml_router.py). SCIM 은 이 위에 구현한다.
"""

import logging
from contextlib import asynccontextmanager

from fastapi import Cookie, Depends, FastAPI, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app import secret_guard
from app.config import settings

logging.basicConfig(level=settings.log_level)
logger = logging.getLogger(__name__)

# 약한 비밀값·기본 비밀값으로는 기동하지 않는다. SECRET_KEY 는 세션 쿠키 서명 검증에 사용되므로, 값이 노출되면 누구든 로그인한 사용자로 위장할 수 있다.
if not secret_guard.enforce([
    ("SECRET_KEY", settings.secret_key, secret_guard.KEY_MIN, True),
    ("DB_PASSWORD", secret_guard.db_password(settings.database_url) or "", secret_guard.PASSWORD_MIN,
     secret_guard.db_password(settings.database_url) is not None),
]):
    raise SystemExit(1)

from app.identity import SESSION_COOKIE, get_db, list_users, resolve_session  # noqa: E402
from app.saml_router import get_idp  # noqa: E402
from app.saml_router import router as saml_router  # noqa: E402


@asynccontextmanager
async def lifespan(_app: FastAPI):
    # 기동 시점에 SAML IdP 를 구성한다: 서명 키가 없으면 여기서 생성하고, SAML_SPS_JSON 형식
    # 오류는 예외로 기동을 실패시킨다. 최초 요청 시점까지 지연하면 설정 오류가 늦게, 사용자 화면에서 드러난다.
    idp = get_idp()
    logger.info("SAML IdP 준비 완료 entity_id=%s 등록 SP=%d", idp.entity_id, len(idp.sps))
    yield


app = FastAPI(
    title="just-workspace SSO", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan
)
app.include_router(saml_router)

# 응답이 자체 CSP 를 지정하지 않은 경우의 기본값. nginx 는 /sso/ 에 전역 CSP 를 추가하지 않으므로
# (form-action 'self' 가 SP 로의 POST 를 차단하기 때문 — nginx.conf 참고) 여기서 지정한다.
_DEFAULT_CSP = "default-src 'none'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'"


@app.middleware("http")
async def _security_headers(request: Request, call_next):
    response = await call_next(request)
    response.headers.setdefault("Content-Security-Policy", _DEFAULT_CSP)
    response.headers.setdefault("Cache-Control", "no-store")
    return response


@app.get("/sso/health")
async def health(db: AsyncSession = Depends(get_db)):
    """DB 연결과 users 가시성까지 확인한다 — 프로세스 생존 확인만으로는 불충분하다."""
    users = await list_users(db)
    return {
        "status": "ok",
        "entity_id": settings.entity_id,
        "users_visible": len(users),
    }


@app.get("/sso/whoami")
async def whoami(
    ws_session: str | None = Cookie(None, alias=SESSION_COOKIE),
    db: AsyncSession = Depends(get_db),
):
    """backend 세션 쿠키로 신원을 확인한다 — 서비스 경계의 실제 동작을 확인하는 엔드포인트."""
    identity = await resolve_session(db, ws_session)
    if identity is None:
        raise HTTPException(status_code=401, detail="유효한 세션이 없습니다")
    return {
        "id": identity.id,
        "username": identity.username,
        "display_name": identity.display_name,
        "email": identity.email,
        "is_admin": identity.is_admin,
    }
