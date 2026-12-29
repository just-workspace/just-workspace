"""그룹/팀 + 모듈권한 관리 API (admin)."""
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth.deps import get_current_user
from app.db.models import User
from app.db.session import get_db
from app.groups import service as groups_service
from app.groups.models import Group, GroupMember, ModuleGrant

router = APIRouter(prefix="/api/admin/groups", tags=["groups"])


def _admin(user: User) -> None:
    if not getattr(user, "is_admin", False):
        raise HTTPException(status_code=403, detail="관리자만 가능합니다")


class GroupBody(BaseModel):
    name: str
    description: str = ""


class GroupPatch(BaseModel):
    name: str | None = None
    description: str | None = None


class MemberBody(BaseModel):
    user_id: str
    role: str = "member"


class ModulesBody(BaseModel):
    module_ids: list[str]


class RestrictionBody(BaseModel):
    restricted: bool


def _invalidate_gate() -> None:
    """이 워커의 모듈 게이트 캐시를 비운다(다른 워커는 캐시 수명 이내에 반영한다)."""
    from app.modules import gate

    gate.invalidate()


async def _admin_only_modules(db: AsyncSession, module_ids) -> list[str]:
    """제한은 유지되나 허용 그룹이 남지 않은 모듈(관리자만 사용할 수 있다)."""
    out = []
    for mid in sorted(set(module_ids)):
        if await groups_service.is_restricted(db, mid) and not await groups_service.module_grant_groups(db, mid):
            out.append(mid)
    return out


