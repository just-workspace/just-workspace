"""
Shared test fixtures for backend tests.

- Overrides DATABASE_URL to use SQLite in-memory (via aiosqlite)
- Provides an async FastAPI TestClient via httpx.AsyncClient
- Sets safe environment variables for testing
"""

import os
import tempfile

# 앱 엔진(app.db.session)이 사용하는 DB. 메모리 SQLite 는 연결마다 새 DB 이므로 앱이 생성한 테이블이
# 다음 요청에서 소실된다 → 테스트 실행마다 임시 파일 하나를 사용한다.
_APP_DB = os.path.join(tempfile.mkdtemp(prefix="jw-test-"), "app.db")

# Set test environment BEFORE any app imports
os.environ.update({
    "DATABASE_URL": f"sqlite+aiosqlite:///{_APP_DB}",
    "SECRET_KEY": "test-secret-key-not-for-production",
    "DEBUG": "true",
    "APP_URL": "http://localhost:8000",
    "DOMAIN": "localhost",
    "REDIS_URL": "redis://localhost:6379/0",
    # 레이트리밋 카운터는 테스트에서 메모리에 저장(운영은 REDIS_URL — 워커 공유)
    "RATE_LIMIT_STORAGE_URI": "memory://",
    # 테스트는 짧은 고정 비밀값을 사용한다 — 기동 검사(app/security_defaults.py)가 거부 대신 경고만 수행하도록 설정.
    # 운영 기본값은 "거부"이다(이 변수가 없으면 취약한 값으로는 기동하지 않는다).
    "JW_ALLOW_INSECURE_DEFAULTS": "1",
})

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base


@pytest.fixture(scope="session")
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _reset_process_caches():
    """DB 에서 조회한 값을 보관하는 프로세스 전역 캐시를 테스트마다 초기화한다.

    테스트는 파일마다 다른 DB(메모리 SQLite·임시 파일)를 사용한다. 캐시가 남으면 다음 테스트가 이전 DB 의 값을
    사용한다 — 예: test_ai_wif 가 보관한 OIDC 서명 키로 서명하면 앱 DB 에는 그 키가 없어 검증이 401 로 실패한다.
    실행 순서에 따라 달라지므로 병렬 실행에서만 간헐적으로 나타났다(캐시 수명 60초).
    """
    import sys

    jwks = sys.modules.get("app.auth.jwks")
    if jwks is not None:
        jwks._cache.update(active=None, all=None, at=0.0, gen=None)
    artifacts = sys.modules.get("app.ai.artifacts")
    if artifacts is not None:
        artifacts._last_sweep = 0.0         # 정리는 프로세스마다 10분에 한 번 실행된다
    gate = sys.modules.get("app.modules.gate")
    if gate is not None:
        gate.invalidate()
        gate._last_recheck = 0.0
    for name, attrs in (("security_policy", ("_cache",)), ("stepup", ("_cache",)), ("duo", ("_health_cache", "_health_locks"))):
        mod = sys.modules.get(f"app.auth.{name}")
        for attr in attrs if mod is not None else ():
            getattr(mod, attr).clear()
    yield


@pytest.fixture()
async def db_engine():
    """Create a fresh in-memory SQLite engine per test."""
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield engine
    await engine.dispose()


@pytest.fixture()
async def db_session(db_engine):
    """Provide an async DB session bound to the test engine."""
    session_factory = async_sessionmaker(db_engine, class_=AsyncSession, expire_on_commit=False)
    async with session_factory() as session:
        yield session


@pytest.fixture()
async def client():
    """Async HTTP client that talks to the FastAPI app without lifespan.

    We skip lifespan to avoid PostgreSQL/Redis connections in tests.
    The /api/health endpoint does not require DB or Redis.
    """
    from app.main import app
    from app.db.session import engine as app_engine

    # 미들웨어는 첫 요청에서 한 번 생성되어 그 시점의 설정(APP_URL 등)을 보관한다. 첫 요청을 보낸 시험이 설정을 바꾼 상태이면 같은
    # 프로세스의 이후 시험이 그 값으로 판정되므로(Origin 검사의 403) 시험마다 다시 생성한다
    app.middleware_stack = None

    # lifespan(init_db)은 PostgreSQL 전용 마이그레이션을 실행하므로 생략하고, 테이블만 생성한다
    async with app_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac
