"""스키마 버전 관리 — 실제 PostgreSQL 이 있어야 검증 가능한 항목.

환경변수 `JW_TEST_PG_URL`(관리용 접속, 예: postgresql+asyncpg://postgres:pw@host:5432/postgres)이
설정된 경우에만 실행된다. 테스트마다 임시 DB 를 생성하고 삭제한다.
"""

import asyncio
import os
import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import create_async_engine

from app.db import migrate as mg
from app.db import migrations as steps_mod
from app.db import schema_version as sv
from app.db.migrations import Step

PG_URL = os.environ.get("JW_TEST_PG_URL", "")
pytestmark = pytest.mark.skipif(not PG_URL, reason="JW_TEST_PG_URL 이 없다(실제 PostgreSQL 전용)")


def quiet(_line: str) -> None:
    return None


@pytest.fixture()
async def pg_url():
    name = "jwds_" + uuid.uuid4().hex[:12]
    admin = create_async_engine(PG_URL, isolation_level="AUTOCOMMIT")
    async with admin.connect() as conn:
        await conn.execute(text(f'CREATE DATABASE "{name}"'))
    try:
        yield make_url(PG_URL).set(database=name).render_as_string(hide_password=False)
    finally:
        async with admin.connect() as conn:
            await conn.execute(text(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
        await admin.dispose()


@pytest.fixture()
async def eng(pg_url):
    engine = create_async_engine(pg_url)
    yield engine
    await engine.dispose()


async def scalar(engine, sql: str, **params):
    async with engine.connect() as conn:
        return (await conn.execute(text(sql), params)).scalar()


async def columns(engine) -> set[tuple]:
    """(표, 컬럼, 타입, 기본값). NULL 허용 여부는 제외한다 — 기준선이 이후에 추가한 컬럼은 기존 행이 손상되지 않도록
    항상 NULL 허용으로 추가된다(버전 기록 이전부터 동일하며, 코드는 NULL 을 기본값으로 해석한다)."""
    async with engine.connect() as conn:
        rows = await conn.execute(text(
            "SELECT table_name, column_name, data_type, coalesce(column_default, '') "
            "FROM information_schema.columns WHERE table_schema = 'public'"
        ))
        return {tuple(r) for r in rows}


async def indexes(engine) -> set[str]:
    async with engine.connect() as conn:
        rows = await conn.execute(text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'"))
        return {r[0] for r in rows}


def use_steps(monkeypatch, *steps: Step) -> None:
    """테스트용 단계 목록. 단계를 지정하지 않으면 기준선만 있는 코드가 된다."""
    monkeypatch.setattr(steps_mod, "STEPS", tuple(steps))
    monkeypatch.setattr(mg, "SCHEMA_VERSION", steps[-1].version if steps else sv.BASELINE_VERSION)


async def test_new_database_reaches_baseline_without_warnings(eng):
    result = await mg.migrate(eng, log=quiet)
    assert result.applied == mg.all_steps() and result.applied[0] == (1, mg.BASELINE_NAME)
    assert result.warnings == [] and result.to_version == sv.SCHEMA_VERSION
    assert await mg.find_drift(eng) == []
    # create_all 만으로는 생성되지 않는 항목: 메시지 순번 시퀀스·기본값, trigram 인덱스, @everyone 역할
    assert "nextval" in await scalar(
        eng, "SELECT column_default FROM information_schema.columns WHERE table_name='messages' AND column_name='seq'")
    assert {"ix_messages_seq", "ix_messages_content_trgm", "ix_file_index_name_trgm"} <= await indexes(eng)
    assert await scalar(eng, "SELECT count(*) FROM chat_roles WHERE is_default") == 1
    assert await scalar(eng, "SELECT app_version FROM schema_migrations WHERE version = 1")


async def test_legacy_database_is_adopted_losslessly_and_matches_new_install(eng):
    """버전 기록 이전의 설치를 모사한다 — 컬럼·인덱스·시퀀스가 누락된 DB 에 행이 존재하는 상태."""
    await mg.migrate(eng, log=quiet)
    fresh_columns, fresh_indexes = await columns(eng), await indexes(eng)

    from datetime import datetime, timedelta, timezone

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.db.models import Channel, Message, User

    now = datetime.now(timezone.utc)
    async with AsyncSession(eng) as db:
        db.add(User(id="u1", username="kim", password_hash="x", display_name="김", email="kim@example.com"))
        await db.flush()
        db.add(Channel(id="c1", name="일반", type="public", created_by="u1"))
        await db.flush()
        db.add(Message(id="m1", channel_id="c1", sender_id="u1", content="첫째", created_at=now - timedelta(hours=2)))
        db.add(Message(id="m2", channel_id="c1", sender_id="u1", content="둘째", created_at=now - timedelta(hours=1)))
        await db.commit()

    async with eng.begin() as conn:
        for sql in (
            "DROP TABLE schema_migrations",
            # 구 스키마로 복원: 순번 없음, 인증 출처 컬럼 없음, 채널 카테고리 없음, 이모지 컬럼 폭 부족
            "ALTER TABLE messages ALTER COLUMN seq DROP NOT NULL",
            "ALTER TABLE messages ALTER COLUMN seq DROP DEFAULT",
            "UPDATE messages SET seq = NULL",
            "UPDATE channels SET last_message_seq = NULL, category_id = NULL",
            "DROP SEQUENCE messages_seq_seq",
            "DROP INDEX ix_messages_seq",
            "DROP INDEX ix_messages_content_trgm",
            "ALTER TABLE users DROP COLUMN auth_source",
            "ALTER TABLE reactions ALTER COLUMN emoji TYPE VARCHAR(10)",
            "DROP TABLE thread_follows",
            "DELETE FROM system_settings WHERE key LIKE 'chat.%'",
            "DELETE FROM chat_categories",
        ):
            await conn.execute(text(sql))
    assert (await mg.read_state(eng)).kind == "legacy"

    result = await mg.migrate(eng, log=quiet)
    assert result.applied == mg.all_steps() and result.warnings == []
    # 데이터는 유지되고 누락 항목은 보충됨
    assert await scalar(eng, "SELECT count(*) FROM users") == 1
    assert await scalar(eng, "SELECT auth_source FROM users WHERE id = 'u1'") == "local"
    assert [await scalar(eng, "SELECT seq FROM messages WHERE id = :i", i=i) for i in ("m1", "m2")] == [1, 2]
    assert await scalar(eng, "SELECT last_message_seq FROM channels WHERE id = 'c1'") == 2
    assert await scalar(eng, "SELECT category_id FROM channels WHERE id = 'c1'")
    # 신규 설치와 동일한 형태
    assert await columns(eng) == fresh_columns
    assert await indexes(eng) == fresh_indexes


async def test_eight_concurrent_runs_apply_once(pg_url):
    """워커 8개가 동시에 기동한다 — 하나만 적용하고 나머지는 대기 후 수행할 작업이 없음을 확인한다."""
    engines = [create_async_engine(pg_url) for _ in range(8)]
    try:
        results = await asyncio.gather(*(mg.ensure_schema(e, env={}, log=quiet) for e in engines))
        assert results == [sv.SCHEMA_VERSION] * 8
        assert await scalar(engines[0], "SELECT count(*) FROM schema_migrations") == sv.SCHEMA_VERSION
        assert await scalar(engines[0], "SELECT count(*) FROM chat_roles WHERE is_default") == 1
        assert await scalar(engines[0], "SELECT count(*) FROM chat_categories") == 3
        assert await mg.find_drift(engines[0]) == []
    finally:
        for e in engines:
            await e.dispose()


async def test_concurrent_step_runs_exactly_once(pg_url, monkeypatch):
    runs = []

    async def two(conn):
        runs.append(1)
        await asyncio.sleep(0.3)
        await conn.execute(text("CREATE TABLE t_two (id INTEGER PRIMARY KEY)"))   # 2회 실행 시 실패

    engines = [create_async_engine(pg_url) for _ in range(4)]
    try:
        use_steps(monkeypatch)                                        # 기준선만 있는 DB 에서 시작
        await mg.migrate(engines[0], log=quiet)
        use_steps(monkeypatch, Step(2, "둘", two))
        results = await asyncio.gather(*(mg.migrate(e, log=quiet) for e in engines))
        assert len(runs) == 1
        assert sorted(len(r.applied) for r in results) == [0, 0, 0, 1]
    finally:
        for e in engines:
            await e.dispose()


async def test_migrate_waits_while_another_holds_the_lock(eng, pg_url):
    holder = create_async_engine(pg_url)
    try:
        async with mg.migration_lock(holder):
            task = asyncio.create_task(mg.migrate(eng, log=quiet))
            await asyncio.sleep(1.0)
            assert not task.done()                                    # 잠금 해제까지 대기
            assert (await mg.read_state(holder)).kind == "empty"      # 대기 중 생성된 항목 없음
        result = await asyncio.wait_for(task, timeout=120)
        assert result.to_version == sv.SCHEMA_VERSION
    finally:
        await holder.dispose()


async def test_failed_step_rolls_back_its_ddl_and_version(eng, monkeypatch):
    use_steps(monkeypatch)
    await mg.migrate(eng, log=quiet)

    async def two(conn):
        await conn.execute(text("CREATE TABLE t_ok (id INTEGER PRIMARY KEY)"))

    async def three(conn):
        await conn.execute(text("CREATE TABLE t_half (id INTEGER PRIMARY KEY)"))
        await conn.execute(text("ALTER TABLE users ADD COLUMN half_done TEXT"))
        await conn.execute(text("SELECT 1 FROM no_such_table"))

    use_steps(monkeypatch, Step(2, "둘", two), Step(3, "셋", three))
    with pytest.raises(mg.MigrationError) as info:
        await mg.migrate(eng, log=quiet)
    assert info.value.version == 3 and "no_such_table" in str(info.value.cause)
    assert (await mg.read_state(eng)).current == 2
    assert await scalar(eng, "SELECT to_regclass('t_ok') IS NOT NULL") is True
    assert await scalar(eng, "SELECT to_regclass('t_half') IS NULL") is True          # 부분 적용된 항목 없음
    assert await scalar(
        eng, "SELECT count(*) FROM information_schema.columns WHERE table_name='users' AND column_name='half_done'") == 0

    async def three_fixed(conn):
        await conn.execute(text("CREATE TABLE t_half (id INTEGER PRIMARY KEY)"))

    use_steps(monkeypatch, Step(2, "둘", two), Step(3, "셋", three_fixed))            # 수정 후 재실행
    assert (await mg.migrate(eng, log=quiet)).applied == [(3, "셋")]


async def test_non_transactional_step_and_newer_schema(eng, monkeypatch):
    use_steps(monkeypatch)
    await mg.migrate(eng, log=quiet)

    async def two(conn):
        await conn.execute(text("CREATE INDEX CONCURRENTLY IF NOT EXISTS ix_t_users_email ON users(email)"))

    use_steps(monkeypatch, Step(2, "동시 인덱스", two, transactional=False))
    assert (await mg.migrate(eng, log=quiet)).applied == [(2, "동시 인덱스")]
    assert "ix_t_users_email" in await indexes(eng)

    monkeypatch.setattr(mg, "SCHEMA_VERSION", 1)                       # 이미지를 롤백한 상황
    monkeypatch.setattr(steps_mod, "STEPS", ())
    with pytest.raises(mg.SchemaTooNew):
        await mg.ensure_schema(eng, env={}, log=quiet)


async def test_repair_retries_skipped_optional_parts(eng):
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("DROP INDEX ix_messages_content_trgm"))
        await conn.execute(text("ALTER TABLE users DROP COLUMN auth_source"))
    with pytest.raises(mg.SchemaDrift):
        await mg.ensure_schema(eng, verify=True, env={}, log=quiet)
    await mg.migrate(eng, repair=True, log=quiet)
    assert "ix_messages_content_trgm" in await indexes(eng)
    assert await mg.ensure_schema(eng, verify=True, env={}, log=quiet) == sv.SCHEMA_VERSION


async def test_step_2_on_a_version_1_database_keeps_rows_and_matches_new_install(eng):
    """버전 1 의 DB(단계 2 가 생성하는 테이블·컬럼 없음)에 행을 삽입한 뒤 버전을 올린다 — 신규 설치와 동일한 형태가 된다."""
    await mg.migrate(eng, log=quiet)
    fresh_columns = await columns(eng)

    from sqlalchemy.ext.asyncio import AsyncSession

    from app.db.models import MailAccount, User

    async with AsyncSession(eng) as db:
        db.add(User(id="u1", username="kim", password_hash="x", display_name="김", email="kim@example.com"))
        await db.flush()
        db.add(MailAccount(
            id="a1", user_id="u1", display_name="밖", email="kim@example.net", protocol="pop3",
            imap_host="pop.example.net", smtp_host="smtp.example.net", username="kim", password_encrypted="x",
        ))
        await db.commit()
    async with eng.begin() as conn:
        for sql in (
            "DELETE FROM schema_migrations WHERE version >= 2",
            "DROP TABLE privacy_pins",
            "DROP TABLE mail_pop3_state",
            "ALTER TABLE mail_accounts DROP COLUMN last_seen_uid",
            "ALTER TABLE mail_accounts DROP COLUMN pop3_state_imported",
        ):
            await conn.execute(text(sql))
    assert (await mg.read_state(eng)).current == 1

    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == list(range(2, sv.SCHEMA_VERSION + 1))
    assert await mg.find_drift(eng) == []
    assert await scalar(eng, "SELECT email FROM mail_accounts WHERE id = 'a1'") == "kim@example.net"
    assert await scalar(eng, "SELECT last_seen_uid FROM mail_accounts WHERE id = 'a1'") is None
    assert await scalar(eng, "SELECT pop3_state_imported FROM mail_accounts WHERE id = 'a1'") is False
    assert await columns(eng) == fresh_columns
    assert await mg.ensure_schema(eng, verify=True, env={}, log=quiet) == sv.SCHEMA_VERSION


async def test_steps_after_2_create_file_index_order_index_on_a_version_2_database(eng):
    """1.0.0 설치(버전 2, 인덱스 없음)를 모사한다 — 단계 5 가 인덱스를 생성하여 신규 설치와 동일해진다."""
    await mg.migrate(eng, log=quiet)
    fresh_indexes = await indexes(eng)
    assert "ix_file_index_indexed_at_id" in fresh_indexes
    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 3"))
        await conn.execute(text("DROP INDEX ix_file_index_indexed_at_id"))
    assert (await mg.read_state(eng)).current == 2

    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == list(range(3, sv.SCHEMA_VERSION + 1))
    assert await indexes(eng) == fresh_indexes


async def test_step8_drops_log_foreign_keys_and_keeps_rows(eng):
    """단계 8 — 외래 키가 있는 기존 설치에서 제약만 제거되고, 사용자를 삭제해도 기록의 행위자가 남는다."""
    await mg.migrate(eng, log=quiet)
    fk = ("SELECT count(*) FROM pg_constraint WHERE contype = 'f' AND confrelid = 'users'::regclass "
          "AND conrelid IN ('audit_logs'::regclass, 'access_logs'::regclass)")
    assert await scalar(eng, fk) == 0                       # 신규 설치는 모델에 외래 키가 없다
    async with eng.begin() as conn:
        for sql in (
            "ALTER TABLE audit_logs ADD CONSTRAINT audit_logs_actor_id_fkey FOREIGN KEY (actor_id) REFERENCES users(id)",
            'ALTER TABLE access_logs ADD CONSTRAINT "Odd name" FOREIGN KEY (user_id) REFERENCES users(id)',
            "DELETE FROM schema_migrations WHERE version >= 8",
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) "
            "VALUES ('u1', 'kim', true, false, true, now(), now())",
            "INSERT INTO audit_logs (id, actor_id, action, created_at) VALUES ('a1', 'u1', 'auth.login', now())",
        ):
            await conn.execute(text(sql))
    assert await scalar(eng, fk) == 2
    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == [v for v, _ in mg.all_steps() if v >= 8]
    assert await scalar(eng, fk) == 0
    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = 'u1'"))
    assert await scalar(eng, "SELECT actor_id FROM audit_logs WHERE id = 'a1'") == "u1"


async def test_step9_adds_gitea_login_without_filling_it(eng):
    """단계 9 — 기존 사용자는 연결 없음으로 남고(사용자명으로 채우지 않는다), 같은 계정은 대소문자와 무관하게 한 번만 지정된다."""
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        for sql in (
            "ALTER TABLE users DROP COLUMN gitea_login",
            "DELETE FROM schema_migrations WHERE version >= 9",
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) VALUES "
            "('u1', 'kim', true, false, true, now(), now()), ('u2', 'lee', true, false, true, now(), now())",
        ):
            await conn.execute(text(sql))
    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == [v for v, _ in mg.all_steps() if v >= 9]
    assert (await mg.migrate(eng, log=quiet)).applied == []
    assert await scalar(eng, "SELECT count(*) FROM users WHERE gitea_login IS NOT NULL") == 0
    async with eng.begin() as conn:
        await conn.execute(text("UPDATE users SET gitea_login = 'Kim' WHERE id = 'u1'"))
    with pytest.raises(IntegrityError):
        async with eng.begin() as conn:
            await conn.execute(text("UPDATE users SET gitea_login = 'kim' WHERE id = 'u2'"))