@router.get("/module-restrictions")
async def list_module_restrictions(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """모듈별 제한 상태 — 제한되었거나 허용 그룹이 있는 모듈만. groups 가 비어 있으면 관리자만 사용한다."""
    _admin(user)
    ov = await groups_service.restriction_overview(db)
    return {"modules": [{"module_id": mid, **v} for mid, v in sorted(ov.items())]}


@router.put("/module-restrictions/{module_id}")
async def put_module_restriction(module_id: str, body: RestrictionBody, user: User = Depends(get_current_user),
                                 db: AsyncSession = Depends(get_db)):
    """제한을 설정하거나 해제한다. 해제하면 허용 그룹 행을 삭제하고 모든 사용자에게 허용한다."""
    _admin(user)
    from app.modules.registry import _all_modules

    if not any(m["id"] == module_id for m in _all_modules()):
        raise HTTPException(status_code=404, detail="모듈을 찾을 수 없습니다")
    before = await groups_service.is_restricted(db, module_id)
    removed = await groups_service.set_restricted(db, module_id, body.restricted)
    audit.stage_action(
        db, user.id, "module.restriction_set", "module", module_id,
        {"restricted": body.restricted, "was_restricted": before, "removed_groups": removed},
    )
    await db.commit()
    _invalidate_gate()
    from app.rbi.service import enforce_access_quietly
    await enforce_access_quietly(db, actor_id=user.id)
    return {"ok": True, "module_id": module_id, "restricted": body.restricted}


@router.get("")
async def list_groups(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    groups = (await db.execute(select(Group).order_by(Group.name))).scalars().all()
    # 멤버 수
    counts = dict((await db.execute(
        select(GroupMember.group_id, func.count(GroupMember.id)).group_by(GroupMember.group_id)
    )).all())
    # grant 모듈
    grants: dict[str, list[str]] = {}
    for gid, mid in (await db.execute(select(ModuleGrant.group_id, ModuleGrant.module_id))).all():
        grants.setdefault(gid, []).append(mid)
    return {"groups": [{
        "id": g.id, "name": g.name, "description": g.description,
        "member_count": counts.get(g.id, 0), "modules": grants.get(g.id, []),
    } for g in groups]}


@router.post("", status_code=201)
async def create_group(body: GroupBody, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    if (await db.execute(select(Group).where(Group.name == body.name))).scalar_one_or_none():
        raise HTTPException(status_code=400, detail="이미 존재하는 그룹명")
    g = Group(name=body.name.strip(), description=body.description or "")
    db.add(g)
    await db.commit()
    await audit.log_action(db, user.id, "group.create", "group", g.id, {"name": g.name})
    return {"id": g.id, "name": g.name, "description": g.description, "member_count": 0, "modules": []}


@router.patch("/{group_id}")
async def update_group(group_id: str, body: GroupPatch, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    g = await db.get(Group, group_id)
    if not g:
        raise HTTPException(status_code=404, detail="그룹 없음")
    if body.name is not None:
        g.name = body.name.strip()
    if body.description is not None:
        g.description = body.description
    await db.commit()
    await audit.log_action(db, user.id, "group.update", "group", g.id, {"name": g.name})
    return {"ok": True}


@router.delete("/{group_id}", status_code=204)
async def delete_group(group_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    g = await db.get(Group, group_id)
    if not g:
        raise HTTPException(status_code=404, detail="그룹 없음")
    granted = set((await db.execute(
        select(ModuleGrant.module_id).where(ModuleGrant.group_id == group_id))).scalars().all())
    member_ids = list((await db.execute(
        select(GroupMember.user_id).where(GroupMember.group_id == group_id))).scalars().all())
    # 그룹이 삭제되어도 제한된 모듈이 전원에게 허용되지 않도록 제한 여부를 먼저 명시한다(감사 65)
    await groups_service.pin_restriction(db, granted)
    await db.execute(delete(GroupMember).where(GroupMember.group_id == group_id))
    await db.execute(delete(ModuleGrant).where(ModuleGrant.group_id == group_id))
    name = g.name
    await db.delete(g)
    # 그룹 삭제로 제외되는 구성원별 감사 기록과 그룹 삭제 기록을 같은 트랜잭션에 저장한다
    for uid in member_ids:
        audit.stage_action(db, user.id, "group.member_remove", "group", group_id,
                           {"user_id": uid, "via": "group_delete", "group": name})
    audit.stage_action(db, user.id, "group.delete", "group", group_id,
                       {"name": name, "members": member_ids, "modules": sorted(granted)})
    await db.commit()
    await groups_service.load_grants(db)
    _invalidate_gate()
    # 이 그룹으로 격리 브라우저를 사용하던 사용자의 열린 세션을 즉시 종료한다(실패해도 삭제는 유지)
    from app.rbi.service import enforce_access_quietly
    await enforce_access_quietly(db, actor_id=user.id)
    return None


@router.get("/{group_id}/members")
async def list_members(group_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    rows = (await db.execute(
        select(GroupMember, User).join(User, User.id == GroupMember.user_id)
        .where(GroupMember.group_id == group_id)
    )).all()
    return {"members": [{
        "user_id": m.user_id, "role": m.role,
        "username": u.username, "display_name": u.display_name, "email": u.email,
    } for m, u in rows]}


@router.post("/{group_id}/members", status_code=201)
async def add_member(group_id: str, body: MemberBody, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    if not await db.get(Group, group_id):
        raise HTTPException(status_code=404, detail="그룹 없음")
    if not await db.get(User, body.user_id):
        raise HTTPException(status_code=404, detail="사용자 없음")
    exists = (await db.execute(select(GroupMember).where(
        GroupMember.group_id == group_id, GroupMember.user_id == body.user_id))).scalar_one_or_none()
    if exists:
        exists.role = body.role
    else:
        db.add(GroupMember(group_id=group_id, user_id=body.user_id, role=body.role))
    await db.commit()
    # 그룹 소속이 곧 모듈 접근 권한(module_grants)이므로 권한 변경으로 기록
    await audit.log_action(
        db, user.id, "group.member_add", "group", group_id, {"user_id": body.user_id, "role": body.role},
    )
    _invalidate_gate()
    return {"ok": True}


@router.delete("/{group_id}/members/{user_id}", status_code=204)
async def remove_member(group_id: str, user_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    await db.execute(delete(GroupMember).where(
        GroupMember.group_id == group_id, GroupMember.user_id == user_id))
    await db.commit()
    _invalidate_gate()
    # 그룹으로 부여된 격리 브라우저 권한이 소멸한 경우 열린 세션을 즉시 종료한다(실패해도 제거는 유지)
    from app.rbi.service import enforce_access_quietly
    await enforce_access_quietly(db, user_id=user_id, actor_id=user.id)
    await audit.log_action(db, user.id, "group.member_remove", "group", group_id, {"user_id": user_id})
    return None


@router.put("/{group_id}/modules")
async def set_modules(group_id: str, body: ModulesBody, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    if not await db.get(Group, group_id):
        raise HTTPException(status_code=404, detail="그룹 없음")
    before = set((await db.execute(
        select(ModuleGrant.module_id).where(ModuleGrant.group_id == group_id))).scalars().all())
    after = list(dict.fromkeys(body.module_ids))
    # 허용 그룹을 삭제하기 전에 제한 여부를 명시한다 — 마지막 허용 그룹이 제외되어도 모듈이 전원에게 허용되지 않는다
    await groups_service.pin_restriction(db, before - set(after))
    await db.execute(delete(ModuleGrant).where(ModuleGrant.group_id == group_id))
    for mid in after:
        db.add(ModuleGrant(group_id=group_id, module_id=mid))
    await groups_service.mark_restricted(db, set(after) - before)
    await db.flush()
    admin_only = await _admin_only_modules(db, before - set(after))
    audit.stage_action(
        db, user.id, "group.modules_set", "group", group_id,
        {"modules": after, "added": sorted(set(after) - before), "removed": sorted(before - set(after)),
         "admin_only": admin_only},
    )
    await db.commit()
    await groups_service.load_grants(db)
    _invalidate_gate()
    # 모듈 권한 변경 시 rbi 권한을 상실한 사용자의 열린 격리 브라우저 세션을 즉시 종료한다(실패해도 저장은 유지)
    from app.rbi.service import enforce_access_quietly
    await enforce_access_quietly(db, actor_id=user.id)
    return {"ok": True, "modules": after, "admin_only_modules": admin_only}
