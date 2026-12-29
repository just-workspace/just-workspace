"""사용자 삭제 — 소유 이전, 개인 데이터 정리, 파일 이전의 실패·중단 시 데이터 보존(2026-12-11 감사).

#14   FK 가 없는 자격·개인 데이터 행을 함께 삭제한다
#15   예정 회의·공유 캘린더·다른 참석자가 있는 일정·그룹 공유 AI 프로젝트는 인수자에게 이전한다
#109  삭제된 사용자의 파일 색인을 회수한다
#134  개인 파일과 공유·댓글·링크·채널 연결 폴더를 인수자에게 옮긴다(transfer_files)
"""

import asyncio
import json
import uuid
from datetime import datetime, timedelta, timezone

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.main  # noqa: F401 — 모든 모델 등록
from app.admin import user_transfer
from app.admin import users_ext as ux
from app.ai.models import AIConversation, AIMemory, AIProject, AIProjectFile, AIProjectShare
from app.db.models import (
    AppPassword, AuditLog, Base, CalendarDB, CalendarEventAttendee, CalendarEventDB, CalendarShareDB, Channel,
    ChannelMember, FileComment, FileIndex, FileShare, MailFilterRule, MeetingDB, MeetingRecording, ShareLink, User,
)

NOW = datetime.now(timezone.utc)
FOLDER = "kim 이관 파일"


class _Req:
    headers: dict = {}
    client = None