async def test_step10_widens_filter_account_and_resets_email_pref_once(eng):
    """단계 10 — 계정 ID 확장·컬럼·색인 추가. 이메일 항목은 최초 실행에서만 비활성으로 초기화한다."""
    await mg.migrate(eng, log=quiet)
    fresh = await indexes(eng)
    assert "ix_notifications_email_pending" in fresh
    width = ("SELECT character_maximum_length FROM information_schema.columns "
             "WHERE table_name = 'mail_filter_rules' AND column_name = 'account_id'")
    async with eng.begin() as conn:
        for sql in (
            "DROP INDEX ix_notifications_email_pending",
            "ALTER TABLE notifications DROP COLUMN email_state",
            "ALTER TABLE mail_scheduled_sends DROP COLUMN claimed_at",
            "ALTER TABLE mail_filter_rules ALTER COLUMN account_id TYPE VARCHAR(36)",
            "DELETE FROM schema_migrations WHERE version >= 10",
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) "
            "VALUES ('u1', 'kim', true, false, true, now(), now())",
            "INSERT INTO notification_prefs (id, user_id, type, in_app, push, email, updated_at) "
            "VALUES ('p1', 'u1', 'mention', true, true, true, now())",
        ):
            await conn.execute(text(sql))
    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == [v for v, _ in mg.all_steps() if v >= 10]
    assert await scalar(eng, width) == 64 and await indexes(eng) == fresh
    assert await scalar(eng, "SELECT email FROM notification_prefs WHERE id = 'p1'") is False
    # 사용자가 활성화한 뒤 단계를 다시 실행해도 값을 유지한다
    async with eng.begin() as conn:
        await conn.execute(text("UPDATE notification_prefs SET email = true WHERE id = 'p1'"))
        await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 10"))
    await mg.migrate(eng, log=quiet)
    assert await scalar(eng, "SELECT email FROM notification_prefs WHERE id = 'p1'") is True


