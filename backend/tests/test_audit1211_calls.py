"""통화 참가자 내보내기 — 채널 멤버 제거·회의 초대 해제·계정 정지와 삭제(2026-12-11 감사 #51).

멤버십·초대는 입장 토큰 발급 시에만 검사하므로, 이미 연결된 참가자는 권한을 잃은 뒤에도 남아 있었다.
"""

import pytest

from app.db.models import User
from tests.chat22_fixtures import db, events  # noqa: F401


@pytest.mark.asyncio
async def test_kick_user_removes_every_session_of_that_user(monkeypatch):
    from app.meetings import livekit

    prefix = livekit.identity_prefix("bob")
    assert livekit.session_identity("bob").startswith(prefix)
    parts = [{"identity": prefix + "aaaaaa"}, {"identity": prefix + "bbbbbb"},
             {"identity": livekit.identity_prefix("carol") + "cccccc"}, {"identity": "guest-1"}]
    removed = []

    async def list_participants(room):
        return parts

    async def remove_participant(room, identity):
        removed.append((room, identity))
        return True

    monkeypatch.setattr(livekit, "is_configured", lambda: True)
    monkeypatch.setattr(livekit, "list_participants", list_participants)
    monkeypatch.setattr(livekit, "remove_participant", remove_participant)
    assert await livekit.kick_user("voice-c1", "bob") == 2
    assert removed == [("voice-c1", prefix + "aaaaaa"), ("voice-c1", prefix + "bbbbbb")]

    async def list_rooms():
        return [{"name": "voice-c1", "num_participants": 4}, {"name": "gone", "num_participants": 0}]

    removed.clear()
    monkeypatch.setattr(livekit, "list_rooms", list_rooms)

    async def list_by_room(room):
        if room == "gone":
            raise RuntimeError("room does not exist")
        return parts
    monkeypatch.setattr(livekit, "list_participants", list_by_room)
    assert await livekit.kick_user_everywhere("bob") == 2
    assert {r for r, _ in removed} == {"voice-c1"}

    # 내보내기 실패는 호출한 처리(정지·멤버 제거)를 실패시키지 않는다
    async def boom(*_a):
        raise RuntimeError("connection refused")
    monkeypatch.setattr(livekit, "remove_participant", boom)
    assert await livekit.kick_user("voice-c1", "bob") == 0
    monkeypatch.setattr(livekit, "list_rooms", boom)
    assert await livekit.kick_user_everywhere("bob") == 0


def test_token_ttl_is_short_by_default():
    from app.meetings import livekit
    assert livekit.TOKEN_TTL.total_seconds() == 15 * 60
    assert livekit.GUEST_TOKEN_TTL.total_seconds() == 6 * 3600       # 손님은 재발급 경로가 없다
    assert livekit._ttl(0).total_seconds() == 300 and livekit._ttl(9999).total_seconds() == 360 * 60


@pytest.mark.asyncio
async def test_remove_member_kicks_from_channel_calls(db, events, monkeypatch):
    from app.chat import router as chat_router
    from app.chat import service
    from app.meetings import livekit

    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    kicked = []

    async def kick_user(room, uid):
        kicked.append((room, uid))
        return 1

    monkeypatch.setattr(livekit, "is_configured", lambda: True)
    monkeypatch.setattr(livekit, "kick_user", kick_user)
    alice = await db.get(User, "alice")
    await chat_router.remove_member(channel_id=ch.id, target_user_id="bob", user=alice, db=db)
    assert sorted(kicked) == sorted([(f"voice-{ch.id}", "bob"), (f"chan-{ch.id}", "bob")])


@pytest.mark.asyncio
async def test_meeting_uninvite_kicks_only_uninvited(db, monkeypatch):
    from app.db.models import MeetingDB, MeetingInvitee
    from app.meetings import livekit
    from app.meetings import router as mr

    row = MeetingDB(room_name="room-1", title="t", host_user_id="alice", share_token="tok-1", status="scheduled")
    db.add(row)
    await db.flush()
    db.add(MeetingInvitee(meeting_id=row.id, user_id="carol"))      # 초대가 유지된 사용자
    await db.commit()
    kicked = []

    async def kick_user(room, uid):
        kicked.append((room, uid))
        return 1

    monkeypatch.setattr(livekit, "is_configured", lambda: True)
    monkeypatch.setattr(livekit, "kick_user", kick_user)
    n = await mr._kick_uninvited(db, row, "room-1", [("bob", None), ("carol", None), ("alice", None), (None, "dave@x")])
    assert sorted(kicked) == [("room-1", "bob"), ("room-1", "dave")] and n == 2


@pytest.mark.asyncio
async def test_suspend_kicks_from_every_call(db, monkeypatch):
    from types import SimpleNamespace

    from app.admin import router as ar
    from app.admin import users_ext as ue
    from app.auth import sessions as sess_mod
    from app.meetings import livekit
    import app.rbi.service as rbi_service

    kicked = []

    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(livekit, "kick_user_everywhere_soon", kicked.append)
    monkeypatch.setattr(sess_mod, "revoke_user_sessions", _noop)
    monkeypatch.setattr(rbi_service, "enforce_access_quietly", _noop)
    req = SimpleNamespace(client=SimpleNamespace(host="203.0.113.1"), headers={})
    root = await db.get(User, "root")
    await ar.deactivate_user_endpoint("bob", request=req, admin=root, db=db)
    await ue.bulk_users(ue.BulkRequest(ids=["carol"], action="suspend"), req, admin=root, db=db)
    assert kicked == ["bob", "carol"]
