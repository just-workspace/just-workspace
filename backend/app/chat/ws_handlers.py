"""채팅이 실시간 소켓으로 수신하는 프레임 처리 — 메시지 전송·반응·타이핑·읽음.

소켓 자체(연결·인증·전달)는 코어(app/realtime/socket.py)에 있으며, 본 모듈의 처리기는 채팅
구역이 설치된 경우에만 등록된다(app/zones.py 의 `SOCKET_HANDLERS`).
"""

from app.chat import service
from app.db.models import User
from app.db.session import async_session
from app.realtime.socket import SocketContext, manager


async def _sender_active(db, user_id: str) -> bool:
    """전송·반응 직전 확인 — 정지된 계정은 소켓 회수(app/realtime/ws_guard.py)를 기다리지 않고 차단한다."""
    from sqlalchemy import select
    return bool(await db.scalar(select(User.is_active).where(User.id == user_id)))


async def _send_message(ctx: SocketContext, data: dict) -> None:
    channel_id = data.get("channel_id")
    content = data.get("content", "")
    content = content.strip() if isinstance(content, str) else ""
    parent_id = data.get("parent_id")
    also_to_channel = bool(data.get("also_to_channel", False))   # 답글을 채널에도 표시
    # chat22 — 인라인 답장·답장 대상 알림(기본 활성)·@silent(본문 선두 "@silent " 도 동일)
    reply_to_id = data.get("reply_to_id") or None
    reply_ping = data.get("reply_ping", True) is not False
    from app.chat import msg22
    content, silent_prefix = msg22.split_silent(content)
    silent = bool(data.get("silent", False)) or silent_prefix

    if not channel_id or not content:
        ctx.reply({"type": "error", "detail": "Missing channel_id or content"})
        return
    from app.chat.schemas import MESSAGE_MAX_LEN
    if len(content) > MESSAGE_MAX_LEN:
        ctx.reply({"type": "error", "detail": f"메시지는 {MESSAGE_MAX_LEN}자를 초과할 수 없습니다", "code": "too_long"})
        return

    async with async_session() as db:
        if not await _sender_active(db, ctx.user_id):
            ctx.reply({"type": "error", "detail": "Unauthorized", "code": "unauthorized"})
            return
        from app.chat import permissions as perms
        action = "message.reply" if parent_id else "message.send"
        if not await perms.allowed(db, perms.system_user(ctx.user_id), action, channel_id):
            ctx.reply({"type": "error", "detail": "Not a member"})
            return
        try:
            msg = await service.create_message(
                db, channel_id, ctx.user_id, content,
                message_type="text", file_meta=None,   # REST 와 동일 — 프레임의 값은 무시한다
                parent_id=parent_id, thread_broadcast=also_to_channel,
                reply_to_id=reply_to_id,
                flags=msg22.make_flags(silent=silent, reply_ping=bool(reply_to_id and reply_ping)),
            )
        except msg22.ReplyError as e:
            ctx.reply({"type": "error", "detail": e.message, "code": e.code})
            return
        # 실시간 전달·멘션 알림·DM 푸시 — REST 경로와 동일한 함수(app/chat/notify.py)
        from app.chat.notify import after_message_created
        await after_message_created(db, msg, channel_id, ctx.user_id, content)


async def _toggle_reaction(ctx: SocketContext, data: dict) -> None:
    message_id = data.get("message_id")
    emoji = data.get("emoji", "").strip()
    if not message_id or not emoji or len(emoji) > 64:
        ctx.reply({"type": "error", "detail": "Missing message_id or emoji"})
        return

    async with async_session() as db:
        if not await _sender_active(db, ctx.user_id):
            ctx.reply({"type": "error", "detail": "Unauthorized", "code": "unauthorized"})
            return
        from app.db.models import Message as MsgModel
        msg_obj = await db.get(MsgModel, message_id)
        if not msg_obj:
            ctx.reply({"type": "error", "detail": "Message not found"})
            return
        from app.chat import permissions as perms
        if not await perms.allowed(db, perms.system_user(ctx.user_id), "reaction.add",
                                   msg_obj.channel_id, message=msg_obj):
            ctx.reply({"type": "error", "detail": "Not a member"})
            return
        from app.chat.emoji22 import check_reaction_emoji
        if not await check_reaction_emoji(db, emoji):
            ctx.reply({"type": "error", "detail": "Unknown custom emoji", "code": "emoji_not_found"})
            return
        result = await service.toggle_reaction(db, message_id, ctx.user_id, emoji)

    await manager.publish_to_channel(msg_obj.channel_id, {
        "type": "reaction_update",
        "message_id": message_id,
        "reactions": result["reactions"],
    })


def _typing_allowed(user_id: str, channel_id: str) -> bool:
    """입력 중 표시는 자주 오므로 DB 대신 이 연결이 구독 중인 채널 집합으로 본다.

    이 집합은 멤버십이 바뀌면 refresh_channels 로 다시 읽히고(내보내기·탈퇴 포함), 채널 이벤트를 받는
    기준과 같다 — 받을 수 없는 채널에는 입력 중도 넣을 수 없다."""
    return channel_id in manager.user_channels.get(user_id, ())


async def _publish_typing(user_id: str, username: str, channel_id: str) -> None:
    if not _typing_allowed(user_id, channel_id):
        return
    await manager.publish_typing(channel_id, {
        "type": "typing", "channel_id": channel_id, "user_id": user_id, "username": username,
    })


async def _channel_activity(db, user_id, username, channel_id, msg_type, data):
    """입력 중·읽음 프레임 — 지금 채널 멤버이고 볼 수 있을 때만 채널에 알린다."""
    from app.chat import permissions as perms

    if msg_type == "typing":
        await _publish_typing(user_id, username, channel_id)
        return
    role = await service.get_member_role(db, channel_id, user_id)
    if role is None or not await perms.allowed(db, perms.system_user(user_id), "channel.view", channel_id,
                                               member_role=role):
        return
    message_id = data.get("message_id")
    if not isinstance(message_id, str) or not message_id:
        return
    # 포인터가 실제로 올라간 경우만 알린다(멤버가 아니거나 이미 읽은 위치면 None)
    seq = await service.mark_read(db, channel_id, user_id, message_id)
    if seq is None:
        return
    u = await db.get(User, user_id)
    await manager.publish_to_channel(channel_id, {
        "type": "message_read", "channel_id": channel_id, "user_id": user_id,
        "username": username, "avatar_url": u.avatar_url if u else None, "message_id": message_id, "seq": seq,
    })
    # 본인의 다른 기기·탭의 배지도 함께 해제한다(읽음은 계정 단위)
    from app.realtime.events import emit_to_user
    await emit_to_user(user_id, {"type": "channel_read", "channel_id": channel_id, "seq": seq})


async def _typing(ctx: SocketContext, data: dict) -> None:
    channel_id = data.get("channel_id")
    if isinstance(channel_id, str) and channel_id:
        await _publish_typing(ctx.user_id, ctx.display_name or ctx.username, channel_id)


async def _mark_read(ctx: SocketContext, data: dict) -> None:
    channel_id = data.get("channel_id")
    if isinstance(channel_id, str) and channel_id:
        async with async_session() as db:
            await _channel_activity(db, ctx.user_id, ctx.display_name or ctx.username, channel_id, "mark_read", data)


# 프레임 종류(type) → 처리기
HANDLERS = {
    "send_message": _send_message,
    "toggle_reaction": _toggle_reaction,
    "typing": _typing,
    "mark_read": _mark_read,
}
