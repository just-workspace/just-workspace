"""보안 감사 1213 SEC-10 — WOPI 토큰 재검사가 정지·파일 모듈 그룹 제한을 반영한다.

재검사 함수는 _recheck_access(읽기·저장·잠금 공통)이다. 코어 tests/test_files_audit_files.py 의
SEC-10 시험을 이 함수에 맞춰 옮겼다.
"""

import pytest
from fastapi import HTTPException

from app.groups.models import Group, ModuleGrant
from tests.test_files_share_perms import env  # noqa: F401 (픽스처 재사용)


async def _status(coro) -> int:
    try:
        await coro
    except HTTPException as e:
        return e.status_code
    return 200


@pytest.mark.asyncio
async def test_wopi_recheck_applies_files_grant_and_suspension_to_owner(env):
    from app.wopi import router as wr

    own = {"user_id": "alice", "owner_id": "alice", "permissions": "edit"}
    assert await _status(wr._recheck_access(own, "my/docs/a.txt", env.db, "edit")) == 200
    # 파일 모듈을 다른 그룹에만 허용하면 기존 토큰도 거부된다
    g = Group(name="only-others")
    env.db.add(g)
    await env.db.flush()
    grant = ModuleGrant(group_id=g.id, module_id="files")
    env.db.add(grant)
    await env.db.commit()
    assert await _status(wr._recheck_access(own, "my/docs/a.txt", env.db, "edit")) == 403
    await env.db.delete(grant)
    await env.db.commit()
    assert await _status(wr._recheck_access(own, "my/docs/a.txt", env.db, "edit")) == 200
    # 정지된 계정의 토큰도 거부된다
    env.u["alice"].is_active = False
    await env.db.commit()
    assert await _status(wr._recheck_access(own, "my/docs/a.txt", env.db, "edit")) == 403
