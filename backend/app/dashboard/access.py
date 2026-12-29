"""홈 카드의 모듈 접근 판정 — 그룹 제한으로 사용할 수 없는 모듈의 자료를 카드에 포함하지 않는다.

홈 API(/api/dashboard)는 특정 모듈에 속하지 않으므로 모듈 게이트(app/modules/gate.py)가 적용되지 않는다. 카드는 모듈 활성 여부와
함께 이 판정을 직접 수행한다. 기준은 게이트와 동일하다(app/groups/service.py).
"""
from __future__ import annotations

import logging

from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User

logger = logging.getLogger(__name__)


async def blocked_modules(db: AsyncSession, user: User) -> frozenset[str]:
    """그룹 제한으로 사용자가 사용할 수 없는 모듈 id. 판정하지 못하면 전체를 반환한다(노출보다 누락이 안전하다)."""
    if getattr(user, "is_admin", False):
        return frozenset()
    from app.groups import service as gs
    from app.modules.registry import _all_modules

    ids = [m["id"] for m in _all_modules()]
    try:
        # 저장점 안에서 조회한다. 실패해도 이 요청의 세션과 user 객체는 유효해야 나머지 카드를 표시할 수 있다
        async with db.begin_nested():
            grants, flags = await gs.all_grants(db), await gs.restriction_flags(db)
            limited = [i for i in ids if gs.effective_restricted(flags.get(i), grants.get(i))]
            if not limited:
                return frozenset()
            mine = await gs.user_group_ids(db, user.id)
        return frozenset(i for i in limited if not (mine & (grants.get(i) or set())))
    except Exception:  # noqa: BLE001
        logger.warning("[dashboard] 모듈 권한을 확인하지 못했습니다", exc_info=True)
        return frozenset(ids)


async def usable(db: AsyncSession, user: User, module_id: str) -> bool:
    return module_id not in await blocked_modules(db, user)
