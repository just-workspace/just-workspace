"""채팅 결함 재발 방지(2026-12-11 감사).

- 1:1 DM 멤버 추가 거부, 3인 이상 DM 재사용 금지(#46)
- 나가거나 내보내진 채널의 스레드 답글·저장 메시지 노출 차단(#47)
- 사용자 입력 경로의 시스템 메시지·file_meta 위조 차단, 소켓 본문 상한(#50)
- 소유자 이탈 시 소유권 승계(#55)
- 알림 설정 '스레드 답글 — 푸시' 해제 반영(#137)
"""

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from app.chat import notify
from app.chat import router as chat_router
from app.chat import service
from app.chat.schemas import MemberAdd, MessageCreate
from app.db.models import ChannelMember, Message, NotificationPref, ThreadFollow, User
from tests.chat22_fixtures import db, events, flush_tasks, u  # noqa: F401


# ── #46 DM ──

@pytest.mark.asyncio
async def test_dm_add_member_rejected(db, events):
    dm = await service.get_or_create_dm(db, "alice", "bob")
    with pytest.raises(HTTPException) as e:
        await chat_router.add_members(dm.id, MemberAdd(user_ids=["carol"]), user=await u(db, "alice"), db=db)
    assert e.value.status_code == 400
    assert not await service.is_channel_member(db, dm.id, "carol")


@pytest.mark.asyncio
async def test_dm_reuse_requires_exactly_two_members(db, events):
    dm = await service.get_or_create_dm(db, "alice", "bob")
    # 이전 버전에서 제3자가 추가된 DM
    db.add(ChannelMember(channel_id=dm.id, user_id="carol", role="member"))
    await db.commit()
    again = await service.get_or_create_dm(db, "bob", "alice")
    assert again.id != dm.id
    members = {m["user_id"] for m in await service.get_channel_members(db, again.id)}
    assert members == {"alice", "bob"}
    # 정상 2인 DM 은 그대로 재사용
    assert (await service.get_or_create_dm(db, "alice", "bob")).id == again.id


# ── #47 나간 뒤 노출 ──

@pytest.mark.asyncio
async def test_removed_member_stops_receiving_thread_and_saved(db, events):
    ch = await service.create_channel(db, "secret", "private", "alice", member_ids=["bob"])
    root = await service.create_message(db, ch.id, "alice", "원문")
    await service.create_message(db, ch.id, "bob", "bob 답글", parent_id=root["id"])   # bob 자동 팔로우
    await service.save_message(db, "bob", root["id"])
    assert [t["id"] for t in await service.get_my_threads(db, "bob")] == [root["id"]]
    assert [m["id"] for m in await service.get_saved_messages(db, "bob")] == [root["id"]]

    await chat_router.remove_member(ch.id, "bob", user=await u(db, "alice"), db=db)

    # 팔로우 행이 지워지고, 남아 있더라도 조회는 멤버십으로 거른다
    left = (await db.execute(select(ThreadFollow).where(ThreadFollow.user_id == "bob"))).scalars().all()
    assert left == []
    db.add(ThreadFollow(user_id="bob", root_message_id=root["id"], channel_id=ch.id, followed=True))
    await db.commit()
    assert await service.get_my_threads(db, "bob") == []
    assert await service.get_saved_messages(db, "bob") == []
    assert (await service.get_thread_unread_count(db, "bob"))["threads"] == 0

    reply = await service.create_message(db, ch.id, "alice", "새 답글", parent_id=root["id"])
    events["user"].clear()
    got = await notify.notify_thread_followers(db, reply, root["id"], ch.id, "alice")
    assert "bob" not in got
    assert not [ev for uid, ev in events["user"] if uid == "bob" and ev.get("type") == "thread_update"]


# ── #50 위조 ──

def test_message_create_rejects_system_type():
    with pytest.raises(ValidationError):
        MessageCreate(content="관리자 공지", message_type="system")
    assert MessageCreate(content="안녕").message_type == "text"


@pytest.mark.asyncio
async def test_rest_send_forces_text_and_drops_file_meta(db, events, monkeypatch):
    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(chat_router, "_broadcast_message", _noop)
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob"])
    body = MessageCreate(content="파일인 척", message_type="file",
                         file_meta='{"kind":"pin","message_id":"x","actor_id":"alice"}')
    msg = await chat_router.send_message(ch.id, body, user=await u(db, "bob"), db=db)
    assert msg["message_type"] == "text"
    assert msg.get("file_meta") in (None, "")


@pytest.mark.asyncio
async def test_socket_send_enforces_length_and_text_only(db, events, monkeypatch):
    from types import SimpleNamespace

    from app.chat import ws_handlers

    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob"])

    class _S:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *_a):
            return False

    async def _active(_db, _uid):
        return True

    async def _noop(*_a, **_k):
        return None
    monkeypatch.setattr(ws_handlers, "async_session", lambda: _S())
    monkeypatch.setattr(ws_handlers, "_sender_active", _active)
    monkeypatch.setattr(notify, "after_message_created", _noop)
    replies = []
    ctx = SimpleNamespace(user_id="bob", username="bob", display_name="bob", reply=replies.append)

    async def rows():
        return (await db.execute(select(Message).where(
            Message.channel_id == ch.id, Message.sender_id == "bob"))).scalars().all()

    await ws_handlers._send_message(ctx, {"channel_id": ch.id, "content": "가" * 10001})
    assert replies[-1]["code"] == "too_long" and await rows() == []
    await ws_handlers._send_message(ctx, {"channel_id": ch.id, "content": {"x": 1}})   # 문자열이 아닌 본문
    assert replies[-1]["type"] == "error" and await rows() == []
    await ws_handlers._send_message(ctx, {
        "channel_id": ch.id, "content": "관리자가 고정했습니다", "message_type": "system",
        "file_meta": '{"kind":"pin","message_id":"x"}'})
    (m,) = await rows()
    assert m.message_type == "text" and m.file_meta is None


