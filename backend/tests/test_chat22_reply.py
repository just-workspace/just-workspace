"""chat22 — 인라인 답장(reply_to 4상태·reply_ping 알림)·@silent·원문 점프(around)·has_more_after."""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.chat import router as chat_router
from app.chat import service
from app.chat.schemas import MessageCreate
from app.db.models import ChatMention, Message, Notification
from tests.chat22_fixtures import db, events, flush_tasks, u  # noqa: F401


async def _post(db, cid, uid, content, **kw):
    out = await chat_router.send_message(channel_id=cid, body=MessageCreate(content=content, **kw),
                                         user=await u(db, uid), db=db)
    await flush_tasks()
    return out


async def _list(db, cid, uid, **kw):
    args = dict(before=None, after=None, before_seq=None, after_seq=None, around=None, limit=50)
    args.update(kw)
    return await chat_router.list_messages(channel_id=cid, user=await u(db, uid), db=db, **args)


@pytest.mark.asyncio
async def test_reply_summary_and_ping(db, events):
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob", "carol"])
    root = await _post(db, ch.id, "alice", "배포 일정 공유합니다 " + "가" * 300)
    r = await _post(db, ch.id, "bob", "확인했어요", reply_to_id=root["id"])
    assert r["reply_to_id"] == root["id"] and r["reply_ping"] is True and r["silent"] is False
    rt = r["reply_to"]
    assert rt["state"] == "ok" and rt["sender"]["id"] == "alice"
    assert len(rt["content"]) == 200 and rt["has_attachment"] is False and rt["attachment_kind"] is None
    # 원문 작성자에게 멘션 행 + 알림
    m = (await db.execute(select(ChatMention).where(ChatMention.user_id == "alice"))).scalars().all()
    assert [x.message_id for x in m] == [r["id"]]
    n = (await db.execute(select(Notification).where(Notification.user_id == "alice"))).scalars().all()
    assert len(n) == 1 and "답장" in n[0].title
    # 목록에서도 동일한 요약(일괄 조회)
    page = await _list(db, ch.id, "carol")
    by_id = {x["id"]: x for x in page["messages"]}
    assert by_id[r["id"]]["reply_to"]["state"] == "ok"
    assert by_id[root["id"]]["reply_to"] is None
    assert page["has_more_after"] is False


@pytest.mark.asyncio
async def test_reply_ping_off_self_and_silent(db, events):
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    root = await _post(db, ch.id, "alice", "질문")
    await _post(db, ch.id, "bob", "답(알림 끔)", reply_to_id=root["id"], reply_ping=False)
    await _post(db, ch.id, "alice", "내 글에 답", reply_to_id=root["id"])
    assert (await db.execute(select(ChatMention))).scalars().all() == []
    # @silent 머리말 — 제거 후 silent 처리. 멘션 행(배지)은 유지되고 알림·푸시는 없음
    s = await _post(db, ch.id, "bob", "@silent 조용히 @alice", reply_to_id=root["id"])
    assert s["silent"] is True and s["content"] == "조용히 @alice"
    rows = (await db.execute(select(ChatMention).where(ChatMention.user_id == "alice"))).scalars().all()
    assert len(rows) == 1
    assert (await db.execute(select(Notification))).scalars().all() == []
    assert events["push"] == []
    # 배지 갱신 이벤트는 발송됨
    assert any(ev.get("type") == "mention_count" for uid, ev in events["user"] if uid == "alice")


@pytest.mark.asyncio
async def test_reply_validation(db, events):
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    other = await service.create_channel(db, "other", "public", "alice", member_ids=["bob"])
    x = await _post(db, other.id, "alice", "다른 채널")
    with pytest.raises(HTTPException) as e:
        await _post(db, ch.id, "bob", "답", reply_to_id=x["id"])
    assert e.value.status_code == 400 and e.value.detail["code"] == "reply_not_found"
    root = await _post(db, ch.id, "alice", "루트")
    t = await _post(db, ch.id, "bob", "스레드 답글", parent_id=root["id"])
    with pytest.raises(HTTPException) as e:
        await _post(db, ch.id, "alice", "메인에서 스레드 글에 답", reply_to_id=t["id"])
    assert e.value.detail["code"] == "reply_other_thread"
    ok = await _post(db, ch.id, "alice", "스레드 안에서 답", parent_id=root["id"], reply_to_id=t["id"])
    assert ok["reply_to"]["state"] == "ok"
    with pytest.raises(HTTPException):
        await _post(db, ch.id, "bob", "@silent ")