@pytest.fixture()
async def db(monkeypatch, tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{(tmp_path / 't.db').as_posix()}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    import app.db.session as dbs
    import app.rbi.service as rbi_service
    from app.auth import sessions as sess_mod
    from app.meetings import livekit

    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(dbs, "async_session", factory)
    monkeypatch.setattr(livekit, "kick_user_everywhere_soon", lambda uid: None)
    monkeypatch.setattr(sess_mod, "revoke_user_sessions", _noop)
    monkeypatch.setattr(rbi_service, "enforce_access_quietly", _noop)
    monkeypatch.setattr(user_transfer, "after_commit_meetings", _noop)
    async with factory() as s:
        s.add(User(id="admin", username="admin", email="admin@x", password_hash="x", is_admin=True))
        s.add(User(id="kim", username="kim", email="kim@x", password_hash="x", display_name="김민지"))
        s.add(User(id="bob", username="bob", email="bob@x", password_hash="x"))
        await s.commit()
        yield s
    await engine.dispose()


async def _admin(db):
    return await db.get(User, "admin")


@pytest.fixture()
def storage(monkeypatch, tmp_path):
    from app.files import indexer
    from app.files import service as fs

    root = tmp_path / "storage"
    monkeypatch.setattr(fs, "STORAGE_ROOT", root)
    monkeypatch.setattr(fs, "VERSIONS_ROOT", root / ".versions")
    monkeypatch.setattr(indexer, "STORAGE_ROOT", root)
    kim = root / "users" / "kim"
    (kim / "proj").mkdir(parents=True)
    (kim / "proj" / "plan.docx").write_text("plan")
    (kim / "memo.txt").write_text("memo")
    (kim / ".trash").mkdir()
    (root / ".versions" / "kim" / "memo.txt").mkdir(parents=True)
    (root / ".versions" / "kim" / "memo.txt" / "1").write_text("v1")
    return root


def _tree(root):
    """저장소의 모든 파일 → 내용(이전 기록 제외). 실패·중단 전후 비교용."""
    return {p.relative_to(root).as_posix(): p.read_text() for p in sorted(root.rglob("*"))
            if p.is_file() and ".transfers" not in p.parts}


async def _delete(db, **kw):
    return await ux.delete_user("kim", _Req(), confirm="kim", admin=await _admin(db), db=db, **kw)


# ── #14 개인 데이터 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_personal_rows_without_fk_are_removed(db):
    from app.db.models import ChatPermissionOverwrite, MeetingInviteMailLog

    db.add(AppPassword(user_id="kim", name="phone", token_hash="h" * 64))
    db.add(MailFilterRule(user_id="kim", name="r", field="from", value="x", target_folder="f"))
    db.add(AIConversation(user_id="kim", title="t"))
    db.add(AIMemory(user_id="kim", kind="fact", text="c"))
    db.add(MeetingInviteMailLog(user_id="kim", email="a@ext"))
    db.add(ChatPermissionOverwrite(target_kind="channel", target_id="c1", subject_kind="user", subject_id="kim"))
    db.add(ChatPermissionOverwrite(target_kind="channel", target_id="c1", subject_kind="role", subject_id="kim"))
    db.add(AIMemory(user_id="bob", kind="fact", text="keep"))
    await db.commit()
    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    for key in ("app_passwords", "mail_filter_rules", "ai_conversations", "ai_memories"):
        assert impact["deleted"][f"{key}.user_id"] == 1
    await _delete(db)
    for model in (AppPassword, MailFilterRule, AIConversation, MeetingInviteMailLog):
        assert (await db.execute(select(model.id))).first() is None
    assert (await db.execute(select(AIMemory.user_id))).scalars().all() == ["bob"]
    assert (await db.execute(select(ChatPermissionOverwrite.subject_kind))).scalars().all() == ["role"]


@pytest.mark.asyncio
async def test_owned_chat_channel_gets_new_owner(db):
    db.add(Channel(id="c1", name="dev", type="public", created_by="kim"))
    db.add(ChannelMember(channel_id="c1", user_id="kim", role="owner"))
    db.add(ChannelMember(channel_id="c1", user_id="bob", role="member"))
    await db.commit()
    await _delete(db, transfer_to="admin")
    assert (await db.execute(select(ChannelMember.role).where(ChannelMember.user_id == "bob"))).scalar_one() == "owner"


@pytest.mark.asyncio
async def test_count_failure_stops_delete(db, monkeypatch):
    """인계 대상의 조회가 실패하면 0건으로 처리하지 않고 중단한다 — 다른 사용자의 회의·일정이 함께 삭제되지 않는다."""
    async def boom(*_a):
        raise OperationalError("select", {}, Exception("connection lost"))
    monkeypatch.setattr(user_transfer, "_meetings", boom)
    with pytest.raises(OperationalError):
        await _delete(db)
    await db.rollback()
    assert await db.get(User, "kim") is not None


# ── #15 회의·일정·AI 프로젝트 ────────────────────────────


async def _seed_calendar(db):
    cal = CalendarDB(id="cal-kim", user_id="kim", name="내 캘린더")
    team = CalendarDB(id="cal-team", user_id="kim", name="팀 캘린더")
    db.add_all([cal, team])
    db.add(CalendarShareDB(calendar_id="cal-team", shared_with_user_id="bob"))
    db.add(CalendarEventDB(id="ev-shared", calendar_id="cal-kim", title="주간 회의",
                           start=NOW + timedelta(days=3), end=NOW + timedelta(days=3, hours=1)))
    db.add(CalendarEventDB(id="ev-shared-x", calendar_id="cal-kim", title="회차 예외", parent_event_id="ev-shared",
                           start=NOW + timedelta(days=10), end=NOW + timedelta(days=10, hours=1)))
    db.add(CalendarEventDB(id="ev-private", calendar_id="cal-kim", title="병원",
                           start=NOW + timedelta(days=1), end=NOW + timedelta(days=1, hours=1)))
    db.add(CalendarEventAttendee(event_id="ev-shared", email="bob@x", user_id="bob"))
    db.add(CalendarEventAttendee(event_id="ev-shared", email="kim@x", user_id="kim"))
    db.add(CalendarEventAttendee(event_id="ev-private", email="kim@x", user_id="kim"))
    db.add(MeetingDB(id="m-next", room_name="room-next", title="전사 회의", host_user_id="kim",
                     share_token="tok-next", status="scheduled", scheduled_at=NOW + timedelta(days=7)))
    db.add(MeetingRecording(filename="r.mp4", room_name="room-past", meeting_id="m-past", host_user_id="kim"))
    db.add(MeetingDB(id="m-past", room_name="room-past", title="지난 회의", host_user_id="kim",
                     share_token="tok-past", status="ended"))
    await db.commit()


@pytest.mark.asyncio
async def test_meetings_and_shared_events_require_and_move_to_heir(db):
    await _seed_calendar(db)
    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["transfer_required"]["meetings.host_user_id"] == 1           # 예정 회의만 필수
    assert impact["transfer_required"]["calendars.shared"] == 1
    assert impact["transfer_required"]["calendar_events.shared"] == 1
    assert impact["transfer_optional"]["meetings.host_user_id"] == 2

    with pytest.raises(HTTPException) as e:
        await ux.delete_user("kim", _Req(), confirm="kim", admin=await _admin(db), db=db)
    assert e.value.status_code == 409

    db.expire_all()
    assert await db.get(MeetingDB, "m-next") is not None and await db.get(CalendarEventDB, "ev-shared") is not None

    res = await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", admin=await _admin(db), db=db)
    assert res["shared_moved"]["meetings"] == 2 and res["shared_moved"]["events"] == 1
    db.expire_all()
    assert {m.host_user_id for m in (await db.execute(select(MeetingDB))).scalars()} == {"admin"}
    assert (await db.execute(select(MeetingRecording.host_user_id))).scalar_one() == "admin"
    assert (await db.get(CalendarDB, "cal-team")).user_id == "admin"
    moved = await db.get(CalendarEventDB, "ev-shared")
    new_cal = await db.get(CalendarDB, moved.calendar_id)
    assert new_cal.user_id == "admin" and new_cal.name == "kim 이관 일정"
    assert (await db.get(CalendarEventDB, "ev-shared-x")).calendar_id == new_cal.id   # 회차 예외도 함께 옮긴다
    assert (await db.get(CalendarEventDB, "ev-private")).calendar_id == "cal-kim"      # 개인 일정은 옮기지 않는다
    # 참석자 칸의 사용자만 비운다(주소는 남는다)
    att = (await db.execute(select(CalendarEventAttendee).where(CalendarEventAttendee.email == "kim@x",
                                                                 CalendarEventAttendee.event_id == "ev-shared"))).scalar_one()
    assert att.user_id is None


@pytest.mark.asyncio
async def test_attendee_only_on_override_moves_whole_series(db):
    """참석자가 회차 예외에만 있어도 마스터와 함께 옮긴다 — 예외 행만 옮기면 반복 일정이 끊어진다."""
    db.add(CalendarDB(id="cal", user_id="kim", name="c"))
    db.add(CalendarEventDB(id="m", calendar_id="cal", title="반복", recurrence_rule="FREQ=WEEKLY", start=NOW, end=NOW))
    db.add(CalendarEventDB(id="x", calendar_id="cal", title="예외", parent_event_id="m",
                           start=NOW + timedelta(days=7), end=NOW + timedelta(days=7, hours=1)))
    db.add(CalendarEventAttendee(event_id="x", email="bob@x", user_id="bob"))
    await db.commit()
    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["transfer_required"] == {"calendar_events.shared": 1}
    await _delete(db, transfer_to="bob")
    db.expire_all()
    a, b = await db.get(CalendarEventDB, "m"), await db.get(CalendarEventDB, "x")
    assert a.calendar_id == b.calendar_id != "cal"


@pytest.mark.asyncio
async def test_shared_calendar_drops_self_share_and_heir_saves(db):
    db.add(CalendarDB(id="cal-team", user_id="kim", name="팀"))
    db.add(CalendarDB(id="cal-mine", user_id="kim", name="내 것"))
    db.add(CalendarShareDB(calendar_id="cal-team", shared_with_user_id="bob"))
    db.add(CalendarShareDB(calendar_id="cal-team", shared_with_user_id="admin"))
    await db.commit()

    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["heir_saves"] == {"calendars.user_id": 1}
    assert impact["deleted"]["calendars.user_id"] == 2

    await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", admin=await _admin(db), db=db)
    db.expire_all()
    rows = (await db.execute(select(CalendarShareDB.calendar_id, CalendarShareDB.shared_with_user_id))).all()
    assert sorted(rows) == [("cal-team", "bob")]
    assert (await db.get(CalendarDB, "cal-team")).user_id == "admin"


@pytest.mark.asyncio
async def test_shared_ai_project_requires_heir_and_private_is_deleted(db):
    db.add_all([
        AIProject(id="p-group", owner_id="kim", name="팀 프로젝트", share_group_id="g1"),
        AIProject(id="p-shares", owner_id="kim", name="여러 그룹"),
        AIProject(id="p-mine", owner_id="kim", name="개인 프로젝트"),
    ])
    db.add(AIProjectShare(project_id="p-shares", group_id="g2"))
    db.add(AIProjectFile(project_id="p-mine", path="my/a.txt", storage_owner_id="kim", added_by="kim"))
    await db.commit()
    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["transfer_required"] == {"ai_projects.shared": 2}
    assert impact["deleted"]["ai_projects.owner_id"] == 1
    with pytest.raises(HTTPException) as e:
        await _delete(db)
    assert e.value.status_code == 409
    assert len((await db.execute(select(AIProject.id))).all()) == 3
    res = await _delete(db, transfer_to="bob")
    assert res["shared_moved"]["ai_projects_moved"] == 2 and res["shared_moved"]["ai_projects_deleted"] == 1
    db.expire_all()
    assert {(p.id, p.owner_id) for p in (await db.execute(select(AIProject))).scalars()} == {
        ("p-group", "bob"), ("p-shares", "bob")}
    assert (await db.execute(select(AIProjectFile))).first() is None


# ── #134 파일 이전 ───────────────────────────────────────


@pytest.mark.asyncio
async def test_transfer_files_moves_storage_and_repoints(db, storage):
    kim_dir = storage / "users" / "kim"
    ch_id = str(uuid.uuid4())
    db.add(Channel(id=ch_id, name="proj", type="public", created_by="admin",
                   linked_folder_owner_id="kim", linked_folder_path="my/proj"))
    db.add(FileShare(owner_id="kim", file_path="my/proj", shared_with_user_id="bob", role="edit", can_write=True))
    db.add(FileShare(owner_id="kim", file_path="my/memo.txt", shared_with_user_id="admin", role="view"))
    db.add(FileComment(owner_id="kim", file_path="my/memo.txt", author_id="bob", content="좋아요"))
    db.add(ShareLink(token="t1", file_path="my/memo.txt", display_name="memo", created_by="kim"))
    db.add(ShareLink(token="t2", file_path="my/proj", display_name="묶음", created_by="kim",
                     paths=json.dumps(["my/proj/plan.docx", "shared/team.xlsx"])))
    db.add(FileIndex(scope="kim", rel_path="memo.txt", name="memo.txt", mtime=NOW))
    await db.commit()

    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["files"]["entries"] == 2                                     # 숨김(.trash) 제외
    with pytest.raises(HTTPException) as e:
        await ux.delete_user("kim", _Req(), confirm="kim", transfer_files=True, admin=await _admin(db), db=db)
    assert e.value.status_code == 400                                        # 인수자 필요

    res = await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True,
                               admin=await _admin(db), db=db)
    folder = res["files_moved"]["folder"]
    assert folder == "my/kim 이관 파일"
    dst = storage / "users" / "admin" / "kim 이관 파일"
    assert (dst / "proj" / "plan.docx").read_text() == "plan" and (dst / "memo.txt").exists()
    assert (kim_dir / ".trash").exists() and not (kim_dir / "memo.txt").exists()
    assert (storage / ".versions" / "admin" / "kim 이관 파일" / "memo.txt" / "1").exists()

    db.expire_all()
    shares = (await db.execute(select(FileShare))).scalars().all()
    assert [(s.owner_id, s.file_path, s.shared_with_user_id) for s in shares] == [
        ("admin", f"{folder}/proj", "bob")]                                   # 인수자 본인에게 설정된 공유는 삭제
    c = (await db.execute(select(FileComment))).scalar_one()
    assert (c.owner_id, c.file_path, c.author_id) == ("admin", f"{folder}/memo.txt", "bob")
    links = {l.token: l for l in (await db.execute(select(ShareLink))).scalars()}
    assert links["t1"].created_by == "admin" and links["t1"].file_path == f"{folder}/memo.txt"
    assert json.loads(links["t2"].paths) == [f"{folder}/proj/plan.docx", "shared/team.xlsx"]
    ch = await db.get(Channel, ch_id)
    assert (ch.linked_folder_owner_id, ch.linked_folder_path) == ("admin", f"{folder}/proj")
    assert (await db.execute(select(FileIndex).where(FileIndex.scope == "kim"))).first() is None
    assert not list((storage / ".transfers").glob("*"))                      # 완료되면 이전 기록을 삭제한다


