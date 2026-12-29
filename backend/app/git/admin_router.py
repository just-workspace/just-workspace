"""Git 계정 연결 관리.

  GET  /api/admin/users/{user_id}/gitea   연결 상태(명시 연결 값·실제 판정 결과·방식)
  PUT  /api/admin/users/{user_id}/gitea   명시 연결 지정·해제 {"login": "<Gitea login>" | null}
  GET  /api/admin/git/token-scopes        관리 토큰(GITEA_TOKEN)에 빠진 범위 점검(?force=1 이면 캐시 무시)

같은 규칙을 서버 명령 `python -m app.cli gitea-links` · `link-gitea` 도 사용한다(assign_link).
"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.admin.router import _client_ip, require_admin
from app.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.git import gitea, identity

router = APIRouter(tags=["git-admin"])


class GiteaLinkBody(BaseModel):
    login: str | None = None


async def _state(user: User) -> dict:
    out = {
        "gitea_configured": bool(get_settings().gitea_token),
        "gitea_login": user.gitea_login,
        "resolved": None,
        "via": None,
        "error": None,
        "token_scopes_missing": [],
        "scope_warning": None,
    }
    if not out["gitea_configured"]:
        return out
    try:
        missing = await gitea.missing_admin_scopes()
    except Exception:  # noqa: BLE001
        missing = None
    out["token_scopes_missing"] = missing or []
    out["scope_warning"] = gitea.scope_warning(missing)
    try:
        with gitea.system_call():
            login, via = await identity.lookup(user)
        out["resolved"], out["via"] = login, via
    except Exception as e:  # noqa: BLE001
        out["error"] = f"Gitea 에 조회하지 못했습니다: {type(e).__name__}"
    return out


@router.get("/api/admin/git/token-scopes")
async def get_token_scopes(force: bool = False, admin: User = Depends(require_admin)):
    if not get_settings().gitea_token:
        return {"gitea_configured": False, "required": list(gitea.REQUIRED_ADMIN_SCOPES), "missing": None, "warning": None}
    missing = await gitea.missing_admin_scopes(force=force)
    return {
        "gitea_configured": True,
        "required": list(gitea.REQUIRED_ADMIN_SCOPES),
        "missing": missing,  # None = Gitea 에 닿지 못함
        "warning": gitea.scope_warning(missing),
    }


@router.get("/api/admin/users/{user_id}/gitea")
async def get_gitea_link(user_id: str, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다")
    return await _state(user)


async def assign_link(db: AsyncSession, user: User, login: str | None) -> tuple[str | None, str | None]:
    """명시 연결을 검증하여 user.gitea_login 에 지정한다(None 이면 해제). 커밋은 호출자가 수행한다. 반환: (이전, 새 값)."""
    login = (login or "").strip() or None
    old = user.gitea_login
    if login:
        if not identity.LOGIN_RE.match(login) or login in (".", ".."):
            raise HTTPException(status_code=400, detail="Gitea 계정 이름 형식이 아닙니다")
        if not get_settings().gitea_token:
            raise HTTPException(status_code=400, detail="Gitea 연동(GITEA_TOKEN)이 설정되지 않았습니다")
        try:
            info = await gitea.admin_get_user(login)
        except gitea.GiteaPermissionError:
            gitea.reset_scope_cache()
            missing = await gitea.missing_admin_scopes(force=True)
            raise HTTPException(status_code=503, detail=gitea.scope_warning(missing or ["read:user"])) from None
        except Exception:  # noqa: BLE001
            raise HTTPException(status_code=502, detail="Git 서버에 연결하지 못했습니다") from None
        if not info:
            raise HTTPException(status_code=400, detail="Gitea 에 해당 계정이 없습니다")
        login = str(info.get("login") or login)
        # 다른 워크스페이스 사용자의 OIDC 자동 가입 계정은 지정할 수 없다
        ln = str(info.get("login_name") or "")
        if int(info.get("source_id") or 0) > 0 and identity.UUID_RE.match(ln) and ln != user.id:
            other = await db.get(User, ln)
            if other is not None:
                raise HTTPException(status_code=409, detail=f"이 Gitea 계정은 다른 사용자({other.username})의 SSO 계정입니다")
        dup = await db.scalar(select(User.username).where(
            func.lower(User.gitea_login) == login.lower(), User.id != user.id))
        if dup:
            raise HTTPException(status_code=409, detail=f"이 Gitea 계정은 이미 다른 사용자({dup})에 연결되어 있습니다")
    user.gitea_login = login
    identity.invalidate(user.id)
    return old, login


@router.put("/api/admin/users/{user_id}/gitea")
async def set_gitea_link(
    user_id: str, body: GiteaLinkBody, request: Request,
    admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db),
):
    user = await db.get(User, user_id)
    if not user:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다")
    old, new = await assign_link(db, user, body.login)
    audit.stage_action(db, admin.id, "user.gitea_link", "user", user.id,
                       {"username": user.username, "from": old, "to": new}, _client_ip(request))
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(status_code=409, detail="이 Gitea 계정은 이미 다른 사용자에 연결되어 있습니다") from None
    return await _state(user)