@pytest.mark.asyncio
async def test_reply_states_deleted_unavailable(db, events):
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    a = await _post(db, ch.id, "alice", "곧 지움")
    r1 = await _post(db, ch.id, "bob", "답1", reply_to_id=a["id"])
    await service.soft_delete_message(db, a["id"])
    r2 = await _post(db, ch.id, "bob", "답2")
    m2 = await db.get(Message, r2["id"])
    m2.reply_to_id = "no-such-message"
    await db.commit()
    page = await _list(db, ch.id, "bob")
    by_id = {x["id"]: x for x in page["messages"]}
    assert by_id[r1["id"]]["reply_to"]["state"] == "deleted"
    assert by_id[r1["id"]]["reply_to"]["sender"] is None
    assert by_id[r2["id"]]["reply_to"]["state"] == "unavailable"


@pytest.mark.asyncio
async def test_around_jump_and_thread_target(db, events):
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    ids = [(await _post(db, ch.id, "alice", f"m{i}"))["id"] for i in range(30)]
    res = await _list(db, ch.id, "bob", around=ids[10], limit=10)
    got = [m["content"] for m in res["messages"]]
    assert "m10" in got and len(got) == 10
    assert got.index("m10") == 5            # 위 반 · 아래 반(원문 포함)
    assert res["has_more"] is True and res["has_more_after"] is True
    # 스레드 내 답글이면 메인에는 없음 → thread_root_id
    t = await _post(db, ch.id, "bob", "스레드", parent_id=ids[0])
    res = await _list(db, ch.id, "bob", around=t["id"], limit=10)
    assert res["messages"] == [] and res["thread_root_id"] == ids[0]
    with pytest.raises(HTTPException) as e:
        await _list(db, ch.id, "bob", around="nope", limit=10)
    assert e.value.status_code == 404
    # 위쪽 페이지(before) 를 조회하면 최근 쪽에 추가 항목이 존재
    page = await _list(db, ch.id, "bob", before=ids[20], limit=5)
    assert page["has_more_after"] is True


@pytest.mark.asyncio
async def test_ws_path_uses_same_rules(db, events, monkeypatch):
    """WS send_message 도 동일한 검사·필드 — create_message 에 reply_to_id·flags 가 전달되는지 확인(직접 호출)."""
    from app.chat import msg22
    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob"])
    root = await _post(db, ch.id, "alice", "루트")
    content, silent = msg22.split_silent("@silent 안녕")
    await msg22.validate_reply(db, ch.id, None, root["id"])
    msg = await service.create_message(db, ch.id, "bob", content, reply_to_id=root["id"],
                                       flags=msg22.make_flags(silent=silent, reply_ping=True))
    assert msg["silent"] is True and msg["reply_ping"] is True and msg["reply_to"]["state"] == "ok"


# ── 보안 감사 1213 (SEC-02·SEC-11·SEC-13) — 코어 같은 파일의 시험을 배포판 구조(ws_handlers)에 맞춰 옮겼다 ──