@pytest.mark.asyncio
async def test_transfer_files_keeps_mail_archive(db, storage):
    from app.mail.archive import ARCHIVE_DIRNAME

    kim_dir = storage / "users" / "kim"
    (kim_dir / ARCHIVE_DIRNAME / "ext@x").mkdir(parents=True)
    (kim_dir / ARCHIVE_DIRNAME / "ext@x" / "1.eml").write_text("secret mail")
    (storage / ".versions" / "kim" / ARCHIVE_DIRNAME).mkdir(parents=True)
    (storage / ".versions" / "kim" / ARCHIVE_DIRNAME / "v").write_text("v")
    (storage / ".versions" / "kim" / "proj" / "plan.docx").mkdir(parents=True)
    (storage / ".versions" / "kim" / "proj" / "plan.docx" / "1").write_text("v1")
    db.add(FileShare(owner_id="kim", file_path=f"my/{ARCHIVE_DIRNAME}/ext@x/1.eml", shared_with_user_id="bob"))
    db.add(FileShare(owner_id="kim", file_path="my/proj", shared_with_user_id="bob"))
    await db.commit()

    impact = await ux.user_delete_impact("kim", admin=await _admin(db), db=db)
    assert impact["files"] == {"entries": 2, "names": ["memo.txt", "proj/"], "kept": [ARCHIVE_DIRNAME]}

    res = await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True,
                               admin=await _admin(db), db=db)
    folder = res["files_moved"]["folder"]
    dst = storage / "users" / "admin" / "kim 이관 파일"
    assert (dst / "proj" / "plan.docx").exists()
    assert not (dst / ARCHIVE_DIRNAME).exists()
    assert (kim_dir / ARCHIVE_DIRNAME / "ext@x" / "1.eml").read_text() == "secret mail"
    # 옮긴 항목의 버전만 옮긴다
    assert (storage / ".versions" / "admin" / "kim 이관 파일" / "proj" / "plan.docx" / "1").exists()
    assert (storage / ".versions" / "kim" / ARCHIVE_DIRNAME / "v").exists()
    db.expire_all()
    shares = {(s.owner_id, s.file_path) for s in (await db.execute(select(FileShare))).scalars()}
    # 메일 보관 폴더의 공유는 이전하지 않는다(PostgreSQL 에서는 계정과 함께 CASCADE 로 삭제된다)
    assert ("admin", f"{folder}/proj") in shares and not any(o == "admin" and ARCHIVE_DIRNAME in p for o, p in shares)


