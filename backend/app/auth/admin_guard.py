"""관리자 판정의 단일 진입점.

관리 API 는 이 모듈을 거친다. 판정은 두 단계이다.
  1. 관리자 여부(User.is_admin)
  2. 재인증 — 정책(auth.stepup.enabled·auth.stepup.admin)이 켜져 있으면 최근 N분 이내의 본인 확인(app/auth/stepup.py)

라우터에서 `if not user.is_admin: raise HTTPException(403)` 형태로 직접 판정하면 재인증이 누락되므로 사용하지 않는다.
tests/test_admin_guard_stepup.py 가 이를 검사한다.

사용법:
  - 의존성: `admin: User = Depends(require_admin)`
  - 핸들러 안: `await ensure_admin(request, db, user)`
"""

import re

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.db.models import User
from app.db.session import get_db

DEFAULT_DETAIL = "관리자 권한이 필요합니다"

# 재인증을 요구하지 않는 경로 — 관리자 여부만 확인한다.
#   플러그인 자체 API: 기능의 사용이며 시스템 설정의 변경이 아니다. 설치·삭제·전환(/api/admin/plugins)은 대상에 포함된다
_NO_STEPUP = re.compile(r"/api/plugins/")
#   진행 상태의 조회(GET): 업데이트·복원·인증서·구역 작업은 재인증 유효 시간보다 오래 걸릴 수 있다. 화면이 주기적으로 조회하는
#   상태만 해당하며 작업의 시작·취소와 로그 다운로드는 재인증 대상이다
_NO_STEPUP_GET = re.compile(
    r"/api/admin/system/(jobs/[^/]+|update/(status|jobs/[^/]+)|zones|cert|storage)|/api/admin/apps/config"
)


async def ensure_admin(request: Request | None, db, user, *, detail: str = DEFAULT_DETAIL) -> None:
    """관리자가 아니면 403, 재인증이 필요하면 403(X-Stepup-Required).

    request 가 없으면(핸들러를 직접 호출하는 시험) 관리자 여부만 판정한다.
    """
    if not getattr(user, "is_admin", False):
        raise HTTPException(status_code=403, detail=detail)
    if request is None:
        return
    path = request.url.path
    if _NO_STEPUP.match(path) or (request.method == "GET" and _NO_STEPUP_GET.fullmatch(path)):
        return
    from app.auth.stepup import require_recent_mfa_for

    await require_recent_mfa_for(request, db, user, admin_scope=True)


async def require_admin(
    request: Request = None, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db),
) -> User:
    """FastAPI 의존성."""
    await ensure_admin(request, db, user)
    return user