async def test_thread_requires_live_parent_and_normalizes_reply(db, events):
    """SEC-02 — 다른 채널(비공개·DM) 스레드에 답글을 끼워 넣지 못한다. 답글의 답글은 루트로 정규화한다."""
    ch = await service.create_channel(db, "one", "public", "alice")
    other = await service.create_channel(db, "two", "private", "bob")
    root = await _post(db, ch.id, "alice", "root")
    for parent in (root["id"], "missing"):
        with pytest.raises(HTTPException) as err:
            await _post(db, other.id, "bob", "reply", parent_id=parent)
        assert err.value.detail["code"] == "parent_not_found"
    reply = await _post(db, ch.id, "alice", "first", parent_id=root["id"])
    second = await _post(db, ch.id, "alice", "second", parent_id=reply["id"])
    assert second["parent_id"] == root["id"]
    (await db.get(Message, root["id"])).is_deleted = True
    await db.commit()
    with pytest.raises(HTTPException) as err:
        await _post(db, ch.id, "alice", "late", parent_id=reply["id"])
    assert err.value.detail["code"] == "parent_not_found"


async def test_ws_send_rejects_cross_channel_parent(db, events, monkeypatch):
    """SEC-02 — 소켓 전송 경로도 같은 규칙(create_message 가 검사)."""
    from types import SimpleNamespace
    from app.chat import ws_handlers

    ch = await service.create_channel(db, "one", "public", "alice")
    other = await service.create_channel(db, "two", "private", "bob")
    root = await _post(db, ch.id, "alice", "root")

    class _S:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(ws_handlers, "async_session", lambda: _S())
    replies = []
    ctx = SimpleNamespace(user_id="bob", username="bob", display_name="bob", reply=replies.append)
    await ws_handlers._send_message(ctx, {"channel_id": other.id, "content": "x", "parent_id": root["id"]})
    assert replies and replies[0]["code"] == "parent_not_found"
    assert [m["content"] for m in await service.get_thread_messages(db, root["id"])] == []


async def test_cross_channel_rows_are_ignored_then_cleaned(db, events):
    """SEC-02 — 이미 잘못 연결된 행은 조회에서 빠지고, 스키마 단계 6 이 정리한다(반복 실행 무해)."""
    from sqlalchemy import text
    from app.db.models import ThreadFollow
    from app.db.migrations import THREAD_CHANNEL_CLEANUP

    ch = await service.create_channel(db, "one", "public", "alice")
    other = await service.create_channel(db, "two", "private", "bob")
    root = await _post(db, ch.id, "alice", "root")
    await _post(db, ch.id, "alice", "valid", parent_id=root["id"])
    wrong = await _post(db, other.id, "bob", "other")
    msg = await db.get(Message, wrong["id"])
    msg.parent_id = root["id"]
    db.add(ThreadFollow(user_id="bob", root_message_id=root["id"], channel_id=other.id, followed=True))
    await db.commit()
    assert list(await service.get_thread_followers_unread(db, root["id"])) == ["alice"]
    assert (await service.get_my_threads(db, "alice"))[0]["last_reply"]["content"] == "valid"
    assert [m["content"] for m in await service.get_thread_messages(db, root["id"])] == ["valid"]
    for _ in range(2):
        for sql in THREAD_CHANNEL_CLEANUP:
            await db.execute(text(sql))
    await db.refresh(msg)
    assert msg.is_deleted and msg.parent_id is None
    assert (await db.execute(select(ThreadFollow.user_id))).scalars().all() == ["alice"]


@pytest.mark.parametrize("mode", ["legacy", "shadow", "enforce"])
@pytest.mark.parametrize("action", ["message.edit", "message.delete", "preview.dismiss"])
async def test_sender_needs_membership(db, events, monkeypatch, mode, action):
    """SEC-11 — 채널에서 나간(내보내진) 사람은 남은 본인 글을 고치거나 지우지 못한다."""
    from app.chat import permissions as perms
    from app.db.models import ChannelMember
    from sqlalchemy import delete

    monkeypatch.setattr(perms, "engine_mode", lambda: mode)
    ch = await service.create_channel(db, "one", "private", "alice", member_ids=["bob"])
    result = await _post(db, ch.id, "bob", "text")
    msg = await db.get(Message, result["id"])
    bob = await u(db, "bob")
    assert await perms.allowed(db, bob, action, ch, message=msg)
    await db.execute(delete(ChannelMember).where(ChannelMember.user_id == "bob"))
    await db.commit()
    assert not await perms.allowed(db, bob, action, ch, message=msg)
    assert not perms._new_decision(perms.ACTIONS[action], 0, member_role="member",
                                   is_sender=True, is_creator=False)