@pytest.mark.asyncio
async def test_transfer_folder_name_avoids_existing(db, storage):
    (storage / "users" / "admin" / FOLDER).mkdir(parents=True)
    (storage / ".versions" / "admin" / f"{FOLDER} (2)").mkdir(parents=True)     # 폴더는 없고 이전 스냅샷만 남은 이름
    res = await _delete(db, transfer_to="admin", transfer_files=True)
    assert res["files_moved"]["folder"] == f"my/{FOLDER} (3)"
    assert (storage / ".versions" / "admin" / f"{FOLDER} (3)" / "memo.txt" / "1").exists()


@pytest.mark.asyncio
async def test_transfer_files_respects_heir_quota(db, monkeypatch, storage):
    from app.files import quota

    kim_dir = storage / "users" / "kim"
    (kim_dir / "big.bin").write_bytes(b"x" * 2048)

    async def one_gb(db_):
        return 1

    async def nearly_full(uid):
        return quota.GB - 1024

    monkeypatch.setattr(quota, "get_user_quota_gb", one_gb)
    monkeypatch.setattr(quota, "personal_usage", nearly_full)
    with pytest.raises(HTTPException) as e:
        await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True,
                             admin=await _admin(db), db=db)
    assert e.value.status_code == 409
    assert (kim_dir / "big.bin").exists()
    assert await db.get(User, "kim") is not None


