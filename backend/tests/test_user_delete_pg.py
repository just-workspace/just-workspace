"""사용자 삭제와 회의 초대 상한 — 실제 PostgreSQL 의 외래 키·CASCADE·잠금으로 검증한다.

SQLite 시험은 외래 키를 적용하지 않으므로 함께 삭제되는 행과 삭제 순서의 오류를 확인할 수 없다.
환경변수 `JW_TEST_PG_URL` 이 설정된 경우에만 실행된다(tests/test_schema_migrate_pg.py 와 동일).
"""

import asyncio
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

import app.main  # noqa: F401 — 모든 모델 등록
from app.admin import user_transfer
from app.admin import users_ext as ux
from app.ai.models import AIConversation, AIMessage, AIProject, AIProjectShare
from app.chat import service as chat_service
from app.db import migrate as mg
from app.db.models import (
    AuditLog, CalendarDB, CalendarEventAttendee, CalendarEventDB, CalendarShareDB, ChannelMember, FileComment,
    FileShare, MeetingDB, MeetingInvitee, Message, ShareLink, User,
)
from tests.test_schema_migrate_pg import PG_URL, eng, pg_url, quiet  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason="JW_TEST_PG_URL 이 없다(실제 PostgreSQL 전용)")
NOW = datetime.now(timezone.utc)


class _Req:
    headers: dict = {}
    client = None


@pytest.fixture()
async def factory(eng, monkeypatch, tmp_path):  # noqa: F811
    import app.db.session as dbs
    import app.rbi.service as rbi_service
    from app.auth import sessions as sess_mod
    from app.files import service as fs
    from app.meetings import livekit

    async def _noop(*_a, **_k):
        return None
    await mg.migrate(eng, log=quiet)
    f = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(dbs, "async_session", f)
    monkeypatch.setattr(fs, "STORAGE_ROOT", tmp_path)
    monkeypatch.setattr(fs, "VERSIONS_ROOT", tmp_path / ".versions")
    monkeypatch.setattr(livekit, "kick_user_everywhere_soon", lambda uid: None)
    monkeypatch.setattr(sess_mod, "revoke_user_sessions", _noop)
    monkeypatch.setattr(rbi_service, "enforce_access_quietly", _noop)
    monkeypatch.setattr(user_transfer, "after_commit_meetings", _noop)
    async with f() as s:
        s.add_all([User(id=u, username=u, email=f"{u}@x", password_hash="x", is_admin=u == "admin")
                   for u in ("admin", "kim", "bob")])
        await s.commit()
    return f


async def _seed(s, storage):
    kim = storage / "users" / "kim"
    kim.mkdir(parents=True)
    (kim / "a.txt").write_text("a")
    ch = await chat_service.create_channel(s, "dev", "public", "kim", member_ids=["bob"])
    msg = await chat_service.create_message(s, ch.id, "kim", "글")
    await chat_service.save_message(s, "bob", msg["id"])
    s.add_all([CalendarDB(id="cal", user_id="kim", name="c"), CalendarDB(id="team", user_id="kim", name="t")])
    await s.flush()
    s.add(CalendarShareDB(calendar_id="team", shared_with_user_id="bob"))
    s.add_all([
        CalendarEventDB(id="shared", calendar_id="cal", title="s", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1)),
        CalendarEventDB(id="mine", calendar_id="cal", title="m", start=NOW + timedelta(days=1), end=NOW + timedelta(days=1)),
    ])
    s.add(MeetingDB(id="mt", room_name="r", title="t", host_user_id="kim", share_token="tok", status="scheduled"))
    await s.flush()
    s.add(CalendarEventAttendee(event_id="shared", email="bob@x", user_id="bob"))
    s.add(MeetingInvitee(meeting_id="mt", user_id="bob"))
    s.add_all([
        FileShare(id="fs", owner_id="kim", file_path="my/a.txt", shared_with_user_id="bob", role="view"),
        FileComment(id="fc", owner_id="kim", file_path="my/a.txt", author_id="bob", content="c"),
        ShareLink(token="tk", file_path="my/a.txt", display_name="a", created_by="kim"),
        AIProject(id="p", owner_id="kim", name="p"), AIProject(id="own", owner_id="kim", name="o"),
        AIConversation(id="cv", user_id="kim", title="t"),
    ])
    await s.flush()
    s.add_all([AIProjectShare(project_id="p", group_id="g"),
               AIMessage(conversation_id="cv", user_id="kim", role="user", content="x")])
    await s.commit()
    return ch.id, msg["id"]


