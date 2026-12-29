"""LDAP/AD 설정 관리 API (admin)."""
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth import external_idp, ldap_client
from app.auth.admin_guard import require_admin
from app.auth.sessions import client_ip
from app.auth.stepup import require_recent_mfa_for
from app.db.models import User
from app.db.session import get_db

router = APIRouter(prefix="/api/admin/auth/ldap", tags=["ldap"])


class LdapConfig(BaseModel):
    enabled: bool | None = None
    host: str | None = None
    port: int | None = None
    use_ssl: bool | None = None
    bind_dn: str | None = None
    bind_password: str | None = None
    base_dn: str | None = None
    user_filter: str | None = None
    attr_email: str | None = None
    attr_name: str | None = None
    auto_provision: bool | None = None
    deprovision: bool | None = None   # 디렉터리에서 삭제·비활성화된 계정의 주기 정지(기본 비활성)
    timeout: int | None = None        # 응답 대기 시간(초, 1~120, 기본 10)


class LdapTest(BaseModel):
    username: str
    password: str


@router.get("")
async def get_ldap(user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await ldap_client.get_config(db)


@router.put("")
async def put_ldap(
    body: LdapConfig,
    request: Request = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if request is not None:
        await require_recent_mfa_for(request, db, user)
    changed = body.model_dump(exclude_none=True)
    try:
        await ldap_client.set_config(db, changed)
        await db.flush()
        if problem := await external_idp.block_problem(db):      # LDAP 이 유일한 로그인 수단일 수 있다
            raise ValueError(problem)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    # 로그인 경로를 변경하는 설정(서버 주소·검색 필터·자동 가입) — 값은 기록하지 않고 변경된 항목만 기록
    await audit.log_action(
        db, user.id, "settings.ldap.update", "settings", "ldap",
        {"keys": sorted(changed), **({"enabled": changed["enabled"]} if "enabled" in changed else {})},
        (client_ip(request) or None) if request is not None else None,
    )
    return await ldap_client.get_config(db)


@router.post("/test")
async def test_ldap(body: LdapTest, user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    attrs = await ldap_client.authenticate(db, body.username, body.password)
    if not attrs:
        return {"ok": False, "message": "인증 실패 — 설정/자격증명 확인"}
    return {"ok": True, "dn": attrs.get("dn"), "email": attrs.get("email"), "name": attrs.get("name")}


class LdapSync(BaseModel):
    dry_run: bool = True    # 기본은 미리보기 — 실제 정지는 dry_run=false 로 명시
    force: bool = False     # 정지 대상 상한(app/auth/ldap_sync.py)을 초과해도 진행


@router.post("/sync")
async def sync_ldap(
    body: LdapSync,
    request: Request = None,
    user: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    """디렉터리에서 삭제·비활성화된 LDAP 계정 대조(관리자). 자동 대조(auth.ldap.deprovision)와 동일한 규칙."""
    from app.auth import ldap_sync

    ip = (client_ip(request) or None) if request is not None else None
    return await ldap_sync.reconcile(db, dry_run=body.dry_run, force=body.force, actor_id=user.id, ip=ip)
