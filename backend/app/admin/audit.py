"""Audit log helpers — record and query admin actions."""

import json
import uuid
from datetime import datetime, timezone

from sqlalchemy import and_, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import AuditLog, User


def stage_action(
    db: AsyncSession,
    actor_id: str | None,
    action: str,
    resource_type: str | None = None,
    resource_id: str | None = None,
    details: dict | None = None,
    ip: str | None = None,
) -> AuditLog:
    """감사 행을 세션에 추가만 한다 — 커밋은 호출자가 수행한다(변경과 기록이 함께 남거나 함께 취소된다)."""
    if resource_id is not None and len(str(resource_id)) > 36:
        # resource_id 열은 36자이다. 플러그인 id 처럼 더 긴 식별자는 전체 값을 details 에 남긴다(PostgreSQL 은 초과 시 저장을 거부한다)
        details = {**(details or {}), "resource_id_full": str(resource_id)[:500]}
        resource_id = str(resource_id)[:36]
    entry = AuditLog(
        id=str(uuid.uuid4()),
        actor_id=actor_id,
        action=action,
        resource_type=resource_type,
        resource_id=resource_id,
        details=json.dumps(details, ensure_ascii=False) if details else None,
        ip_address=ip,
        created_at=datetime.now(timezone.utc),
    )
    db.add(entry)
    return entry


async def log_action(
    db: AsyncSession,
    actor_id: str | None,
    action: str,
    resource_type: str | None = None,
    resource_id: str | None = None,
    details: dict | None = None,
    ip: str | None = None,
) -> AuditLog:
    """Record an audit log entry."""
    entry = stage_action(db, actor_id, action, resource_type, resource_id, details, ip)
    await db.commit()
    return entry


async def _deleted_actor_names(db: AsyncSession, actor_ids: set[str]) -> dict[str, str]:
    """삭제된 행위자 id → 사용자명. 계정 삭제·거절 기록의 details.username 에서 조회한다."""
    if not actor_ids:
        return {}
    rows = (await db.execute(
        select(AuditLog.resource_id, AuditLog.details)
        .where(AuditLog.action.in_(("user.delete", "user.reject")), AuditLog.resource_id.in_(actor_ids))
    )).all()
    out: dict[str, str] = {}
    for rid, details in rows:
        try:
            name = (json.loads(details) or {}).get("username") if details else None
        except (TypeError, ValueError):
            name = None
        if rid and name:
            out[rid] = str(name)
    return out


async def get_audit_logs(
    db: AsyncSession,
    page: int = 0,
    limit: int = 50,
    actor_id: str | None = None,
    action: str | None = None,
) -> tuple[list[dict], int]:
    """Query audit logs with optional filters. Returns (logs, total)."""
    conditions = []
    if actor_id:
        conditions.append(AuditLog.actor_id == actor_id)
    if action:
        conditions.append(AuditLog.action == action)

    where = and_(*conditions) if conditions else True

    # Total count
    count_result = await db.execute(
        select(func.count(AuditLog.id)).where(where)
    )
    total = count_result.scalar() or 0

    # Fetch page with LEFT JOIN to get username
    offset = page * limit
    result = await db.execute(
        select(AuditLog, User.username, User.display_name)
        .outerjoin(User, AuditLog.actor_id == User.id)
        .where(where)
        .order_by(AuditLog.created_at.desc())
        .offset(offset)
        .limit(limit)
    )

    rows = result.all()
    deleted = await _deleted_actor_names(db, {e.actor_id for e, name, _ in rows if e.actor_id and name is None})
    logs = []
    for entry, username, display_name in rows:
        logs.append({
            "id": entry.id,
            "actor_id": entry.actor_id,
            "actor_username": username or deleted.get(entry.actor_id),
            "actor_deleted": username is None and entry.actor_id in deleted,
            "actor_display_name": display_name,
            "action": entry.action,
            "resource_type": entry.resource_type,
            "resource_id": entry.resource_id,
            "details": json.loads(entry.details) if entry.details else None,
            "ip_address": entry.ip_address,
            "created_at": entry.created_at.isoformat() if entry.created_at else None,
        })

    return logs, total