# ── 파일 이전의 실패·중단 ────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [RuntimeError("db down"), asyncio.CancelledError()])
async def test_failure_before_commit_restores_files_and_rows(db, storage, monkeypatch, error):
    """파일을 옮긴 뒤 DB 처리가 실패하거나 요청이 취소되면 파일·공유·계정이 모두 원래대로 남는다."""
    db.add(FileShare(id="s1", owner_id="kim", file_path="my/proj", shared_with_user_id="bob", role="edit"))
    db.add(MeetingDB(id="m1", room_name="r", title="t", host_user_id="kim", share_token="t1", status="scheduled"))
    db.add(AppPassword(user_id="kim", name="phone", token_hash="h" * 64))
    await db.commit()
    before = _tree(storage)
    seen = {}

    async def boom(_db, _uid):
        seen["moved"] = (storage / "users" / "admin" / FOLDER / "memo.txt").exists()
        raise error
    from app.auth import oauth_store
    monkeypatch.setattr(oauth_store, "revoke_user_refresh_tokens", boom)
    with pytest.raises(type(error)):
        await _delete(db, transfer_to="admin", transfer_files=True)
    assert seen["moved"]                                                     # 옮긴 뒤에 실패했다
    assert _tree(storage) == before
    assert not (storage / "users" / "admin" / FOLDER).exists() and not list((storage / ".transfers").glob("*"))
    db.expire_all()
    assert await db.get(User, "kim") is not None
    s = await db.get(FileShare, "s1")
    assert (s.owner_id, s.file_path) == ("kim", "my/proj")
    assert (await db.get(MeetingDB, "m1")).host_user_id == "kim"
    assert (await db.execute(select(AppPassword.id))).first() is not None
    assert (await db.execute(select(AuditLog).where(AuditLog.action == "user.delete"))).first() is None
    assert user_transfer._active == set()