async def test_step11_assigns_owner_only_to_ownerless_channels(eng):
    """단계 11 — 소유자 없는 채널에만 소유자를 지정하고, 다시 실행해도 결과가 같다."""
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        for sql in (
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) VALUES "
            "('u1', 'kim', true, false, true, now(), now()), ('u2', 'lee', true, false, false, now(), now()), "
            "('u3', 'park', true, false, true, now(), now())",
            "INSERT INTO channels (id, name, type, created_by, is_archived, created_at, updated_at) "
            "SELECT id, id, type, 'u1', false, now(), now() FROM (VALUES ('c1', 'public'), ('c2', 'public'), ('c3', 'dm')) "
            "AS v(id, type)",
            "INSERT INTO channel_members (id, channel_id, user_id, role, joined_at, muted, pref_desktop, pref_push, "
            "pref_email, pref_thread_replies) SELECT id, ch, u, role, now() - d * interval '1 day', false, true, true, "
            "false, true FROM (VALUES ('m1', 'c1', 'u2', 'admin', 3), ('m2', 'c1', 'u3', 'member', 1), "
            "('m3', 'c1', 'u1', 'member', 2), ('m4', 'c2', 'u1', 'owner', 0), ('m5', 'c2', 'u3', 'admin', 0), "
            "('m6', 'c3', 'u1', 'member', 0), ('m7', 'c3', 'u3', 'member', 0)) AS v(id, ch, u, role, d)",
        ):
            await conn.execute(text(sql))
    for _ in range(2):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 11"))
        result = await mg.migrate(eng, log=quiet)
        assert [v for v, _ in result.applied] == [v for v, _ in mg.all_steps() if v >= 11]
        assert await scalar(eng, "SELECT string_agg(id, ',' ORDER BY id) FROM channel_members WHERE role = 'owner'") == "m3,m4"


