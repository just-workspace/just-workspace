"""관리 › 사람·권한 › SCIM 프로비저닝 API(관리자 전용).

- GET    /api/admin/scim/targets              대상 목록(상태·건수 포함, 토큰은 has_token 만)
- POST   /api/admin/scim/targets              대상 추가
- GET    /api/admin/scim/targets/{id}         대상 상세(최근 오류·실패 대응 목록)
- PUT    /api/admin/scim/targets/{id}         대상 수정(token 을 보내면 교체, clear_token 이면 삭제)
- DELETE /api/admin/scim/targets/{id}         대상 삭제(대응표도 삭제, 원격 객체는 그대로 둔다)
- POST   /api/admin/scim/targets/{id}/test    연결 확인(GET /ServiceProviderConfig → GET /Users?count=1)
- POST   /api/admin/scim/targets/{id}/sync    지금 동기화(다음 주기 20초 안에 실행하도록 표시)

대상 추가·수정·삭제와 수동 동기화는 감사 기록을 남긴다(최선 노력).
"""
from __future__ import annotations

import json
from datetime import datetime
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.admin.router import _client_ip, require_admin
from app.db.models import User
from app.db.session import get_db
from app.groups.models import Group
from app.jobs.lock import release, try_acquire
from app.scim_push import engine, guard
from app.scim_push.models import ScimGroupMap, ScimTarget, ScimUserMap

router = APIRouter(prefix="/api/admin/scim", tags=["admin"])

_SCOPES = ("all", "groups")


class TargetIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    base_url: str = Field(min_length=1, max_length=500)
    token: str = Field(default="", max_length=4096)
    enabled: bool = True
    scope: str = "all"
    group_ids: list[str] = Field(default_factory=list, max_length=500)
    push_groups: bool = False
    deactivate_on_remove: bool = True


class TargetPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    base_url: str | None = Field(default=None, min_length=1, max_length=500)
    token: str | None = Field(default=None, max_length=4096)
    clear_token: bool = False
    enabled: bool | None = None
    scope: str | None = None
    group_ids: list[str] | None = Field(default=None, max_length=500)
    push_groups: bool | None = None
    deactivate_on_remove: bool | None = None


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat() if dt else None


def _json(text: str | None, default):
    try:
        v = json.loads(text) if text else default
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


async def _counts(db: AsyncSession, target_id: str) -> dict:
    um = ScimUserMap
    rows = (await db.execute(
        select(um.remote_active, func.count(um.id)).where(um.target_id == target_id, um.remote_id.is_not(None))
        .group_by(um.remote_active)
    )).all()
    active = sum(n for a, n in rows if a)
    inactive = sum(n for a, n in rows if not a)
    user_errors = (await db.execute(
        select(func.count(um.id)).where(um.target_id == target_id, um.last_error.is_not(None)))).scalar() or 0
    groups = (await db.execute(
        select(func.count(ScimGroupMap.id)).where(ScimGroupMap.target_id == target_id,
                                                  ScimGroupMap.remote_id.is_not(None)))).scalar() or 0
    group_errors = (await db.execute(
        select(func.count(ScimGroupMap.id)).where(ScimGroupMap.target_id == target_id,
                                                  ScimGroupMap.last_error.is_not(None)))).scalar() or 0
    return {"users_active": active, "users_inactive": inactive, "user_errors": user_errors,
            "groups": groups, "group_errors": group_errors}


async def _out(db: AsyncSession, t: ScimTarget, *, detail: bool = False) -> dict:
    out = {
        "id": t.id,
        "name": t.name,
        "base_url": t.base_url,
        "has_token": bool(t.token_enc),
        "enabled": bool(t.enabled),
        "scope": t.scope,
        "group_ids": engine.load_ids(t.group_ids),
        "push_groups": bool(t.push_groups),
        "deactivate_on_remove": bool(t.deactivate_on_remove),
        "last_run_at": _iso(t.last_run_at),
        "last_status": t.last_status,
        "last_error": t.last_error,
        "last_counts": _json(t.last_counts, {}),
        "counts": await _counts(db, t.id),
        "created_at": _iso(t.created_at),
        "updated_at": _iso(t.updated_at),
    }
    if detail:
        out["recent_errors"] = list(reversed(_json(t.recent_errors, [])))
        fails = (await db.execute(
            select(ScimUserMap).where(ScimUserMap.target_id == t.id, ScimUserMap.last_error.is_not(None))
            .order_by(ScimUserMap.last_error_at.desc()).limit(50))).scalars().all()
        gfails = (await db.execute(
            select(ScimGroupMap).where(ScimGroupMap.target_id == t.id, ScimGroupMap.last_error.is_not(None))
            .order_by(ScimGroupMap.last_error_at.desc()).limit(50))).scalars().all()
        out["failing"] = (
            [{"kind": "user", "ref": m.username or m.user_id, "error": m.last_error, "at": _iso(m.last_error_at)} for m in fails]
            + [{"kind": "group", "ref": m.name or m.group_id, "error": m.last_error, "at": _iso(m.last_error_at)} for m in gfails]
        )
    return out


