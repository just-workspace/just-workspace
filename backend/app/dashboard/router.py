"""Dashboard API router — aggregated summary for the dashboard page.

오늘 브리핑 줄: 인사 아래 칩(안 읽은 메일 · 나를 부른 것 · 오늘 마감(지남) · 다음 회의 ·
관리자 서비스 이상)과 관리자 운영 띠를 본 호출 1회로 표시한다. 기존 필드(unread_notifications …)는 그대로 유지한다.

- day_start/day_end: 프런트가 캘린더 시간대로 계산한 "오늘" [시작, 끝) ISO. 없으면 UTC 오늘.
- 읽지 않은 메일 수는 메일 서버(IMAP) 조회 값이므로 4초 제한·60초 캐시를 적용하며, 수신 실패 시 null(칩 숨김).
"""

import asyncio
import logging
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Depends, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.dashboard import sources
from app.dashboard.access import blocked_modules
from app.db.models import (
    Notification, Post, Message, ShareLink, TaskDB, User,
    CalendarEventDB, CalendarDB,
)
from app.db.session import get_db
from app.modules.registry import is_module_enabled

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/dashboard", tags=["dashboard"])

# "나를 부른 것" — 사용자에게 직접 전달된 요청(멘션·스레드 답글·작업 배정·회의/일정 초대). 대시보드 "나에게 온 것" 우선 범위와 동일.
PRIORITY_TYPES = ("mention", "thread_reply", "task_assigned", "meeting_invite", "calendar_invite")
# 서비스 지연 기준 기본값(관리 › 워크스페이스 › 일반 system.latency_warn_ms 미설정 시 — 관리 개요 타일과 동일한 800ms)
LATENCY_WARN_MS = 800


async def _admin_block(db: AsyncSession) -> dict:
    """관리자 운영 띠: 서비스 n/n · 이상(중단/지연) · 저장소 · 승인 대기."""
    from app.admin.settings import get_setting

    try:
        warn = int((await get_setting(db, "appcfg.system.latency_warn_ms") or "").strip() or 0) or LATENCY_WARN_MS
    except (TypeError, ValueError):
        warn = LATENCY_WARN_MS
    services = {"ok": 0, "total": 0, "issues": []}
    try:
        from app.services.health import get_cached_status

        for s in get_cached_status():
            services["total"] += 1
            if s.status == "ok":
                services["ok"] += 1
                if s.response_ms is not None and s.response_ms >= warn:
                    services["issues"].append({"name": s.name, "status": "slow", "response_ms": s.response_ms})
            elif s.status == "down":
                services["issues"].append({"name": s.name, "status": "down", "response_ms": s.response_ms})
    except Exception as e:
        logger.debug("서비스 상태 요약 실패: %s", e)
    pending = 0
    try:
        from app.admin.users_ext import _status_clause

        pending = (await db.execute(select(func.count(User.id)).where(_status_clause("pending")))).scalar() or 0
    except Exception as e:
        await db.rollback()
        logger.debug("승인 대기 수 실패: %s", e)
    storage = None
    try:
        import shutil

        from app.config import get_settings

        u = await asyncio.to_thread(shutil.disk_usage, get_settings().storage_root)
        storage = {"used": u.used, "total": u.total}
    except OSError:
        pass
    return {"services": services, "pending_users": int(pending), "storage": storage}


@router.get("/summary")
async def dashboard_summary(
    day_start: str | None = Query(None, description="오늘 시작(ISO, 캘린더 시간대 기준)"),
    day_end: str | None = Query(None, description="오늘 끝(ISO, 미포함)"),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Return an aggregated dashboard summary for the current user."""
    uid = str(user.id)
    now = datetime.now(timezone.utc)
    week_ago = now - timedelta(days=7)
    s, e = sources.parse_day_range(day_start, day_end)

    # Unread notifications
    unread_notifs = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == uid,
            Notification.is_read == False,  # noqa: E712
        )
    ) or 0
    mentions_unread = await db.scalar(
        select(func.count(Notification.id)).where(
            Notification.user_id == uid,
            Notification.is_read == False,  # noqa: E712
            Notification.type.in_(PRIORITY_TYPES),
        )
    ) or 0

    # 아래 모듈별 값은 해당 모듈이 활성화되어 있고 그룹 제한을 충족하는 경우에만 조회하여 응답에 포함한다 — 그 외에는
    # 값이 0 이 아니라 키 자체가 없다.
    blocked = await blocked_modules(db, user)

    def on(module_id: str) -> bool:
        return is_module_enabled(module_id) and module_id not in blocked

    out: dict = {"status": "ok", "unread_notifications": unread_notifs}

    # Tasks by status
    if on("tasks"):
        task_rows = (await db.execute(
            select(TaskDB.status, func.count(TaskDB.id))
            .where(TaskDB.user_id == uid)
            .group_by(TaskDB.status)
        )).all()
        tasks = {row[0]: row[1] for row in task_rows}
        due_today, overdue = await sources.task_counts(db, uid, s, e)
        out["tasks"] = {
            "todo": tasks.get("todo", 0),
            "in_progress": tasks.get("in_progress", 0),
            "done": tasks.get("done", 0),
        }
        out["tasks_due_today"] = due_today
        out["tasks_overdue"] = overdue

    # Recent posts (last 7 days)
    if on("board"):
        out["recent_posts_7d"] = await db.scalar(
            select(func.count(Post.id)).where(Post.created_at >= week_ago)
        ) or 0

    # Recent chat messages (last 7 days)
    if on("chat"):
        out["recent_messages_7d"] = await db.scalar(
            select(func.count(Message.id)).where(Message.created_at >= week_ago)
        ) or 0

    # Active share links
    active_shares = await db.scalar(
        select(func.count(ShareLink.id)).where(
            ShareLink.created_by == uid,
            # 모델에 is_active 가 없음 — 만료 전이며 다운로드 횟수를 소진하지 않은 링크를 활성으로 집계.
            or_(ShareLink.expires_at.is_(None), ShareLink.expires_at > now),
            or_(ShareLink.max_downloads.is_(None), ShareLink.download_count < ShareLink.max_downloads),
        )
    ) or 0

    if on("files"):
        out["active_share_links"] = active_shares

    # Upcoming events (next 7 days)
    if on("calendar"):
        next_week = now + timedelta(days=7)
        my_calendars = (await db.execute(
            select(CalendarDB.id).where(CalendarDB.user_id == uid)
        )).scalars().all()
        upcoming_events = 0
        if my_calendars:
            upcoming_events = await db.scalar(
                select(func.count(CalendarEventDB.id)).where(
                    CalendarEventDB.calendar_id.in_(my_calendars),
                    CalendarEventDB.start >= now,
                    CalendarEventDB.start <= next_week,
                )
            ) or 0
        events = await sources.today_events(db, uid, s, e)
        out["upcoming_events_7d"] = upcoming_events
        out["today_events"] = len(events)
        out["next_meeting"] = sources.next_meeting(events, now)

    # ── 오늘 브리핑 줄 ──
    if on("mail"):
        out["mail_unread"] = await sources.mail_unread(db, user)
    out["mentions_unread"] = int(mentions_unread)
    out["admin"] = await _admin_block(db) if getattr(user, "is_admin", False) else None
    return out
