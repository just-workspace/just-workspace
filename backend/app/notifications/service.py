"""Unified notification service — async SQLAlchemy CRUD."""

import asyncio
import json
import logging
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Notification, NotificationPref


logger = logging.getLogger(__name__)

# 알림 타입(컬럼 길이 20자). 순서는 프로필 '알림' 탭 매트릭스 순서.
# 생성 지점: mention(채팅 멘션) · system(캘린더 알림·시험 푸시) · task_assigned(작업 담당 배정) ·
#           meeting_invite(회의 초대 — 수락/거절 행동 버튼).
#           new_mail(메일 폴러의 새 메일 감지).
# 타입만 있음(생성 지점은 각 모듈 담당 브랜치에서 연결): thread_reply · board_must_read · file_shared · calendar_invite
NOTIFICATION_TYPES = [
    "mention", "thread_reply", "task_assigned", "meeting_invite", "calendar_invite",
    "file_shared", "new_mail", "board_must_read", "system",
]
VALID_TYPES = set(NOTIFICATION_TYPES)

ACTION_METHODS = {"GET", "POST", "PUT", "PATCH", "DELETE"}


def _clean_actions(actions: list[dict] | None) -> list[dict] | None:
    """행동 버튼 정리 — 동일 출처 API 경로(/api/...)만 허용, 최대 4개. 외부 URL 은 제거한다."""
    if not actions:
        return None
    out = []
    for a in actions[:4]:
        if not isinstance(a, dict):
            continue
        url = str(a.get("url") or "")
        method = str(a.get("method") or "POST").upper()
        if not url.startswith("/") or url.startswith("//") or method not in ACTION_METHODS:
            continue
        item = {"id": str(a.get("id") or len(out)), "label": str(a.get("label") or "")[:40],
                "method": method, "url": url[:500]}
        if isinstance(a.get("body"), dict):
            item["body"] = a["body"]
        out.append(item)
    return out or None


def _notif_to_dict(n: Notification) -> dict:
    actions = None
    if getattr(n, "actions_json", None):
        try:
            actions = json.loads(n.actions_json)
        except ValueError:
            actions = None
    return {
        "id": n.id,
        "user_id": n.user_id,
        "type": n.type,
        "title": n.title,
        "body": n.body,
        "link": n.link,
        "is_read": n.is_read,
        "created_at": n.created_at,
        "actor_id": getattr(n, "actor_id", None),
        "actor_name": getattr(n, "actor_name", None),
        "action_url": getattr(n, "action_url", None) or n.link,
        "actions": actions,
    }


# 메일 채널 기본값(설정 행이 없을 때). 사용자가 활성화한 경우에만 발송한다.
EMAIL_DEFAULT = False
# 메일 채널로 발송하지 않는 타입 — 새 메일 알림을 메일로 발송하면 그 메일이 다시 알림을 생성한다.
EMAIL_EXCLUDED_TYPES = frozenset({"new_mail"})


async def get_type_pref(db: AsyncSession, user_id: str, type: str) -> tuple[bool, bool, bool]:
    """(in_app, push, email). 저장된 행이 없으면 in_app·push 는 활성(하위 호환), email 은 EMAIL_DEFAULT."""
    row = (await db.execute(
        select(NotificationPref).where(NotificationPref.user_id == user_id, NotificationPref.type == type)
    )).scalars().first()
    if row is None:
        return True, True, EMAIL_DEFAULT
    return bool(row.in_app), bool(row.push), bool(row.email)


async def push_disabled_users(db: AsyncSession, user_ids: list[str], type: str) -> set[str]:
    """이 타입의 푸시를 해제한 사용자 집합. 행이 없으면 활성으로 본다(get_type_pref 와 동일한 규칙).

    create_notification 을 거치지 않고 직접 푸시하는 경로(채팅 스레드 답글 등)에 알림 설정을 적용한다.
    """
    if not user_ids:
        return set()
    rows = (await db.execute(
        select(NotificationPref.user_id).where(
            NotificationPref.user_id.in_(list(user_ids)),
            NotificationPref.type == type,
            NotificationPref.push == False,  # noqa: E712
        )
    )).scalars().all()
    return set(rows)