async def _get(db: AsyncSession, target_id: str) -> ScimTarget:
    t = await db.get(ScimTarget, target_id)
    if t is None:
        raise HTTPException(status_code=404, detail="SCIM 대상을 찾을 수 없습니다")
    return t


async def _validate_url(url: str) -> str:
    try:
        norm, _pin = await guard.check_target(url)
    except guard.TargetUrlError as e:
        raise HTTPException(status_code=400, detail=str(e)) from None
    return norm


async def _validate_groups(db: AsyncSession, scope: str, group_ids: list[str]) -> list[str]:
    if scope not in _SCOPES:
        raise HTTPException(status_code=400, detail="범위는 all 또는 groups 입니다")
    ids = list(dict.fromkeys(g.strip() for g in group_ids if g and g.strip()))
    if scope == "groups":
        if not ids:
            raise HTTPException(status_code=400, detail="그룹 범위에는 그룹을 하나 이상 고르십시오")
        found = set((await db.execute(select(Group.id).where(Group.id.in_(ids)))).scalars().all())
        missing = [g for g in ids if g not in found]
        if missing:
            raise HTTPException(status_code=400, detail=f"없는 그룹입니다: {', '.join(missing[:5])}")
    return ids


def _audit_details(t: ScimTarget, extra: dict | None = None) -> dict:
    d = {"name": t.name, "base_url": t.base_url, "enabled": bool(t.enabled), "scope": t.scope,
         "push_groups": bool(t.push_groups), "deactivate_on_remove": bool(t.deactivate_on_remove)}
    if extra:
        d.update(extra)
    return d