@pytest.mark.asyncio
async def test_move_failure_midway_restores_already_moved(db, storage, monkeypatch):
    before = _tree(storage)
    real, n = user_transfer.shutil.move, {"n": 0}

    def flaky(src, dst):
        n["n"] += 1
        if n["n"] == 2:
            raise OSError("disk full")
        return real(src, dst)
    monkeypatch.setattr(user_transfer.shutil, "move", flaky)
    with pytest.raises(OSError):
        await _delete(db, transfer_to="admin", transfer_files=True)
    assert _tree(storage) == before
    assert await db.get(User, "kim") is not None


@pytest.mark.asyncio
@pytest.mark.parametrize("committed", [False, True])
async def test_commit_error_is_settled_by_actual_result(db, storage, monkeypatch, committed):
    """커밋 응답을 받지 못하면 실제 결과를 확인한다 — 커밋되지 않았으면 되돌리고, 커밋되었으면 옮긴 상태를 유지한다."""
    before = _tree(storage)
    real = db.commit

    async def lost():
        if committed:
            await real()
        raise OperationalError("commit", {}, Exception("connection lost"))
    admin = await _admin(db)
    monkeypatch.setattr(db, "commit", lost)
    with pytest.raises(OperationalError):
        await ux.delete_user("kim", _Req(), confirm="kim", transfer_to="admin", transfer_files=True, admin=admin, db=db)
    monkeypatch.undo()
    db.expire_all()
    if committed:
        assert await db.get(User, "kim") is None
        assert (storage / "users" / "admin" / FOLDER / "memo.txt").read_text() == "memo"
    else:
        assert await db.get(User, "kim") is not None
        assert _tree(storage) == before
    assert not list((storage / ".transfers").glob("*"))


@pytest.mark.asyncio
async def test_interrupted_transfer_is_recovered(db, storage):
    """프로세스가 이동과 커밋 사이에 중단된 경우 — 기록이 남고, 주기 작업이 원래 위치로 되돌린다. 다시 삭제할 수 있다."""
    before = _tree(storage)
    kim, admin = await db.get(User, "kim"), await _admin(db)
    res = await user_transfer.transfer_files(db, kim, admin)
    assert await user_transfer.recover_interrupted(db) == 0                  # 진행 중인 이전은 처리하지 않는다
    with pytest.raises(HTTPException) as e:                                  # 동시 요청은 거부한다
        await _delete(db, transfer_to="admin", transfer_files=True)
    assert e.value.status_code == 409
    assert (storage / "users" / "admin" / FOLDER / "memo.txt").exists()
    await db.rollback()
    res.journal.release()                                                    # 프로세스 종료 — 잠금만 해제된다
    assert _tree(storage) != before and list((storage / ".transfers").glob("*.json"))

    assert await user_transfer.recover_interrupted(db) == 1
    assert _tree(storage) == before and not list((storage / ".transfers").glob("*"))
    done = await _delete(db, transfer_to="admin", transfer_files=True)
    assert done["files_moved"]["moved"] == 2
    assert sorted(_tree(storage).values()) == sorted(before.values())


@pytest.mark.asyncio
async def test_retry_after_interruption_restores_before_moving(db, storage):
    """주기 작업 전에 다시 삭제해도 앞선 이전을 먼저 되돌리므로 공유와 버전이 함께 이전된다."""
    db.add(FileShare(id="s1", owner_id="kim", file_path="my/memo.txt", shared_with_user_id="bob", role="view"))
    await db.commit()
    res = await user_transfer.transfer_files(db, await db.get(User, "kim"), await _admin(db))
    await db.rollback()
    res.journal.release()
    await _delete(db, transfer_to="admin", transfer_files=True)
    db.expire_all()
    s = await db.get(FileShare, "s1")
    assert (s.owner_id, s.file_path) == ("admin", f"my/{FOLDER}/memo.txt")
    assert (storage / ".versions" / "admin" / FOLDER / "memo.txt" / "1").read_text() == "v1"


