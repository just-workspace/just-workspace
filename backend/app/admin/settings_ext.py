"""관리 › 로그인·보안 › 로그인 정책, 관리 › 인프라 › 저장소·백업의 저장소 요약·사용자 기본 할당·구성 요소별 사용량.

- GET/PUT /api/admin/settings/security-policy — app/auth/security_policy.py 가 집행한다.
  2단계 필수 활성화 시, 대상에 포함되는 관리자 본인이 2단계를 아직 활성화하지 않았으면 거부한다
  (활성화 직후 본인이 등록 화면에서 벗어나지 못하는 상황을 방지한다).
- GET /api/admin/storage/summary — 저장소 디스크 사용량, 사용자 기본 할당, 휴지통 보관 일수.
- PUT /api/admin/storage/quota — 사용자 기본 할당(GB, 0 = 제한 없음). app/files/quota.py 가 업로드에서 집행.
- GET /api/admin/storage/usage — 구성 요소별 사용량(app/admin/storage_usage.py). ?refresh=1 은 다시 측정한다.
- GET/PUT /api/admin/ops/livekit-cert — 회의 서버의 TURN/TLS 인증서 자동 반영. app/meetings/turn_cert.py 가 수행한다.
"""

from __future__ import annotations

import asyncio
import shutil

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit, storage_usage
from app.admin.router import _client_ip, require_admin
from app.admin.settings import get_setting, set_setting
from app.auth import security_policy
from app.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.files import quota as file_quota
from app.files import retention
from app.meetings import turn_cert

router = APIRouter(prefix="/api/admin", tags=["admin"])
settings = get_settings()


class SecurityPolicyUpdate(BaseModel):
    require_2fa: str | None = None          # off | admins | all
    lockout_enabled: bool | None = None
    new_device_alert: bool | None = None
    idle_timeout_minutes: int | None = None  # 0 | 15 | 30 | 60 | 120 | 240 | 480
    # 메일·LDAP 로그인의 접속 IP 기준 실패 차단(app/auth/protocol_guard.py) — 0 = 사용 안 함
    protocol_ip_fail_limit: int | None = None
    protocol_ip_block_minutes: int | None = None
    ldap_ip_fail_limit: int | None = None
    # 재인증(app/auth/stepup.py)
    stepup_enabled: bool | None = None
    stepup_window_minutes: int | None = None
    stepup_admin: bool | None = None
    # 접속 기록 보관 기간(일, 365·730·1095·1825) — app/middleware/access_log.py 가 집행
    access_log_retention_days: int | None = None


def _policy_out(pol: dict) -> dict:
    return {
        **pol,
        "lockout_threshold": security_policy.LOCKOUT_THRESHOLD,
        "lockout_minutes": security_policy.LOCKOUT_MINUTES,
        "idle_choices": list(security_policy.IDLE_CHOICES),
        "protocol_ip_fail_choices": list(security_policy.PROTOCOL_IP_FAIL_CHOICES),
        "protocol_ip_block_choices": list(security_policy.PROTOCOL_IP_BLOCK_CHOICES),
    }


async def _policy_out_full(db: AsyncSession, pol: dict) -> dict:
    from app.auth import stepup
    from app.middleware import access_log

    st = await stepup.get_policy(db)
    return {
        **_policy_out(pol),
        "stepup_enabled": st["enabled"],
        "stepup_window_minutes": st["window_minutes"],
        "stepup_admin": st["admin"],
        "access_log_retention_days": await access_log.get_retention_days(db),
        "access_log_retention_choices": list(access_log.RETENTION_CHOICES),
    }