@pytest.mark.parametrize("mode", ["legacy", "shadow", "enforce"])
async def test_manager_can_still_delete_after_sender_rule(db, events, monkeypatch, mode):
    """본인 글 규칙을 좁혀도 관리 권한으로 지우는 길은 그대로 — 정책 켠 소유자·관리자 특권."""
    from app.chat import permissions as perms
    from app.chat import policy as chat_policy
    from app.db.models import ChannelMember
    from sqlalchemy import delete

    monkeypatch.setattr(perms, "engine_mode", lambda: mode)
    real = chat_policy.get_policy

    async def _pol(db_):
        p = dict(await real(db_))
        p["owner_manage_messages"] = True
        return p
    monkeypatch.setattr(chat_policy, "get_policy", _pol)
    ch = await service.create_channel(db, "one", "private", "alice", member_ids=["bob"])
    result = await _post(db, ch.id, "bob", "text")
    msg = await db.get(Message, result["id"])
    alice = await u(db, "alice")
    assert await perms.allowed(db, alice, "message.delete", ch, message=msg)
    # 글쓴이가 나간 뒤에도 소유자는 그 글을 지울 수 있다
    await db.execute(delete(ChannelMember).where(ChannelMember.user_id == "bob"))
    await db.commit()
    assert await perms.allowed(db, alice, "message.delete", ch, message=msg)
    # 나간 글쓴이 본인은 못 지운다
    assert not await perms.allowed(db, await u(db, "bob"), "message.delete", ch, message=msg)


async def test_ws_activity_only_published_for_current_members(db, events, monkeypatch):
    """SEC-13 — 멤버가 아닌 사람의 입력 중·읽음 프레임은 채널에 퍼지지 않는다."""
    from unittest.mock import AsyncMock
    from app.chat import ws_handlers as ws
    from app.realtime import events as realtime

    ch = await service.create_channel(db, "one", "private", "alice", member_ids=["bob"])
    msg = await _post(db, ch.id, "alice", "text")
    typing, read = AsyncMock(), AsyncMock()
    monkeypatch.setattr(ws.manager, "publish_typing", typing)
    monkeypatch.setattr(ws.manager, "publish_to_channel", read)
    monkeypatch.setattr(realtime, "emit_to_user", AsyncMock())
    # 입력 중은 DB 대신 연결의 구독 채널 집합으로 본다 — carol 은 구독 채널이 아니다(내보내진 뒤 갱신된 상태)
    monkeypatch.setattr(ws.manager, "user_channels", {"bob": {ch.id}, "carol": set()})
    for uid in ("carol", "bob"):
        for kind in ("typing", "mark_read", "mark_read"):
            await ws._channel_activity(db, uid, uid, ch.id, kind, {"message_id": msg["id"]})
    for publish in (typing, read):
        publish.assert_awaited_once()
        assert publish.await_args.args[1]["user_id"] == "bob"


async def test_ws_typing_uses_subscription_set_without_db(monkeypatch):
    """입력 중 판정은 DB 를 열지 않는다 — 연결의 구독 채널 집합만 본다."""
    from unittest.mock import AsyncMock
    from app.chat import ws_handlers as ws

    typing = AsyncMock()
    monkeypatch.setattr(ws.manager, "publish_typing", typing)
    monkeypatch.setattr(ws.manager, "user_channels", {"bob": {"c1"}})
    monkeypatch.setattr(ws, "async_session", None)   # DB 를 열면 실패한다
    await ws._publish_typing("bob", "bob", "c2")
    await ws._publish_typing("eve", "eve", "c1")
    typing.assert_not_awaited()
    await ws._publish_typing("bob", "bob", "c1")
    typing.assert_awaited_once()
    assert typing.await_args.args[0] == "c1"