@pytest.mark.asyncio
async def test_record_left_after_commit_keeps_moved_files(db, storage):
    """커밋 직후 중단되어 기록만 남은 경우 — 사용자가 없으므로 옮긴 상태를 유지한다."""
    j = user_transfer.Journal("ghost")
    (storage / "users" / "admin" / "x").mkdir(parents=True)
    (storage / "users" / "admin" / "x" / "a.txt").write_text("a")
    j.moves = [(str(storage / "users" / "ghost" / "a.txt"), str(storage / "users" / "admin" / "x" / "a.txt"))]
    j._write()
    assert await user_transfer.recover_interrupted(db) == 1
    assert (storage / "users" / "admin" / "x" / "a.txt").read_text() == "a" and not j.path.exists()


@pytest.mark.asyncio
async def test_undo_never_overwrites_new_file(db, storage):
    """중단된 사이 사용자가 같은 이름의 파일을 다시 만들었으면 덮어쓰지 않는다. 양쪽 파일이 모두 남는다."""
    res = await user_transfer.transfer_files(db, await db.get(User, "kim"), await _admin(db))
    await db.rollback()
    res.journal.release()
    (storage / "users" / "kim" / "memo.txt").write_text("new")
    await user_transfer.recover_interrupted(db)
    assert (storage / "users" / "kim" / "memo.txt").read_text() == "new"
    assert (storage / "users" / "admin" / FOLDER / "memo.txt").read_text() == "memo"
    assert (storage / "users" / "kim" / "proj" / "plan.docx").read_text() == "plan"


@pytest.mark.asyncio
async def test_default_keeps_file_folder(db, storage):
    before = _tree(storage)
    res = await _delete(db)
    assert res["files_moved"] is None and res["kept_outside_db"] and _tree(storage) == before


def test_lock_is_held_across_processes(storage):
    fcntl = pytest.importorskip("fcntl")
    a, b = user_transfer.Journal("u"), user_transfer.Journal("u")
    assert a.acquire()
    user_transfer._active.clear()          # 다른 워커에는 이 값이 없다 — 파일 잠금으로 판정한다
    assert not b.acquire()
    a.release()
    assert b.acquire()
    b.release()
    assert fcntl


# ── #109 색인 ────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purge_orphan_index_scopes(db):
    from app.files import indexer

    db.add_all([
        FileIndex(scope="ghost", rel_path="x.txt", name="x.txt", mtime=NOW),
        FileIndex(scope="kim", rel_path="y.txt", name="y.txt", mtime=NOW),
        FileIndex(scope="shared", rel_path="z.txt", name="z.txt", mtime=NOW),
    ])
    await db.commit()
    assert await indexer.purge_orphan_scopes(db) == 1
    left = sorted((await db.execute(select(FileIndex.scope))).scalars().all())
    assert left == ["kim", "shared"]


@pytest.mark.asyncio
async def test_delete_without_file_transfer_drops_index_scope(db):
    db.add(FileIndex(scope="kim", rel_path="y.txt", name="y.txt", mtime=NOW))
    await db.commit()
    await ux.delete_user("kim", _Req(), confirm="kim", admin=await _admin(db), db=db)
    assert (await db.execute(select(FileIndex))).first() is None



@pytest.mark.asyncio
async def test_reindex_purge_rereads_users(db, monkeypatch, storage):
    from app.files import indexer

    engine_factory = async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)
    monkeypatch.setattr(indexer, "async_session", engine_factory)

    async def fake_sync(s, path, scope):
        if scope == "shared":
            # 순회 중에 새 사용자가 생성되고 첫 파일이 색인되었다
            s.add(User(id="newbie", username="newbie", email="n@x", password_hash="x"))
            s.add(FileIndex(scope="newbie", rel_path="a.txt", name="a.txt", mtime=NOW))
            await s.commit()
        return {"scope": scope}

    monkeypatch.setattr(indexer, "_sync_scope", fake_sync)
    await indexer.reindex_all()
    db.expire_all()
    assert (await db.execute(select(FileIndex.scope))).scalars().all() == ["newbie"]