@router.get("/settings/security-policy")
async def get_security_policy(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _policy_out_full(db, await security_policy.get_policy(db))


@router.put("/settings/security-policy")
async def put_security_policy(
    body: SecurityPolicyUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    from app.auth import stepup
    from app.middleware import access_log

    # 관리 API 를 재인증 대상에서 제외한 설정에서도 정책 자체의 변경(재인증 해제 포함)에는 재인증을 요구한다
    await stepup.require_recent_mfa_for(request, db, admin)
    if body.access_log_retention_days not in (None, *access_log.RETENTION_CHOICES):
        raise HTTPException(status_code=400, detail="접속 기록 보관 기간은 1·2·3·5년 중에서 선택하십시오")
    if body.require_2fa is not None:
        if security_policy.totp_setup_required({"require_2fa": body.require_2fa}, admin):
            raise HTTPException(
                status_code=400,
                detail="먼저 내 2단계 인증을 활성화하십시오(설정 › 보안) — 활성화하지 않으면 바로 등록 화면에 갇힙니다",
            )
    try:
        pol = await security_policy.set_policy(
            db,
            require_2fa=body.require_2fa,
            lockout_enabled=body.lockout_enabled,
            new_device_alert=body.new_device_alert,
            idle_timeout_minutes=body.idle_timeout_minutes,
            protocol_ip_fail_limit=body.protocol_ip_fail_limit,
            protocol_ip_block_minutes=body.protocol_ip_block_minutes,
            ldap_ip_fail_limit=body.ldap_ip_fail_limit,
        )
        await stepup.set_policy(db, enabled=body.stepup_enabled, window_minutes=body.stepup_window_minutes,
                                admin=body.stepup_admin)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if body.access_log_retention_days is not None:
        await set_setting(db, access_log.RETENTION_KEY, str(body.access_log_retention_days))
    await audit.log_action(
        db, admin.id, "settings.security_policy.update", "settings", "security_policy",
        {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None},
        _client_ip(request),
    )
    return await _policy_out_full(db, pol)


class QuotaUpdate(BaseModel):
    user_quota_gb: int


@router.get("/storage/summary")
async def storage_summary(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    try:
        usage = await asyncio.to_thread(shutil.disk_usage, settings.storage_root)
        total, used, free = usage.total, usage.used, usage.free
    except OSError:
        total = used = free = 0
    trash = await get_setting(db, retention.KEY_TRASH_DAYS)
    return {
        "disk_total": total,
        "disk_used": used,
        "disk_free": free,
        "user_quota_gb": await file_quota.get_user_quota_gb(db),
        "trash_retention_days": int(trash) if trash and trash.isdigit() else retention.DEFAULT_TRASH_DAYS,
    }


@router.get("/storage/usage")
async def get_storage_usage(refresh: bool = False, admin: User = Depends(require_admin)):
    return await storage_usage.get_usage(refresh=refresh)


@router.put("/storage/quota")
async def put_storage_quota(
    body: QuotaUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if body.user_quota_gb < 0 or body.user_quota_gb > 100000:
        raise HTTPException(status_code=400, detail="할당은 0~100000GB 범위여야 합니다(0 = 제한 없음)")
    await set_setting(db, file_quota.KEY_USER_QUOTA_GB, str(body.user_quota_gb))
    await audit.log_action(
        db, admin.id, "settings.storage.quota", "settings", "storage",
        {"user_quota_gb": body.user_quota_gb}, _client_ip(request),
    )
    return {"user_quota_gb": body.user_quota_gb}


class LivekitCertUpdate(BaseModel):
    autoreload: bool | None = None
    force_days: int | None = None


async def _livekit_cert_out(db: AsyncSession) -> dict:
    auto, force = await turn_cert.load_flags(db)
    return {"autoreload": auto, "force_days": force, "force_days_max": turn_cert.FORCE_DAYS_MAX}


@router.get("/ops/livekit-cert")
async def get_livekit_cert(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _livekit_cert_out(db)


@router.put("/ops/livekit-cert")
async def put_livekit_cert(
    body: LivekitCertUpdate,
    request: Request,
    admin: User = Depends(require_admin),
    db: AsyncSession = Depends(get_db),
):
    if body.force_days is not None and not 0 <= body.force_days <= turn_cert.FORCE_DAYS_MAX:
        raise HTTPException(status_code=400, detail=f"기한은 0~{turn_cert.FORCE_DAYS_MAX}일 범위여야 합니다")
    changed = body.model_dump(exclude_none=True)
    if body.autoreload is not None:
        await set_setting(db, turn_cert.KEY_AUTORELOAD, "true" if body.autoreload else "false")
    if body.force_days is not None:
        await set_setting(db, turn_cert.KEY_FORCE_DAYS, str(body.force_days))
    if changed:
        await audit.log_action(db, admin.id, "settings.ops.livekit_cert", "settings", "livekit_cert",
                               changed, _client_ip(request))
    return await _livekit_cert_out(db)