async def test_step12_13_add_invite_log_and_dav_columns(eng):
    """단계 12·13 — 기존 일정·연락처는 이름 없이 유지되고, 같은 컬렉션의 같은 리소스 이름만 거부한다."""
    await mg.migrate(eng, log=quiet)
    fresh = await indexes(eng)
    assert {"ix_calendar_events_dav_name", "ix_contacts_dav_name", "ix_meeting_invite_mail_log_user_sent"} <= fresh
    async with eng.begin() as conn:
        for sql in (
            "DROP TABLE meeting_invite_mail_log",
            "DROP INDEX ix_calendar_events_dav_name",
            "DROP INDEX ix_contacts_dav_name",
            "ALTER TABLE calendars DROP COLUMN ctag_seq",
            "ALTER TABLE address_books DROP COLUMN ctag_seq",
            "ALTER TABLE calendar_events DROP COLUMN dav_name",
            "ALTER TABLE contacts DROP COLUMN dav_name",
            "DELETE FROM schema_migrations WHERE version >= 12",
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) "
            "VALUES ('u1', 'kim', true, false, true, now(), now())",
            "INSERT INTO address_books (id, user_id, name, is_default, created_at) VALUES ('b1', 'u1', '연락처', true, now())",
            "INSERT INTO contacts (id, address_book_id, full_name, is_favorite, created_at, updated_at) "
            "VALUES ('k1', 'b1', '김', false, now(), now()), ('k2', 'b1', '이', false, now(), now())",
        ):
            await conn.execute(text(sql))
    result = await mg.migrate(eng, log=quiet)
    assert [v for v, _ in result.applied] == [v for v, _ in mg.all_steps() if v >= 12]
    assert await indexes(eng) == fresh
    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 12"))
    await mg.migrate(eng, log=quiet)                         # 다시 실행해도 같은 상태
    assert await indexes(eng) == fresh
    assert await scalar(eng, "SELECT count(*) FROM contacts WHERE dav_name IS NULL") == 2
    assert await scalar(eng, "SELECT ctag_seq FROM address_books WHERE id = 'b1'") == 0
    async with eng.begin() as conn:
        await conn.execute(text("UPDATE contacts SET dav_name = 'x' WHERE id = 'k1'"))
    with pytest.raises(IntegrityError):
        async with eng.begin() as conn:
            await conn.execute(text("UPDATE contacts SET dav_name = 'x' WHERE id = 'k2'"))


