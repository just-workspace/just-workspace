"""스키마 변경 단계 — 기준선(1) 이후의 변경은 여기에 번호 순서로만 추가한다.

작성 방법(상세 내용은 docs/data-safety.md):

1. 모델(app/**/models.py)을 수정한다.
2. 아래 `STEPS` 끝에 다음 번호의 단계를 추가한다. 번호는 1씩 증가하며, 한 번 릴리스된 단계는 수정하지 않는다.
3. `app/db/schema_version.py` 의 `SCHEMA_VERSION` 을 해당 번호로, `MODELS_FINGERPRINT` 를 새 값으로 변경한다.

단계는 **반복 실행해도 결과가 동일해야 한다.** 신규 설치는 현재 모델로 테이블을 생성한 뒤(기준선) 모든 단계를
순서대로 거치므로, 단계가 추가하려는 컬럼이 이미 존재할 수 있다. 아래 헬퍼는 전부 이 조건을 충족한다.

    async def _0011_user_title(conn):
        await add_column(conn, "users", "title")            # 모델에 선언된 컬럼을 그대로 더한다
        await run_sql(conn, "CREATE INDEX IF NOT EXISTS ix_users_title ON users(title)")

    STEPS = (
        ...,
        Step(11, "users.title 추가", _0011_user_title),
    )

- 단계 하나는 한 트랜잭션이다(PostgreSQL 은 DDL 도 롤백한다). 실패하면 해당 단계는 전부 롤백되고
  버전은 증가하지 않는다. `CREATE INDEX CONCURRENTLY` 처럼 트랜잭션 안에서 실행할 수 없는 것은
  `Step(..., transactional=False)` 로 분리하고, 반드시 멱등으로 작성한다.
- 롤백 단계(down)는 없다. 업데이트가 실패하면 직전 백업으로 복원한다.
- 삭제·이름 변경·타입 축소는 가급적 두 릴리스로 분리한다(먼저 사용을 중단하고, 다음 릴리스에서 삭제한다) —
  이전 이미지로 롤백했을 때 복원 없이 호환되는 범위가 넓어진다.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Awaitable, Callable

from sqlalchemy import inspect, text
from sqlalchemy.ext.asyncio import AsyncConnection

from app.db.models import Base


@dataclass(frozen=True)
class Step:
    version: int
    name: str
    apply: Callable[[AsyncConnection], Awaitable[None]]
    transactional: bool = True


# ─── 단계에서 사용하는 헬퍼(전부 멱등) ───


def is_postgres(conn: AsyncConnection) -> bool:
    return conn.dialect.name == "postgresql"


async def run_sql(conn: AsyncConnection, sql: str, params: dict | None = None, *, postgres_only: bool = True) -> None:
    """SQL 한 문장 실행. 기본값은 PostgreSQL 에서만 실행(SQLite 는 테스트용이므로 건너뜀)."""
    if postgres_only and not is_postgres(conn):
        return
    await conn.execute(text(sql), params or {})


async def create_tables(conn: AsyncConnection, *table_names: str) -> None:
    """모델에 선언된 테이블을 생성한다(이미 있으면 그대로 유지한다)."""
    tables = [Base.metadata.tables[name] for name in table_names]
    await conn.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables, checkfirst=True))


async def has_column(conn: AsyncConnection, table: str, column: str) -> bool:
    def _check(sync) -> bool:
        insp = inspect(sync)
        if table not in insp.get_table_names():
            return False
        return column in {c["name"] for c in insp.get_columns(table)}

    return await conn.run_sync(_check)


async def add_column(conn: AsyncConnection, table: str, column: str) -> bool:
    """모델에 선언된 컬럼을 DB 에 추가한다. 이미 있으면 False.

    기존 행이 손상되지 않도록 항상 NULL 허용으로 추가하고, 모델의 상수 기본값(불리언·정수)과 문자열
    server_default 는 DEFAULT 로 지정하여 기존 행을 채운다(기준선의 컬럼 추가와 동일한 규칙).
    NOT NULL 이 필요하면 값을 채운 뒤 같은 단계에서 `run_sql` 로 설정한다.
    """
    from app.db.baseline import column_add_sql

    if await has_column(conn, table, column):
        return False
    col = Base.metadata.tables[table].columns[column]
    await conn.execute(text(column_add_sql(table, col)))
    return True


# ─── 단계 목록(버전 2 부터) ───



async def _0002_state_out_of_redis(conn: AsyncConnection) -> None:
    """Redis 에만 있던 값 3종의 저장 위치 — 개인 잠금 PIN, POP3 의 읽음·별표, 새 메일 감시의 마지막 UID.

    저장 위치만 생성한다. 값은 코드가 최초 조회 시 Redis 에서 이전한다(본 단계는 DB 만 변경할 수 있다) —
    app/privacy/gate.py, app/mail/pop3_client.py, app/mail/poller.py.
    """
    await create_tables(conn, "privacy_pins", "mail_pop3_state")
    await add_column(conn, "mail_accounts", "last_seen_uid")
    await add_column(conn, "mail_accounts", "pop3_state_imported")


async def _0003_scim_push(conn: AsyncConnection) -> None:
    """SCIM 내보내기 프로비저닝 — 대상과 사용자·그룹 대응표(app/scim_push/models.py).

    모델 등록은 app.db.migrate.MODEL_MODULES 가 수행한다. 대응표는 대상을 참조하므로 대상 표를 먼저 생성한다.
    """
    await create_tables(conn, "scim_targets", "scim_user_maps", "scim_group_maps")


async def _0004_ai_connections(conn: AsyncConnection) -> None:
    """AI 다중 제공자 — 연결 레지스트리(ai_connections)·대화별 모델(ai_conversations.model_ref).

    기존 단일 제공자 설정(system_settings 의 ai.provider.* · ai.wif.*)을 연결 하나로 이전하고 그 모델을 워크스페이스
    기본·고급 모델로 지정한다. 암호화된 API 키는 복호화하지 않고 그대로 복사하며, 기존 키는 삭제하지 않는다
    (이전 버전으로 롤백하면 기존 설정 그대로 동작한다). 값 변환은 app.ai.connections.legacy_values 가 수행한다.
    이미 연결이 있거나 이전 완료 표시가 있으면 데이터는 변경하지 않는다.
    """
    import uuid
    from datetime import datetime, timezone

    from app.ai import connections as ai_conn

    await create_tables(conn, "ai_connections")
    await add_column(conn, "ai_conversations", "model_ref")

    rows = (await conn.execute(text(
        "SELECT key, value FROM system_settings WHERE key LIKE 'ai.provider.%' OR key LIKE 'ai.wif.%' "
        "OR key LIKE 'ai.connections.%' OR key LIKE 'ai.models.%'"
    ))).all()
    settings = {k: (v or "") for k, v in rows}
    now = datetime.now(timezone.utc)

    async def put(key: str, value: str) -> None:
        if key in settings:
            await conn.execute(text("UPDATE system_settings SET value = :v, updated_at = :t WHERE key = :k"),
                               {"k": key, "v": value, "t": now})
        else:
            await conn.execute(text("INSERT INTO system_settings (key, value, updated_at) VALUES (:k, :v, :t)"),
                               {"k": key, "v": value, "t": now})
        settings[key] = value

    if settings.get(ai_conn.MIGRATED_KEY) == "1":
        return
    has_conn = (await conn.execute(text("SELECT COUNT(*) FROM ai_connections"))).scalar() or 0
    v = ai_conn.legacy_values(settings)
    if v is not None and not has_conn:
        cid = str(uuid.uuid4())
        models = json.dumps([{"id": i, "label": ""} for i in v["model_ids"]], ensure_ascii=False)
        await conn.execute(text(
            "INSERT INTO ai_connections (id, name, kind, base_url, auth_mode, api_key_enc, wif, enabled, models, "
            "options, sort, created_at, updated_at) VALUES (:id, :name, :kind, :base_url, :auth_mode, :api_key_enc, "
            ":wif, :enabled, :models, :options, 0, :t, :t)"
        ), {"id": cid, "name": ai_conn.KIND_LABELS.get(v["kind"], v["kind"]), "kind": v["kind"],
            "base_url": v["base_url"], "auth_mode": v["auth_mode"], "api_key_enc": v["api_key_enc"], "wif": v["wif"],
            "enabled": True, "models": models, "options": v["options"], "t": now})
        await put(ai_conn.LEGACY_ID_KEY, cid)
        await put(ai_conn.DEFAULT_KEY, ai_conn.make_ref(cid, v["model"]) if v["model"] else "")
        await put(ai_conn.ADVANCED_KEY, ai_conn.make_ref(cid, v["advanced"]) if v["advanced"] else "")
    await put(ai_conn.MIGRATED_KEY, "1")


async def _0005_file_index_indexed_at(conn: AsyncConnection) -> None:
    """file_index (indexed_at, id) 인덱스 — 색인 시각 순으로 이어 읽는 질의가 표 전체를 정렬하지 않도록 한다.

    신규 설치는 모델 선언(FileIndex.__table_args__)으로 이미 생성되어 있으므로 IF NOT EXISTS 로 생략된다.
    """
    await run_sql(conn, "CREATE INDEX IF NOT EXISTS ix_file_index_indexed_at_id ON file_index (indexed_at, id)")


# 다른 채널 스레드에 잘못 연결된 답글·팔로우 정리(보안 감사 SEC-02). 답글은 본문을 보존하되 삭제 처리하며
# 일반 글로 다시 노출하지 않는다. SQLite(시험)에서도 같은 문장이 돌도록 표준 SQL 만 쓴다.
THREAD_CHANNEL_CLEANUP = (
    "DELETE FROM thread_follows WHERE EXISTS (SELECT 1 FROM messages root "
    "WHERE root.id = thread_follows.root_message_id AND root.channel_id <> thread_follows.channel_id)",
    "UPDATE messages SET is_deleted = true, parent_id = NULL, thread_broadcast = false "
    "WHERE parent_id IS NOT NULL AND EXISTS (SELECT 1 FROM messages root "
    "WHERE root.id = messages.parent_id AND root.channel_id <> messages.channel_id)",
)


async def _0006_thread_channel_cleanup(conn: AsyncConnection) -> None:
    """루트와 채널이 다른 답글·스레드 팔로우를 정리한다(데이터 단계, 모델 변경 없음)."""
    for sql in THREAD_CHANNEL_CLEANUP:
        await run_sql(conn, sql)


async def _0007_mail_drafts_account_id(conn: AsyncConnection) -> None:
    """mail_drafts.account_id 를 VARCHAR(64)로 — 내장 사서함 계정 ID('builtin-<UUID>', 44자)의 초안 저장이
    길이 초과로 실패하던 결함. 이미 64 이상이면 그대로 둔다(신규 설치는 모델 선언으로 64)."""
    await run_sql(conn, (
        "DO $$ BEGIN "
        "IF (SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'mail_drafts' AND column_name = 'account_id') < 64 THEN "
        "ALTER TABLE mail_drafts ALTER COLUMN account_id TYPE VARCHAR(64); "
        "END IF; END $$"
    ))


async def _0008_log_actor_without_fk(conn: AsyncConnection) -> None:
    """감사·접속 기록의 users 외래 키 제거 — 사용자를 삭제해도 행위자 id 가 남도록 한다. 행은 변경하지 않는다."""
    await run_sql(conn, (
        "DO $$ DECLARE c record; BEGIN "
        "FOR c IN SELECT con.conname, con.conrelid::regclass AS tbl FROM pg_constraint con "
        "WHERE con.contype = 'f' AND con.confrelid = to_regclass('users') "
        "AND con.conrelid IN (to_regclass('audit_logs'), to_regclass('access_logs')) LOOP "
        "EXECUTE format('ALTER TABLE %s DROP CONSTRAINT %I', c.tbl, c.conname); "
        "END LOOP; END $$"
    ))


async def _0009_users_gitea_login(conn: AsyncConnection) -> None:
    """Gitea 계정 명시 연결. 값은 채우지 않는다 — 사용자명이 같다는 사실은 같은 사람이라는 근거가 되지 않는다."""
    await add_column(conn, "users", "gitea_login")
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_gitea_login ON users (lower(gitea_login))")


async def _0010_mail_filters_schedule_digest(conn: AsyncConnection) -> None:
    """메일 — 필터 규칙의 계정 ID 확장(내장 사서함 'builtin-<UUID>', 44자), 예약 발송 선점 시각, 알림 메일 대기 상태.

    알림 설정의 '이메일' 항목은 발송 기능이 없던 시기에 기본 활성으로 저장되었다. 그대로 두면 사용자가 선택하지 않은
    메일이 업데이트 직후부터 발송되므로 비활성으로 초기화한다. 컬럼을 새로 추가한 실행에서만 수행하여, 반복 실행이
    이후 사용자가 활성화한 값을 변경하지 않는다.
    """
    await run_sql(conn, (
        "DO $$ BEGIN "
        "IF (SELECT character_maximum_length FROM information_schema.columns "
        "WHERE table_schema = current_schema() AND table_name = 'mail_filter_rules' AND column_name = 'account_id') < 64 THEN "
        "ALTER TABLE mail_filter_rules ALTER COLUMN account_id TYPE VARCHAR(64); "
        "END IF; END $$"
    ))
    await add_column(conn, "mail_scheduled_sends", "claimed_at")
    if await add_column(conn, "notifications", "email_state"):
        await conn.execute(text("UPDATE notification_prefs SET email = false WHERE email"))
    await run_sql(conn, (
        "CREATE INDEX IF NOT EXISTS ix_notifications_email_pending ON notifications (user_id, created_at) "
        "WHERE email_state IN ('pending', 'pending_any')"
    ))


# 소유자 없이 멤버만 남은 채널의 소유자 지정. 순위는 app/chat/service.ensure_channel_owner 와 동일하다(활성 사용자,
# 채널 관리자, 참여 순). DM 과 소유자가 있는 채널은 변경하지 않는다. SQLite(시험)에서도 실행되도록 표준 SQL 만 사용한다.
CHANNEL_OWNER_BACKFILL = (
    "UPDATE channel_members SET role = 'owner' WHERE id IN (SELECT id FROM ("
    "SELECT m.id AS id, ROW_NUMBER() OVER (PARTITION BY m.channel_id ORDER BY "
    "CASE WHEN u.is_active THEN 0 ELSE 1 END, CASE WHEN m.role = 'admin' THEN 0 ELSE 1 END, "
    "CASE WHEN m.joined_at IS NULL THEN 1 ELSE 0 END, m.joined_at, m.id) AS rn "
    "FROM channel_members m JOIN channels c ON c.id = m.channel_id JOIN users u ON u.id = m.user_id "
    "WHERE c.type <> 'dm' AND NOT EXISTS (SELECT 1 FROM channel_members o "
    "WHERE o.channel_id = m.channel_id AND o.role = 'owner')) ranked WHERE rn = 1)"
)


async def _0011_channel_owner_backfill(conn: AsyncConnection) -> None:
    """소유자가 나간 채널에 소유자를 지정한다(데이터 단계, 모델 변경 없음). 이후에는 나가는 시점에 승계한다."""
    await run_sql(conn, CHANNEL_OWNER_BACKFILL)


async def _0012_meeting_invite_mail_log(conn: AsyncConnection) -> None:
    """회의 외부 초대 메일의 발송 기록 — 사용자별 24시간 상한 판정용."""
    await create_tables(conn, "meeting_invite_mail_log")


async def _0013_dav_ctag_and_names(conn: AsyncConnection) -> None:
    """CalDAV·CardDAV — 컬렉션 변경 카운터(getctag)와 36자를 초과하는 리소스 이름. 기존 행의 값은 변경하지 않는다."""
    await add_column(conn, "calendars", "ctag_seq")
    await add_column(conn, "address_books", "ctag_seq")
    await add_column(conn, "calendar_events", "dav_name")
    await add_column(conn, "contacts", "dav_name")
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_calendar_events_dav_name "
                        "ON calendar_events (calendar_id, dav_name)")
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_contacts_dav_name ON contacts (address_book_id, dav_name)")


async def _0014_audit_chain(conn: AsyncConnection) -> None:
    """감사 기록의 해시 체인 열과 색인. 기존 행의 값은 변경하지 않는다 — 기동 후 봉인 작업이 나누어 채운다."""
    await add_column(conn, "audit_logs", "seq")
    await add_column(conn, "audit_logs", "prev_hash")
    await add_column(conn, "audit_logs", "chain_hash")
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_audit_logs_seq ON audit_logs (seq) WHERE seq IS NOT NULL")
    await run_sql(conn, "CREATE INDEX IF NOT EXISTS ix_audit_logs_unsealed ON audit_logs (created_at, id) "
                        "WHERE chain_hash IS NULL")


async def _0015_rbi_active_session_unique(conn: AsyncConnection) -> None:
    """격리 브라우저 — 사용자당 활성 세션 하나(부분 유일 인덱스).

    동시 시작으로 이미 겹친 활성 행이 있으면 최근 것만 유지하고 나머지를 종료로 표시한다. 종료한 행의 컨테이너는
    기동 후 정리 작업(app/rbi/service.py reap_once)이 고아 컨테이너로 판정하여 삭제한다.
    """
    await run_sql(conn, (
        "UPDATE rbi_sessions SET status = 'ended', end_reason = 'error', ended_at = now() "
        "WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY started_at DESC, id) AS rn "
        "FROM rbi_sessions WHERE status IN ('starting', 'running')) ranked WHERE rn > 1)"
    ))
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ux_rbi_sessions_active_user ON rbi_sessions (user_id) "
                        "WHERE status IN ('starting', 'running')")


async def _0016_users_mfa_method(conn: AsyncConnection) -> None:
    """사용자가 선택한 기본 2단계 수단. 기존 행은 NULL(선택 안 함)이며 로그인 동작은 바뀌지 않는다."""
    await add_column(conn, "users", "mfa_method")


async def _0017_sso_registry(conn: AsyncConnection) -> None:
    """외부 IdP 계정 연결과 SSO 앱 등록부. 기존 테이블과 .env 의 클라이언트·SP 는 변경하지 않는다."""
    await create_tables(conn, "external_identities", "sso_apps")


async def _0018_mail_directory(conn: AsyncConnection) -> None:
    """메일 디렉터리 — 사서함 주소 열과 서비스 사서함·별칭·예약 주소 표.

    기존 계정의 mail_address 는 채우지 않는다. 실제 사서함은 메일서버의 계정 파일에 있으며 DB 만으로는 알 수 없다.
    관리자가 app.cli mail-directory import 로 가져온다.
    """
    await create_tables(conn, "mail_routes")
    await add_column(conn, "users", "mail_address")
    await run_sql(conn, "CREATE UNIQUE INDEX IF NOT EXISTS ix_users_mail_address ON users (lower(mail_address))")


async def _0019_file_bundles(conn: AsyncConnection) -> None:
    """묶음 파일 작업 표. 기존 표는 변경하지 않는다."""
    await create_tables(conn, "file_bundle_jobs")


async def _0020_mail_draft_reply(conn: AsyncConnection) -> None:
    """초안의 답장 원문(메시지 id·메일함·작성 모드). 기존 초안은 NULL 이며 새 메일의 초안과 같게 처리된다."""
    await add_column(conn, "mail_drafts", "reply_message_id")
    await add_column(conn, "mail_drafts", "reply_mailbox_id")
    await add_column(conn, "mail_drafts", "reply_mode")


STEPS: tuple[Step, ...] = (
    Step(2, "개인 잠금 PIN·POP3 읽음 표시·새 메일 감시 위치를 DB 로", _0002_state_out_of_redis),
    Step(3, "SCIM 내보내기 대상·대응표", _0003_scim_push),
    Step(4, "AI 연결 레지스트리·대화별 모델, 기존 단일 제공자 설정을 연결로 이전", _0004_ai_connections),
    Step(5, "file_index 색인 시각 순 인덱스", _0005_file_index_indexed_at),
    Step(6, "다른 채널 스레드에 연결된 답글·팔로우 정리", _0006_thread_channel_cleanup),
    Step(7, "mail_drafts.account_id VARCHAR(64)", _0007_mail_drafts_account_id),
    Step(8, "감사·접속 기록의 users 외래 키 제거(행위자 보존)", _0008_log_actor_without_fk),
    Step(9, "users.gitea_login(Gitea 계정 명시 연결)", _0009_users_gitea_login),
    Step(10, "메일 필터 계정 ID 확장·예약 발송 선점 시각·알림 메일 대기 상태", _0010_mail_filters_schedule_digest),
    Step(11, "소유자 없는 채널의 소유자 지정", _0011_channel_owner_backfill),
    Step(12, "회의 외부 초대 메일 발송 기록", _0012_meeting_invite_mail_log),
    Step(13, "CalDAV·CardDAV 변경 카운터와 리소스 이름", _0013_dav_ctag_and_names),
    Step(14, "감사 기록 해시 체인", _0014_audit_chain),
    Step(15, "격리 브라우저 사용자당 활성 세션 하나", _0015_rbi_active_session_unique),
    Step(16, "users.mfa_method(기본 2단계 수단)", _0016_users_mfa_method),
    Step(17, "외부 IdP 계정 연결·SSO 앱 등록부", _0017_sso_registry),
    Step(18, "users.mail_address, 메일 디렉터리(서비스 사서함·별칭·예약 주소)", _0018_mail_directory),
    Step(19, "묶음 파일 작업(file_bundle_jobs)", _0019_file_bundles),
    Step(20, "mail_drafts 답장 원문", _0020_mail_draft_reply),
)