async def create_notification(
    db: AsyncSession,
    user_id: str,
    type: str,
    title: str,
    body: str | None = None,
    link: str | None = None,
    push: bool = True,
    actor_id: str | None = None,
    actor_name: str | None = None,
    action_url: str | None = None,
    actions: list[dict] | None = None,
    job: dict | None = None,
) -> dict:
    """Create a notification and return it as a dict.

    `job` — 오래 걸린 서버 작업의 완료 알림이면 해당 정보(데스크톱 앱의 "긴 작업 완료 알림").
      {kind, duration_s, ok, folder?}. 저장하지 않고 실시간 전달에만 포함한다 — 데스크톱 앱이 30초를 초과한 작업만
      열기·폴더에서 보기 버튼이 있는 알림으로 표시한다(clean_job 참고).

    `push=False` 이면 인앱(실시간·배지)만 수행하고 웹푸시는 생략한다 — 채널 알림 설정이 'none' 인 멘션.
    타입별 알림 설정(NotificationPref)을 따른다:
      - push 비활성 → 웹푸시 미전송
      - in_app 비활성 → 기록은 남기되 읽음 상태로 저장하고 실시간·배지는 전송하지 않는다(활동 수신함에는 표시된다)
      - email 활성 → 메일 대기로 표시한다(email_state). 발송은 app/notifications/email_digest.py 가 수행한다
    """
    ntype = type if type in VALID_TYPES else "system"
    try:
        in_app, push_on, email_on = await get_type_pref(db, user_id, ntype)
    except Exception:
        in_app, push_on, email_on = True, True, False
    email_state = None
    if email_on and ntype not in EMAIL_EXCLUDED_TYPES:
        # 인앱이 비활성인 타입은 읽음 상태로 저장되므로 읽음 여부와 무관하게 발송한다
        email_state = "pending" if in_app else "pending_any"
    clean = _clean_actions(actions)
    notif = Notification(
        id=str(uuid.uuid4()),
        user_id=user_id,
        type=ntype,
        # 컬럼 상한(title 255·link 500)을 초과하면 커밋이 실패하고 호출자 세션이 롤백 대기 상태로 남는다
        title=(title or "")[:255],
        body=body,
        link=(link or None) and link[:500],
        is_read=not in_app,
        actor_id=actor_id,
        actor_name=(actor_name or None) and actor_name[:255],
        action_url=action_url,
        actions_json=json.dumps(clean, ensure_ascii=False) if clean else None,
        email_state=email_state,
    )
    db.add(notif)
    await db.commit()
    await db.refresh(notif)
    d = _notif_to_dict(notif)
    meta = clean_job(job)
    await _deliver({**d, "job": meta} if meta else d, push=push and push_on, realtime=in_app)
    return d


JOB_KINDS = {"docs", "files_zip", "scheduled", "export", "other"}


def clean_job(job: dict | None) -> dict | None:
    """긴 작업 정보 정리 — 종류는 정해진 것만, 시간은 0 이상 초, 폴더는 앱 내부 가상 경로(my/·shared/)만."""
    if not isinstance(job, dict):
        return None
    try:
        dur = max(0.0, float(job.get("duration_s") or 0))
    except (TypeError, ValueError):
        dur = 0.0
    kind = str(job.get("kind") or "other")
    out: dict = {"kind": kind if kind in JOB_KINDS else "other", "duration_s": round(dur, 1),
                 "ok": bool(job.get("ok", True))}
    folder = job.get("folder")
    if isinstance(folder, str) and folder and not folder.startswith("/") and ".." not in folder.split("/") and len(folder) <= 1024:
        out["folder"] = folder
    return out