@router.get("/targets")
async def list_targets(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    rows = (await db.execute(select(ScimTarget).order_by(ScimTarget.created_at))).scalars().all()
    return {
        "targets": [await _out(db, t) for t in rows],
        "running": await engine.is_running(),
        "allow_internal": guard.allow_internal(),
        "interval_minutes": int(engine.FULL_INTERVAL.total_seconds() // 60),
    }


@router.post("/targets")
async def create_target(body: TargetIn, request: Request, admin: User = Depends(require_admin),
                        db: AsyncSession = Depends(get_db)):
    from app.mail.crypto import encrypt_password
    url = await _validate_url(body.base_url)
    gids = await _validate_groups(db, body.scope, body.group_ids)
    t = ScimTarget(
        name=body.name.strip(), base_url=url,
        token_enc=encrypt_password(body.token) if body.token else None,
        enabled=body.enabled, scope=body.scope, group_ids=json.dumps(gids),
        push_groups=body.push_groups, deactivate_on_remove=body.deactivate_on_remove,
        created_by=admin.id,
    )
    db.add(t)
    await db.flush()
    await audit.log_action(db, admin.id, "scim.target_create", "scim_target", t.id,
                           _audit_details(t, {"has_token": bool(t.token_enc)}), _client_ip(request))
    return await _out(db, t)


@router.get("/targets/{target_id}")
async def get_target(target_id: str, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _out(db, await _get(db, target_id), detail=True)


@router.put("/targets/{target_id}")
async def update_target(target_id: str, body: TargetPatch, request: Request,
                        admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    t = await _get(db, target_id)
    locked = False
    new_url = await _validate_url(body.base_url) if body.base_url is not None else t.base_url
    if new_url != t.base_url:
        # 저장된 토큰은 저장 당시의 서버(출처)로만 전송한다 — 호스트가 변경되면 같은 요청에 새 토큰을 요구한다(감사 126)
        if t.token_enc and not body.token and not body.clear_token and not _same_origin(new_url, t.base_url):
            raise HTTPException(status_code=400, detail=(
                "기본 주소의 호스트를 변경하려면 해당 서버의 베어러 토큰을 함께 입력하십시오 "
                "(저장된 토큰은 새 주소로 전송하지 않습니다)"))
        # 진행 중인 동기화는 이전 서버의 식별자를 기록한다 — 대응표를 비운 뒤에 다시 기록되지 않도록 완료 후 변경하게 한다. 변경하는
        # 동안에는 같은 잠금을 보유하여 새 동기화의 시작을 막는다(Redis 를 사용할 수 없으면 동기화도 실행되지 않는다)
        locked = await try_acquire(engine.RUN_LOCK, ttl=60)
        if not locked and await engine.is_running():
            raise HTTPException(status_code=409, detail="동기화가 진행 중입니다. 완료된 후 기본 주소를 변경하십시오")
    try:
        return await _apply_update(db, t, body, new_url, admin, request)
    finally:
        if locked:
            await release(engine.RUN_LOCK)


async def _apply_update(db: AsyncSession, t: ScimTarget, body: TargetPatch, new_url: str, admin: User, request: Request) -> dict:
    from app.mail.crypto import encrypt_password
    changed: list[str] = []
    extra: dict = {}
    if body.name is not None and body.name.strip() != t.name:
        t.name = body.name.strip()
        changed.append("name")
    if new_url != t.base_url:
        # 대응표(remote_id·해시)는 이전 서버의 값이다. 유지하면 새 서버에 사용자를 생성하지 않고 "변경 없음"으로 생략하며,
        # 퇴사자의 비활성화도 이전 remote_id 로 전송한다. 비워서 다음 동기화가 전체를 다시 대조하게 한다(감사 125).
        counts = {}
        for name, model in (("users", ScimUserMap), ("groups", ScimGroupMap)):
            counts[name] = int(await db.scalar(
                select(func.count()).select_from(model).where(model.target_id == t.id)) or 0)
        await engine.delete_target_maps(db, t.id)
        extra["maps_reset"] = {"from": t.base_url, **counts}
        t.base_url = new_url
        changed.append("base_url")
    if body.clear_token and t.token_enc:
        t.token_enc = None
        changed.append("token_cleared")
    if body.token:
        t.token_enc = encrypt_password(body.token)
        changed.append("token")
    if body.scope is not None or body.group_ids is not None:
        scope = body.scope if body.scope is not None else t.scope
        gids = await _validate_groups(db, scope, body.group_ids if body.group_ids is not None else engine.load_ids(t.group_ids))
        if scope != t.scope:
            changed.append("scope")
        if gids != engine.load_ids(t.group_ids):
            changed.append("group_ids")
        t.scope = scope
        t.group_ids = json.dumps(gids)
    for attr in ("enabled", "push_groups", "deactivate_on_remove"):
        v = getattr(body, attr)
        if v is not None and bool(v) != bool(getattr(t, attr)):
            setattr(t, attr, bool(v))
            changed.append(attr)
    if changed:
        await audit.log_action(db, admin.id, "scim.target_update", "scim_target", t.id,
                               _audit_details(t, {"changed": changed, **extra}), _client_ip(request))
    else:
        await db.commit()
    out = await _out(db, t)
    reset = extra.get("maps_reset")
    if reset and (reset["users"] or reset["groups"]):
        out["maps_reset"] = {"users": reset["users"], "groups": reset["groups"]}
    return out


def _same_origin(a: str, b: str) -> bool:
    try:
        ua, ub = urlsplit(a), urlsplit(b)
        return (ua.scheme, ua.hostname, ua.port) == (ub.scheme, ub.hostname, ub.port)
    except ValueError:
        return False


@router.delete("/targets/{target_id}")
async def delete_target(target_id: str, request: Request, admin: User = Depends(require_admin),
                        db: AsyncSession = Depends(get_db)):
    t = await _get(db, target_id)
    details = _audit_details(t)
    await engine.delete_target_maps(db, t.id)
    await db.delete(t)
    await audit.log_action(db, admin.id, "scim.target_delete", "scim_target", target_id, details, _client_ip(request))
    return {"ok": True}


@router.post("/targets/{target_id}/test")
async def test_target(target_id: str, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    t = await _get(db, target_id)
    if not t.token_enc:
        raise HTTPException(status_code=400, detail="토큰이 없습니다 — 먼저 베어러 토큰을 저장하십시오")
    return await engine.check_connection(t)


@router.post("/targets/{target_id}/sync")
async def sync_target_now(target_id: str, request: Request, admin: User = Depends(require_admin),
                          db: AsyncSession = Depends(get_db)):
    t = await _get(db, target_id)
    if not t.enabled:
        raise HTTPException(status_code=400, detail="꺼진 대상은 동기화하지 않습니다")
    if not t.token_enc:
        raise HTTPException(status_code=400, detail="토큰이 없습니다 — 먼저 베어러 토큰을 저장하십시오")
    try:
        await engine.request_sync(t.id)
    except Exception:  # noqa: BLE001
        raise HTTPException(status_code=503, detail="동기화 요청을 남기지 못했습니다(Redis)") from None
    await audit.log_action(db, admin.id, "scim.sync_manual", "scim_target", t.id, {"name": t.name},
                           _client_ip(request))
    return {"queued": True, "running": await engine.is_running()}