async def test_step14_adds_audit_chain_and_seals_existing_rows(eng, monkeypatch):
    """단계 14 — 기존 감사 행을 변경하지 않고 열·부분 색인을 추가한다. 기존 행은 봉인 작업이 채우며 동시 봉인은 배타적이다."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.admin import audit_chain as ac

    await mg.migrate(eng, log=quiet)
    fresh = await indexes(eng)
    assert {"ix_audit_logs_seq", "ix_audit_logs_unsealed"} <= fresh
    async with eng.begin() as conn:
        for sql in (
            "DROP INDEX ix_audit_logs_seq", "DROP INDEX ix_audit_logs_unsealed",
            "ALTER TABLE audit_logs DROP COLUMN seq, DROP COLUMN prev_hash, DROP COLUMN chain_hash",
            "DELETE FROM schema_migrations WHERE version >= 14",
            "INSERT INTO audit_logs (id, action, details, created_at) SELECT 'a' || g, 'settings.update', '{}', "
            "now() - g * interval '1 second' FROM generate_series(1, 500) g",
        ):
            await conn.execute(text(sql))
    for _ in range(2):
        await mg.migrate(eng, log=quiet)
        assert await indexes(eng) == fresh
        assert await scalar(eng, "SELECT count(*) FROM audit_logs WHERE chain_hash IS NULL") == 500
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 14"))
    await mg.migrate(eng, log=quiet)

    factory = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)

    async def worker():
        total = 0
        while await scalar(eng, "SELECT count(*) FROM audit_logs WHERE chain_hash IS NULL"):
            async with factory() as s:
                total += await ac.seal_pending(s, limit=100)      # 다른 워커가 봉인 중이면 0
        return total

    assert sum(await asyncio.gather(*[worker() for _ in range(4)])) == 500
    import app.db.session as session_mod
    monkeypatch.setattr(session_mod, "async_session", factory)
    out = await ac.snapshot_verify()
    assert out["ok"], out["problems"]
    assert out["checked"] == 500 and out["unsealed"] == 0


async def test_step15_keeps_latest_active_rbi_session_and_serializes_starts(eng, monkeypatch):
    """단계 15 — 겹친 활성 행은 최근 것만 유지한다. 여러 연결의 동시 시작도 전체 상한을 초과하지 않는다."""
    import asyncio
    from types import SimpleNamespace

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.config import get_settings
    from app.rbi import service as svc
    from app.rbi.models import RbiSession

    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("DROP INDEX ux_rbi_sessions_active_user"))
        await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 15"))
        await conn.execute(text(
            "INSERT INTO rbi_sessions (id, user_id, target_id, target_key, status, container_name, vnc_password_enc, "
            "idle_minutes, max_hours, started_at, last_seen_at) SELECT id, u, 't', 'k', st, id, '', 15, 8, "
            "now() - m * interval '1 minute', now() FROM (VALUES ('s1', 'u1', 'running', 5), ('s2', 'u1', 'starting', 1), "
            "('s3', 'u1', 'ended', 0), ('s4', 'u2', 'running', 9)) AS v(id, u, st, m)"))
    for _ in range(2):
        await mg.migrate(eng, log=quiet)
        assert "ux_rbi_sessions_active_user" in await indexes(eng)
        assert await scalar(eng, "SELECT string_agg(id, ',' ORDER BY id) FROM rbi_sessions "
                                 "WHERE status IN ('starting', 'running')") == "s2,s4"
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 15"))
    await mg.migrate(eng, log=quiet)

    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM rbi_sessions"))
    monkeypatch.setattr(get_settings(), "rbi_max_sessions", 2)
    monkeypatch.setattr(svc, "_start_lock", lambda: asyncio.Lock())      # 워커 간 상황 — 프로세스 내 잠금을 공유하지 않는다
    factory = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    target = SimpleNamespace(id="t", key="k")

    async def one(i):
        async with factory() as s:
            row = RbiSession(id=f"n{i}", user_id=f"u{i % 5}", target_id="t", target_key="k", status="starting",
                             container_name=f"n{i}", vnc_password_enc="")
            try:
                return await svc._reserve(s, f"u{i % 5}", target, row)
            except svc.SessionStartError as e:
                return e.status
    await asyncio.gather(*[one(i) for i in range(10)])
    assert await scalar(eng, "SELECT count(*) FROM rbi_sessions WHERE status = 'starting'") == 2
    assert await scalar(eng, "SELECT count(DISTINCT user_id) FROM rbi_sessions WHERE status = 'starting'") == 2


async def test_step16_adds_mfa_method_twice(eng):
    """단계 16 — users.mfa_method 를 추가한다. 기존 사용자의 값은 NULL 이며, 다시 적용해도 결과가 같다."""
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("ALTER TABLE users DROP COLUMN mfa_method"))
        await conn.execute(text(
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at, totp_secret) "
            "VALUES ('u1', 'kim', true, true, true, now(), now(), 'S')"))
    for value in (None, "duo"):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 16"))
        await mg.migrate(eng, log=quiet)
        assert await scalar(eng, "SELECT mfa_method FROM users WHERE id = 'u1'") == value
        assert await scalar(eng, "SELECT totp_secret FROM users WHERE id = 'u1'") == "S"
        async with eng.begin() as conn:
            await conn.execute(text("UPDATE users SET mfa_method = 'duo' WHERE id = 'u1'"))


async def test_step17_creates_sso_tables_twice(eng):
    """단계 17 — 외부 IdP 계정 연결과 SSO 앱 등록부. 다시 적용해도 기존 행을 유지하며, 사용자를 삭제하면 연결도 삭제된다."""
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("DROP TABLE external_identities, sso_apps"))
        await conn.execute(text(
            "INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) "
            "VALUES ('u1', 'kim', true, false, true, now(), now())"))
        await conn.execute(text("INSERT INTO system_settings (key, value, updated_at) VALUES ('auth.order', 'ldap,local', now())"))
    for round_no in range(2):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 17"))
        await mg.migrate(eng, log=quiet)
        if round_no == 0:
            async with eng.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO external_identities (id, user_id, provider_id, subject, created_at) VALUES ('e1', 'u1', 'corp', 's1', now())"))
                await conn.execute(text(
                    "INSERT INTO sso_apps (id, protocol, name, enabled, source, client_id, config, allowed_groups, created_at, updated_at) "
                    "VALUES ('a1', 'oidc', 'x', true, 'screen', 'c1', '{}', '[]', now(), now())"))
    assert await scalar(eng, "SELECT count(*) FROM external_identities") == 1
    assert await scalar(eng, "SELECT client_id FROM sso_apps") == "c1"
    assert await scalar(eng, "SELECT value FROM system_settings WHERE key = 'auth.order'") == "ldap,local"
    for sql in ("INSERT INTO external_identities (id, user_id, provider_id, subject, created_at) VALUES ('e2', 'u1', 'corp', 's2', now())",
                "INSERT INTO external_identities (id, user_id, provider_id, subject, created_at) VALUES ('e3', 'u1', 'corp', 's1', now())"):
        with pytest.raises(IntegrityError):
            async with eng.begin() as conn:
                await conn.execute(text(sql))
    async with eng.begin() as conn:
        await conn.execute(text("DELETE FROM users WHERE id = 'u1'"))
    assert await scalar(eng, "SELECT count(*) FROM external_identities") == 0


async def test_step18_adds_the_mail_directory_twice(eng):
    """단계 18 — 메일 디렉터리. 기존 사용자의 값은 변경하지 않고, 다시 적용해도 등록된 주소를 유지한다. 같은 사서함 주소는 하나만 허용한다."""
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("DROP TABLE mail_routes"))
        await conn.execute(text("ALTER TABLE users DROP COLUMN mail_address"))
        for name in ("kim", "lee"):
            await conn.execute(text(
                "INSERT INTO users (id, username, email, email_verified, is_admin, is_active, created_at, updated_at) "
                "VALUES (:n, :n, :e, true, false, true, now(), now())"), {"n": name, "e": f"{name}@example.com"})
    for round_no in range(2):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 18"))
        await mg.migrate(eng, log=quiet)
        if round_no == 0:
            assert await scalar(eng, "SELECT count(*) FROM users WHERE mail_address IS NOT NULL") == 0
            async with eng.begin() as conn:
                await conn.execute(text("UPDATE users SET mail_address = 'kim@example.com' WHERE id = 'kim'"))
                await conn.execute(text(
                    "INSERT INTO mail_routes (id, address, kind, targets, created_at, updated_at) "
                    "VALUES ('r1', 'team@example.com', 'alias', '[\"kim@example.com\"]', now(), now())"))
    assert await scalar(eng, "SELECT mail_address FROM users WHERE id = 'kim'") == "kim@example.com"
    assert await scalar(eng, "SELECT enabled FROM mail_routes WHERE address = 'team@example.com'") is True
    for sql in ("UPDATE users SET mail_address = 'KIM@example.com' WHERE id = 'lee'",
                "INSERT INTO mail_routes (id, address, kind, created_at, updated_at) VALUES ('r2', 'team@example.com', 'alias', now(), now())"):
        with pytest.raises(IntegrityError):
            async with eng.begin() as conn:
                await conn.execute(text(sql))


async def test_step19_adds_bundle_jobs_twice_and_claims_are_exclusive(eng, monkeypatch):
    """단계 19 — 묶음 파일 작업 표. 다시 적용해도 행을 유지한다. 여러 워커가 동시에 선점해도 작업 하나는 한 워커만 처리한다."""
    import asyncio

    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

    from app.files import bundles

    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        await conn.execute(text("DROP TABLE file_bundle_jobs"))
    for round_no in range(2):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 19"))
        await mg.migrate(eng, log=quiet)
        if round_no == 0:
            async with eng.begin() as conn:
                await conn.execute(text(
                    "INSERT INTO file_bundle_jobs (id, user_id, name, paths, status, done_bytes, done_files, skipped, attempts, "
                    "downloads, created_at) VALUES ('j1', 'u1', 'a.zip', '[]', 'queued', 0, 0, 0, 0, 0, now())"))
    assert await scalar(eng, "SELECT count(*) FROM file_bundle_jobs") == 1
    factory = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(bundles, "session", lambda: factory())
    claimed = await asyncio.gather(*(bundles.claim_next() for _ in range(6)))
    assert [c for c in claimed if c] == ["j1"]
    assert await scalar(eng, "SELECT attempts FROM file_bundle_jobs") == 1


async def test_step20_adds_draft_reply_columns_twice(eng):
    """단계 20 — 초안의 답장 원문 열. 기존 초안은 NULL 이며, 다시 적용해도 저장된 값을 유지한다."""
    cols = ("reply_message_id", "reply_mailbox_id", "reply_mode")
    await mg.migrate(eng, log=quiet)
    async with eng.begin() as conn:
        for c in cols:
            await conn.execute(text(f"ALTER TABLE mail_drafts DROP COLUMN {c}"))
        await conn.execute(text("INSERT INTO users (id, username, email_verified, is_admin, is_active, created_at, updated_at) "
                                "VALUES ('u1', 'u1', true, false, true, now(), now())"))
        await conn.execute(text("INSERT INTO mail_drafts (id, user_id, subject, created_at, updated_at) VALUES ('d1', 'u1', '이전 초안', now(), now())"))
    for round_no in range(2):
        async with eng.begin() as conn:
            await conn.execute(text("DELETE FROM schema_migrations WHERE version >= 20"))
        await mg.migrate(eng, log=quiet)
        if round_no == 0:
            assert await scalar(eng, "SELECT count(*) FROM mail_drafts WHERE reply_message_id IS NULL AND reply_mode IS NULL") == 1
            async with eng.begin() as conn:
                await conn.execute(text("UPDATE mail_drafts SET reply_message_id = '<a@x>', reply_mode = 'reply' WHERE id = 'd1'"))
    assert await scalar(eng, "SELECT reply_message_id FROM mail_drafts WHERE id = 'd1'") == "<a@x>"
    assert await scalar(eng, "SELECT subject FROM mail_drafts WHERE id = 'd1'") == "이전 초안"