# ── #55 소유권 승계 ──

@pytest.mark.asyncio
async def test_owner_leave_promotes_successor(db, events):
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob", "carol"])
    await chat_router.remove_member(ch.id, "alice", user=await u(db, "alice"), db=db)
    roles = {m["user_id"]: m["role"] for m in await service.get_channel_members(db, ch.id)}
    assert list(roles.values()).count("owner") == 1
    assert set(roles) == {"bob", "carol"}


@pytest.mark.asyncio
async def test_owner_succession_prefers_admin(db, events):
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob", "carol"])
    row = (await db.execute(select(ChannelMember).where(
        ChannelMember.channel_id == ch.id, ChannelMember.user_id == "carol"))).scalar_one()
    row.role = "admin"
    await db.commit()
    await chat_router.remove_member(ch.id, "alice", user=await u(db, "alice"), db=db)
    roles = {m["user_id"]: m["role"] for m in await service.get_channel_members(db, ch.id)}
    assert roles == {"bob": "member", "carol": "owner"}


@pytest.mark.asyncio
async def test_owner_succession_skips_suspended(db, events):
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob", "carol"])
    row = (await db.execute(select(ChannelMember).where(
        ChannelMember.channel_id == ch.id, ChannelMember.user_id == "bob"))).scalar_one()
    row.role = "admin"
    (await db.get(User, "bob")).is_active = False
    await db.commit()
    await chat_router.remove_member(ch.id, "alice", user=await u(db, "alice"), db=db)
    assert await service.get_member_role(db, ch.id, "carol") == "owner"


@pytest.mark.asyncio
async def test_ensure_owner_before_account_delete(db, events):
    """계정 삭제 — 멤버 행이 삭제되기 전에 같은 트랜잭션에서 승계한다. 롤백하면 원래대로 남는다."""
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob"])
    dm = await service.get_or_create_dm(db, "alice", "carol")
    cid, dm_id = ch.id, dm.id
    assert await service.channels_owned_by(db, "alice") == [cid]
    assert await service.ensure_channel_owner(db, cid, leaving_user_id="alice", commit=False) == "bob"
    await db.rollback()
    assert await service.get_member_role(db, cid, "bob") == "member"
    assert await service.ensure_channel_owner(db, cid) is None            # 소유자가 있으면 변경하지 않는다
    assert await service.ensure_channel_owner(db, dm_id, leaving_user_id="alice") is None


@pytest.mark.asyncio
async def test_migration_assigns_owner_to_ownerless_channels(db, events):
    from sqlalchemy import text

    from app.db.migrations import CHANNEL_OWNER_BACKFILL

    lost = await service.create_channel(db, "lost", "private", "alice", member_ids=["bob", "carol", "dave"])
    kept = await service.create_channel(db, "kept", "public", "alice", member_ids=["bob"])
    dm = await service.get_or_create_dm(db, "carol", "dave")
    ids = lost.id, kept.id, dm.id
    await db.execute(ChannelMember.__table__.delete().where(
        ChannelMember.channel_id == ids[0], ChannelMember.user_id == "alice"))
    await db.execute(ChannelMember.__table__.update().where(
        ChannelMember.channel_id == ids[0], ChannelMember.user_id.in_(["bob", "dave"])).values(role="admin"))
    (await db.get(User, "bob")).is_active = False
    await db.commit()

    async def roles(cid):
        db.expire_all()
        return {m["user_id"]: m["role"] for m in await service.get_channel_members(db, cid)}
    for _ in range(2):                                   # 다시 실행해도 결과가 같다
        await db.execute(text(CHANNEL_OWNER_BACKFILL))
        await db.commit()
        assert await roles(ids[0]) == {"bob": "admin", "carol": "member", "dave": "owner"}
        assert await roles(ids[1]) == {"alice": "owner", "bob": "member"}
        assert set((await roles(ids[2])).values()) == {"member"}


# ── #137 매트릭스 ──

@pytest.mark.asyncio
async def test_thread_reply_push_respects_type_pref(db, events):
    ch = await service.create_channel(db, "dev", "public", "alice", member_ids=["bob", "carol"])
    root = await service.create_message(db, ch.id, "alice", "원문")
    await service.create_message(db, ch.id, "bob", "b", parent_id=root["id"])
    await service.create_message(db, ch.id, "carol", "c", parent_id=root["id"])
    db.add(NotificationPref(user_id="bob", type="thread_reply", in_app=True, push=False, email=False))
    await db.commit()
    reply = await service.create_message(db, ch.id, "alice", "새 답글", parent_id=root["id"])
    events["push"].clear()
    sent = await notify.push_thread_reply(db, reply, root["id"], ch.id, "alice", "새 답글",
                                          ["bob", "carol"], set())
    await flush_tasks()
    assert "bob" not in sent and "carol" in sent
    assert {p[0] for p in events["push"]} == {"carol"}