async def test_delete_with_transfer_keeps_data_of_others(factory, tmp_path):
    async with factory() as s:
        cid, mid = await _seed(s, tmp_path)
        admin = await s.get(User, "admin")
        with pytest.raises(HTTPException) as e:
            await ux.delete_user("kim", _Req(), confirm="kim", admin=admin, db=s)
        assert e.value.status_code == 409
        await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True, admin=admin, db=s)
    async with factory() as s:
        assert await s.get(User, "kim") is None
        assert (await s.get(MeetingDB, "mt")).host_user_id == "admin"
        assert await s.scalar(select(func.count()).select_from(MeetingInvitee)) == 1
        assert (await s.get(CalendarDB, "team")).user_id == "admin"
        assert await s.get(CalendarDB, "cal") is None and await s.get(CalendarEventDB, "mine") is None
        assert await s.get(CalendarEventDB, "shared") is not None
        assert await s.scalar(select(CalendarEventAttendee.user_id)) == "bob"
        fs = await s.get(FileShare, "fs")
        assert (fs.owner_id, fs.file_path) == ("admin", "my/kim 이관 파일/a.txt")
        assert (await s.get(FileComment, "fc")).owner_id == "admin"
        assert await s.scalar(select(ShareLink.created_by)) == "admin"
        assert (await s.execute(select(AIProject.id, AIProject.owner_id))).all() == [("p", "admin")]
        assert await s.scalar(select(func.count()).select_from(AIMessage)) == 0
        assert await s.scalar(select(ChannelMember.role).where(ChannelMember.channel_id == cid)) == "owner"
        assert (await s.get(Message, mid)).sender_id is None                 # 메시지는 남는다
        assert await s.scalar(select(func.count()).select_from(AuditLog).where(AuditLog.action == "user.delete")) == 1
    assert (tmp_path / "users" / "admin" / "kim 이관 파일" / "a.txt").read_text() == "a"


async def test_connection_loss_before_commit_restores_everything(factory, eng, tmp_path, monkeypatch):  # noqa: F811
    """커밋 직전에 DB 연결이 끊어진 경우 — 트랜잭션이 취소되고 파일이 원래 위치로 돌아온다."""
    from sqlalchemy import text
    async with factory() as s:
        await _seed(s, tmp_path)
        admin = await s.get(User, "admin")
        real = s.commit

        async def cut():
            pid = await s.scalar(text("SELECT pg_backend_pid()"))
            async with eng.connect() as other:
                await other.execute(text("SELECT pg_terminate_backend(:p)"), {"p": pid})
            await real()
        monkeypatch.setattr(s, "commit", cut)
        with pytest.raises((DBAPIError, OSError)):
            await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True, admin=admin, db=s)
    async with factory() as s:
        assert await s.get(User, "kim") is not None
        assert (await s.get(MeetingDB, "mt")).host_user_id == "kim"
        assert (await s.get(FileShare, "fs")).owner_id == "kim"
        assert await s.get(AIProject, "own") is not None
        assert await s.scalar(select(func.count()).select_from(AIMessage)) == 1
    assert (tmp_path / "users" / "kim" / "a.txt").read_text() == "a"
    assert not (tmp_path / "users" / "admin" / "kim 이관 파일").exists()
    assert not list((tmp_path / ".transfers").glob("*"))


async def test_invite_quota_is_serialized_per_user(factory):
    """같은 사용자의 동시 초대 요청이 함께 상한을 통과하지 않는다."""
    from app.db.models import SystemSetting
    from app.meetings import repo
    from app.meetings import router as mr
    from app.meetings.schemas import InviteeItem

    async with factory() as s:
        s.add(SystemSetting(key=mr.INVITE_EXTERNAL_DAILY_LIMIT_KEY, value="3"))
        s.add(MeetingDB(id="mt", room_name="r", title="t", host_user_id="kim", share_token="tok", status="scheduled"))
        await s.commit()

    async def invite(n):
        items = [InviteeItem(type="external", email=f"g{n}-{i}@ext") for i in range(2)]
        async with factory() as s:
            await mr._check_external_invite_quota(s, await s.get(User, "kim"), items, meeting_id="mt")
            await asyncio.sleep(0.2)
            await repo.add_invitees(s, "mt", items, host_user_id="kim")
            await s.commit()
    res = await asyncio.gather(*(invite(n) for n in range(4)), return_exceptions=True)
    assert [r for r in res if r is None] == [None]
    assert all(isinstance(r, HTTPException) and r.status_code == 429 for r in res if r is not None)
