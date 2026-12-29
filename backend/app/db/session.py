import os

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import get_settings
from app.db.models import (  # noqa: F401 — ensure all models registered
    Base, AccessLog, AuditLog, Channel, ChannelMember, ChatMention, Message, Notification, NotificationPref, Reaction,
    ThreadFollow, UserStatus, ChatDraft,
    SystemSetting, MailAccount, MailDraft, CalendarDB, CalendarEventDB, CalendarShareDB,
    AddressBookDB, ContactDB, TaskDB,
    Board, Post, PostComment, PostReaction, PostBookmark, PostReadLog,
    PushSubscription, MailFilterRule, ShareLink, ShareLinkEmail, FileShare, FileComment,
    WikiSpace, WikiPage, WikiPageVersion, WikiSpaceMember,
    OAuthRefreshToken, OAuthDynamicClient, McpPersonalToken, McpWriteRequest,
)
# 채팅 권한 엔진이 group_members 를 조회한다(관리되는 역할) — app.main 을 거치지 않는 경로에서도 테이블이 생성되도록 import
import app.groups.models  # noqa: F401,E402
# 내장 AI 대화·메시지·피드백(ai_message_feedback)·프로젝트·메모리·첨부 — init_db 단독 실행에서도 테이블이 생성되도록 import
import app.ai.models  # noqa: F401,E402
import app.ai.artifact_models  # noqa: F401,E402  — 결과물(ai_artifacts·ai_artifact_jobs)
import app.files.bundle_models  # noqa: F401,E402  — 묶음 파일 작업(file_bundle_jobs)
import app.mail.directory_models  # noqa: F401,E402  — 메일 디렉터리(mail_routes)
import app.scim_push.models  # noqa: F401,E402  — SCIM 내보내기 대상·대응표(scim_targets·scim_user_maps·scim_group_maps)

settings = get_settings()

# backend 전체가 사용할 수 있는 연결 수. PostgreSQL 의 max_connections 기본값 100 에서 관리자 예약분(3), SSO 서비스(10),
# 백업·점검용 연결의 몫을 제외한 값이다.
CONNECTION_BUDGET = 80


def pool_limits(workers: int, size: int = 0, overflow: int = -1) -> tuple[int, int]:
    """워커 하나의 (상시 연결 수, 추가 연결 수). 모든 워커의 합이 CONNECTION_BUDGET 을 넘지 않게 한다.

    SQLAlchemy 기본값(5 + 10)은 워커 6개 이상에서 max_connections 를 초과할 수 있고, 초과하면 부하 시 'too many clients
    already' 로 요청이 실패한다. size·overflow 를 지정하면(DB_POOL_SIZE·DB_MAX_OVERFLOW) 그 값을 사용한다.
    """
    total = max(4, min(15, CONNECTION_BUDGET // max(1, workers)))
    size = size if size > 0 else min(5, max(2, total * 2 // 5))
    return size, overflow if overflow >= 0 else max(0, total - size)


def _workers() -> int:
    raw = os.environ.get("BACKEND_WORKERS", "").strip()      # entrypoint 가 결정한 값을 전달한다
    return int(raw) if raw.isdigit() and int(raw) > 0 else min(8, max(2, os.cpu_count() or 2))


def pool_kwargs(database_url: str) -> dict:
    """연결 풀 인자 — PostgreSQL 에만 적용한다(시험의 SQLite 풀은 이 인자를 받지 않는다)."""
    if not database_url.startswith("postgresql"):
        return {}
    size, overflow = pool_limits(_workers(), settings.db_pool_size, settings.db_max_overflow)
    return {"pool_size": size, "max_overflow": overflow}


engine = create_async_engine(
    settings.database_url,
    echo=settings.debug,
    pool_pre_ping=True,
    pool_recycle=300,
    **pool_kwargs(settings.database_url),
)
async_session = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)


# ── 스키마 ──
# 스키마 생성·변경은 app/db/migrate.py(버전 기록·잠금·변경 단계)가 수행한다.
# 기준선(버전 1) 보정은 app/db/baseline.py, 이후 변경은 app/db/migrations.py 가 담당한다.


async def init_db(*, verify: bool = False) -> int:
    """서버 기동 시 호출 — DB 스키마를 코드가 요구하는 버전에 맞춘다.

    맞출 수 없으면(적용 실패, DB 가 코드보다 신규 버전, 자동 적용이 비활성화된 상태에서 버전이 낮음) 예외를 발생시킨다.
    예외를 무시하지 않는다 — 부분 적용된 스키마로 서버가 기동해서는 안 된다.
    """
    from app.db.migrate import ensure_schema

    return await ensure_schema(engine, verify=verify)


async def get_db():
    async with async_session() as session:
        yield session