async def _deliver(d: dict, push: bool = True, realtime: bool = True) -> None:
    """생성한 알림을 실시간으로 전송하고, 해당 사용자가 어디에도 접속해 있지 않으면 웹푸시를 전송한다.

    본 함수에서 일괄 처리하므로 알림 생성 측(채팅 멘션·캘린더·파일 공유…)은 별도로 발행할 필요가 없다.
    방해 금지(app/chat/presence.py push_allowed)는 _push 내부에서 필터링된다.
    """
    from app.realtime.events import emit_to_user, is_connected

    if realtime:
        # quiet = 방해 금지(지금 켜기·일정) 중. 데스크톱 앱은 소켓이 연결되어 있어 웹푸시 대신 자체 토스트를 표시하므로
        # 동일 게이트를 따르도록 전달한다(배지·활동 수신함은 그대로). 웹 탭은 이 값을 사용하지 않는다.
        try:
            from app.notifications.dnd import push_allowed
            quiet = not await push_allowed(d["user_id"])
        except Exception:
            quiet = False
        try:
            await emit_to_user(d["user_id"], {"type": "notification", "notification": d, "quiet": quiet})
        except Exception as e:
            logger.warning("알림 실시간 전달 실패(%s): %s", d["user_id"], e)
    if not push:
        return
    try:
        if not await is_connected(d["user_id"]):
            asyncio.create_task(_push(d))
    except Exception as e:
        logger.debug("푸시 판단 실패: %s", e)


async def _push(d: dict) -> None:
    try:
        from app.notifications.dnd import push_allowed
        if not await push_allowed(d["user_id"]):
            return   # 방해 금지(지금 켜기·일정) — 인앱 알림은 이미 전달되었으며 푸시만 생략한다
        from app.push.router import send_push
        await send_push(d["user_id"], d["title"], d.get("body") or "", d.get("link") or "/")
    except Exception as e:
        logger.debug("push 실패(%s): %s", d["user_id"], e)


async def get_notifications(
    db: AsyncSession,
    user_id: str,
    unread_only: bool = False,
    limit: int = 20,
    offset: int = 0,
    types: list[str] | None = None,
) -> tuple[list[dict], int]:
    """Get notifications for a user. Returns (notifications, total). types 지정 시 해당 타입만 반환."""
    conditions = [Notification.user_id == user_id]
    if unread_only:
        conditions.append(Notification.is_read == False)  # noqa: E712
    if types:
        conditions.append(Notification.type.in_(types))

    where = and_(*conditions)

    # Total count
    count_result = await db.execute(
        select(func.count(Notification.id)).where(where)
    )
    total = count_result.scalar() or 0

    # Fetch page
    result = await db.execute(
        select(Notification)
        .where(where)
        .order_by(Notification.created_at.desc())
        .offset(offset)
        .limit(limit)
    )
    notifications = [_notif_to_dict(n) for n in result.scalars().all()]
    return notifications, total


async def get_unread_count(db: AsyncSession, user_id: str) -> int:
    """Get count of unread notifications for a user."""
    result = await db.execute(
        select(func.count(Notification.id)).where(
            Notification.user_id == user_id,
            Notification.is_read == False,  # noqa: E712
        )
    )
    return result.scalar() or 0


async def mark_as_read(
    db: AsyncSession, user_id: str, notification_id: str
) -> bool:
    """Mark a single notification as read. Returns True if found."""
    result = await db.execute(
        update(Notification)
        .where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
        )
        .values(is_read=True)
    )
    await db.commit()
    return result.rowcount > 0


async def mark_all_as_read(db: AsyncSession, user_id: str) -> int:
    """Mark all unread notifications as read. Returns count updated."""
    result = await db.execute(
        update(Notification)
        .where(
            Notification.user_id == user_id,
            Notification.is_read == False,  # noqa: E712
        )
        .values(is_read=True)
    )
    await db.commit()
    return result.rowcount


async def delete_notification(
    db: AsyncSession, user_id: str, notification_id: str
) -> bool:
    """Delete a notification. Returns True if found and deleted."""
    result = await db.execute(
        delete(Notification).where(
            Notification.id == notification_id,
            Notification.user_id == user_id,
        )
    )
    await db.commit()
    return result.rowcount > 0
