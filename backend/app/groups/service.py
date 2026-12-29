"""그룹/모듈권한 서비스 — DB 직접 조회(8워커 환경에서 in-memory 캐시는 공유되지 않으므로).

모듈 접근 판정은 두 가지 값으로 한다.
  - 제한 여부: SystemSetting module.<id>.restricted("true"|"false")
  - 허용 그룹: module_grants 행

제한된 모듈은 허용 그룹 구성원과 관리자만 사용한다. 허용 그룹이 남지 않아도 제한은 유지되며
이때는 관리자만 사용한다(이전에는 마지막 허용 그룹을 삭제하면 모듈이 전원에게 허용되었다 — 감사 65).
제한은 관리자가 명시적으로 해제할 때만 해제된다(set_restricted(False)).

하위호환: 제한 여부 키가 없는 모듈은 이전 규칙(허용 그룹이 있으면 제한)을 따른다. 허용 그룹을
변경하는 시점에 pin_restriction 으로 키를 명시하므로, 이후 그룹을 삭제해도 제한이 해제되지 않는다.
grants 테이블은 작고 인덱스가 있어 요청당 조회 비용은 무시할 수준.
"""
from __future__ import annotations

import logging

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import SystemSetting
from app.groups.models import GroupMember, ModuleGrant

logger = logging.getLogger(__name__)


async def load_grants(db: AsyncSession) -> None:
    """하위호환용 no-op(과거 캐시 프리로드 호출처 유지). 실제 조회는 요청 시점에 DB로."""
    return None


async def module_grant_groups(db: AsyncSession, module_id: str) -> set[str]:
    rows = (await db.execute(
        select(ModuleGrant.group_id).where(ModuleGrant.module_id == module_id)
    )).scalars().all()
    return set(rows)


async def all_grants(db: AsyncSession) -> dict[str, set[str]]:
    g: dict[str, set[str]] = {}
    for gid, mid in (await db.execute(select(ModuleGrant.group_id, ModuleGrant.module_id))).all():
        g.setdefault(mid, set()).add(gid)
    return g


async def user_group_ids(db: AsyncSession, user_id: str) -> set[str]:
    rows = (await db.execute(
        select(GroupMember.group_id).where(GroupMember.user_id == user_id)
    )).scalars().all()
    return set(rows)


def restrict_key(module_id: str) -> str:
    return f"module.{module_id}.restricted"


async def restriction_flags(db: AsyncSession) -> dict[str, bool]:
    """명시된 제한 여부(키가 있는 모듈만)."""
    rows = (await db.execute(
        select(SystemSetting.key, SystemSetting.value).where(SystemSetting.key.like("module.%.restricted"))
    )).all()
    out: dict[str, bool] = {}
    for key, value in rows:
        parts = key.split(".")
        if len(parts) == 3:
            out[parts[1]] = (value or "").strip().lower() == "true"
    return out


async def _flag(db: AsyncSession, module_id: str) -> bool | None:
    row = await db.get(SystemSetting, restrict_key(module_id))
    if row is None:
        return None
    return (row.value or "").strip().lower() == "true"


def effective_restricted(flag: bool | None, grants: set[str] | None) -> bool:
    """제한 여부 — 명시값 우선, 없으면 이전 규칙(허용 그룹이 있으면 제한)."""
    if flag is not None:
        return flag
    return bool(grants)


async def is_restricted(db: AsyncSession, module_id: str) -> bool:
    return effective_restricted(await _flag(db, module_id), await module_grant_groups(db, module_id))


async def _put_flag(db: AsyncSession, module_id: str, restricted: bool) -> None:
    row = await db.get(SystemSetting, restrict_key(module_id))
    val = "true" if restricted else "false"
    if row is None:
        db.add(SystemSetting(key=restrict_key(module_id), value=val))
    else:
        row.value = val


async def pin_restriction(db: AsyncSession, module_ids) -> list[str]:
    """허용 그룹을 변경하기 직전에 호출한다 — 현재 제한 상태인 모듈의 제한 여부를 명시한다.

    키가 없고 허용 그룹이 있는(이전 규칙으로 제한된) 모듈만 대상이다. 커밋은 호출부가 수행한다.
    반환값은 새로 명시한 모듈 목록이다.
    """
    pinned = []
    flags = await restriction_flags(db)
    for mid in dict.fromkeys(module_ids):
        if mid in flags:
            continue
        if await module_grant_groups(db, mid):
            await _put_flag(db, mid, True)
            pinned.append(mid)
    return pinned


async def mark_restricted(db: AsyncSession, module_ids) -> None:
    """허용 그룹을 추가한 모듈은 제한 상태가 된다(그룹에 모듈을 지정하면 그 그룹으로 한정된다)."""
    for mid in dict.fromkeys(module_ids):
        if await _flag(db, mid) is not True:
            await _put_flag(db, mid, True)


async def set_restricted(db: AsyncSession, module_id: str, restricted: bool) -> list[str]:
    """관리자가 제한을 설정하거나 해제한다. 해제하면 남은 허용 그룹 행도 삭제한다(무시되는 행을 남기지 않는다).

    반환값은 삭제한 허용 그룹 id 목록이다. 커밋은 호출부가 수행한다.
    """
    removed: list[str] = []
    if not restricted:
        removed = sorted(await module_grant_groups(db, module_id))
        if removed:
            from sqlalchemy import delete

            await db.execute(delete(ModuleGrant).where(ModuleGrant.module_id == module_id))
    await _put_flag(db, module_id, restricted)
    return removed


async def restriction_overview(db: AsyncSession) -> dict[str, dict]:
    """모듈별 {restricted, groups} — 제한되었거나 허용 그룹이 있는 모듈만."""
    flags = await restriction_flags(db)
    grants = await all_grants(db)
    out: dict[str, dict] = {}
    for mid in set(flags) | set(grants):
        r = effective_restricted(flags.get(mid), grants.get(mid))
        if r or grants.get(mid):
            out[mid] = {"restricted": r, "groups": sorted(grants.get(mid, set()))}
    return out


async def user_can_access(db: AsyncSession, user_id: str, module_id: str, is_admin: bool = False) -> bool:
    if is_admin:
        return True
    grants = await module_grant_groups(db, module_id)
    if not effective_restricted(await _flag(db, module_id), grants):
        return True
    if not grants:           # 제한된 모듈에 허용 그룹이 없다 → 관리자만
        return False
    return bool(grants & await user_group_ids(db, user_id))


async def filter_modules(db: AsyncSession, user_id: str | None, is_admin: bool, modules: list[dict]) -> list[dict]:
    """nav용 — 접근 불가(제한된) 모듈 제외."""
    if is_admin:
        return modules
    grants = await all_grants(db)
    flags = await restriction_flags(db)
    if not grants and not any(flags.values()):
        return modules
    gids = await user_group_ids(db, user_id) if user_id else set()
    out = []
    for m in modules:
        g = grants.get(m["id"])
        if not effective_restricted(flags.get(m["id"]), g) or (gids & (g or set())):
            out.append(m)
    return out
