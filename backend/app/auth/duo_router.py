"""2단계 수단의 선택, Duo Universal Prompt, Duo 관리 API.

사용자
  GET  /api/auth/mfa/methods       사용할 수 있는 2단계 수단과 기본 수단
  PUT  /api/auth/mfa/preference    기본 수단(totp | duo | null)
  POST /api/auth/2fa/duo/start     로그인 2단계 — 임시 토큰으로 Duo 화면의 주소를 받는다
  GET  /api/auth/duo/callback      Duo 화면에서 돌아오는 주소. 로그인과 재인증이 공용한다
관리
  /api/admin/auth/duo              설정·연결 점검·끄기의 영향·비상 계정 로그인
  /api/admin/auth/duo-admin        Duo 관리 API(app/auth/duo_admin.py)

콜백의 실패는 JSON 이 아니라 화면으로 돌려보낸다(로그인: /login?duo_error=<코드>, 재인증: 시작한 화면에 stepup_error=<코드>).
사용자가 Duo 화면에서 브라우저 이동으로 도착하기 때문이다. 거부와 검증 실패는 2단계 실패 횟수와 로그인 잠금에 함께 집계한다.
"""

# from __future__ import annotations 를 사용하지 않는다 — FastAPI 가 본문 모델을 쿼리로 인식한다(internal_router.py 참고)
import logging
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth import duo, duo_admin, external_idp, flow_binding, mfa, security_policy, two_factor
from app.auth import sessions as sess_mod
from app.auth.admin_guard import require_admin
from app.auth.deps import get_current_user
from app.auth.stepup import current_sid, record, require_recent_mfa_for
from app.db.models import User
from app.db.session import get_db
from app.rate_limit import limiter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])

# 흐름 연결 쿠키(app/auth/flow_binding.py)의 이름과 경로. 로그인·재인증의 시작과 콜백이 모두 이 경로 아래에 있다
FLOW = "duo"
FLOW_PATH = "/api/auth/"


def bind_flow(request: Request, response: Response, state: str) -> None:
    flow_binding.bind(request, response, FLOW, state, path=FLOW_PATH, ttl=duo.STATE_TTL)


def _ip(request: Request) -> str | None:
    return sess_mod.client_ip(request) or None


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def _login_error(code: str, redirect: str = "/", remaining: int | None = None) -> RedirectResponse:
    url = f"/login?duo_error={quote(code)}"
    if redirect != "/":
        url += f"&redirect={quote(redirect, safe='')}"
    if remaining is not None:
        url += f"&remaining={remaining}"
    return _redirect(url)


# ── 2단계 수단의 선택 ───────────────────────────────────


@router.get("/api/auth/mfa/methods")
async def my_methods(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    cfg = await duo.get_config(db)
    applies = await duo.applies(db, user, cfg)
    required = applies and cfg["mode"] == "required"
    forced = security_policy.totp_required_for(await security_policy.get_policy_cached(db), user)
    return {
        "totp": bool(user.totp_secret),
        "duo": applies,
        "duo_required": required,
        # 로그인할 때 Duo 를 제시하는지 여부(mfa.plan_second_factor 와 같은 규칙)
        "duo_used": applies and (required or forced or bool(user.totp_secret) or user.mfa_method == "duo"),
        "policy_required": forced,
        "duo_push": applies and duo.push_available(cfg),
        "recovery_remaining": two_factor.remaining(user),
        "preference": user.mfa_method,
    }


class PreferenceBody(BaseModel):
    method: str | None = None


@router.put("/api/auth/mfa/preference")
async def set_preference(body: PreferenceBody, request: Request, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    method = (body.method or "").strip().lower() or None
    if method not in (None, *mfa.METHODS):
        raise HTTPException(status_code=400, detail="method 는 totp·duo 중 하나입니다")
    if method == "totp" and not user.totp_secret:
        raise HTTPException(status_code=400, detail="먼저 OTP 앱을 등록하십시오")
    if method == "duo" and not await duo.applies(db, user, await duo.get_config(db)):
        raise HTTPException(status_code=400, detail="이 계정에는 Duo 가 적용되지 않습니다")
    # 선택 해제는 OTP 앱이 없는 사용자의 2단계 인증을 해제하는 것과 같으므로 해제와 같은 확인을 요구한다
    await require_recent_mfa_for(request, db, user)
    user.mfa_method = method
    audit.stage_action(db, user.id, "auth.mfa.preference", "user", user.id, {"method": method}, _ip(request))
    await db.commit()
    return {"preference": method}


# ── 로그인 2단계: Duo 시작 ──────────────────────────────


class DuoStartBody(BaseModel):
    temp_token: str
    redirect: str | None = None


@router.post("/api/auth/2fa/duo/start")
@limiter.limit("10/minute")
async def duo_start(request: Request, body: DuoStartBody, response: Response, db: AsyncSession = Depends(get_db)):
    from app.auth.router import load_temp_token, safe_local_redirect

    data, user = await load_temp_token(db, body.temp_token)
    if "duo" not in (data.get("methods") or []):
        raise HTTPException(status_code=400, detail="이 로그인에는 Duo 를 사용할 수 없습니다")
    await two_factor.raise_if_2fa_locked(user.id)
    cfg = await duo.get_config(db, reveal=True)
    if not duo.config_complete(cfg):
        raise HTTPException(status_code=400, detail="Duo 가 설정되어 있지 않습니다")
    try:
        url, state = await duo.start(cfg, user, {
            "purpose": "login",
            "remember_me": bool(data.get("remember_me")),
            "amr": data.get("amr") or ["pwd"],
            "details": data.get("details") or {},
            "break_glass": bool(data.get("break_glass")),
            "tv": user.token_version,
            "redirect": safe_local_redirect(body.redirect or "/"),
        })
    except duo.DuoError as e:
        raise HTTPException(status_code=503, detail=str(e))
    bind_flow(request, response, state)
    return {"auth_url": url}


# ── 콜백(로그인·재인증 공용) ─────────────────────────────


@router.get("/api/auth/duo/callback")
@limiter.limit("20/minute")
async def duo_callback(request: Request, db: AsyncSession = Depends(get_db)):
    q = request.query_params
    state = q.get("state") or ""
    # 이 흐름을 시작한 브라우저인지 확인한다 — 공격자가 Duo 승인까지 마친 콜백 주소를 피해자가 열게 하는 로그인 CSRF 를 차단한다.
    # 불일치하면 state 를 소비하지 않는다. 다른 브라우저에서 완료한 경우와 시간 만료를 구분하여 안내한다
    if not flow_binding.verify(request, FLOW, state):
        logger.warning("[duo] 콜백의 브라우저 불일치")
        return _login_error("browser")
    data = await duo.pop_state(state)
    if not data or data.get("purpose") not in ("login", "stepup"):
        return _login_error("state")
    stepup, redirect = data["purpose"] == "stepup", data.get("redirect") or "/"
    ip = _ip(request)
    user = await db.get(User, data["user_id"])
    if not user or not user.is_active:
        return _login_error("user", redirect)

    async def fail(reason: str) -> RedirectResponse:
        await security_policy.record_2fa_failure(user.id)
        await security_policy.record_failure(await security_policy.get_policy_cached(db), user.username, ip or "")
        await audit.log_action(db, user.id, "auth.duo.fail", "user", user.id,
                               {"purpose": data["purpose"], "reason": reason}, ip)
        left = await security_policy.remaining_2fa_attempts(user.id)
        if not stepup:
            return _login_error(reason, redirect, left)
        return _redirect(f"{redirect}{'&' if '?' in redirect else '?'}stepup_error={quote(reason)}&remaining={left}")

    if q.get("error"):
        return await fail("error")          # Duo 화면에서 취소했거나 Duo 가 오류를 반환했다
    try:
        token = await duo.finish(await duo.get_config(db, reveal=True), data, q.get("duo_code") or q.get("code") or "")
    except duo.DuoError as e:
        return await fail(e.reason)
    factor = duo.token_factor(token)
    resp = _redirect(redirect)

    if stepup:
        # 재인증을 시작한 세션에만 기록한다. 그 사이에 다른 계정으로 로그인했거나 세션이 종료되었으면 거부한다
        if data["sid"] != current_sid(request) or not await record(
                request, db, user, data["sid"], "duo", ["duo", *mfa.duo_factor_amr(factor), "mfa"], response=resp,
                details={"factor": factor or ""}):
            return _login_error("session", redirect)
        await security_policy.clear_2fa_failures(user.id)
        return resp

    if data.get("tv") != user.token_version:
        return _login_error("session", redirect)      # 진행 중에 비밀번호 변경·강제 로그아웃이 있었다
    from app.auth.router import finalize_login

    await security_policy.clear_2fa_failures(user.id)
    return await finalize_login(request, db, user, remember_me=bool(data.get("remember_me")),
                                amr=mfa.login_amr(data["amr"], "duo", mfa.duo_factor_amr(factor)), response=resp,
                                details={"method": "duo", **(data.get("details") or {})}, break_glass=bool(data.get("break_glass")))


# ── 관리: Duo 2단계 ─────────────────────────────────────


class DuoConfigBody(BaseModel):
    enabled: bool | None = None
    client_id: str | None = None
    client_secret: str | None = None
    clear_client_secret: bool | None = None
    api_host: str | None = None
    scope: str | None = None
    groups: list[str] | None = None
    mode: str | None = None
    failmode: str | None = None
    username_attr: str | None = None
    break_glass: list[str] | None = None
    auth_api_ikey: str | None = None
    auth_api_skey: str | None = None
    clear_auth_api_skey: bool | None = None


async def _config_out(db, cfg: dict) -> dict:
    usable = await duo.usable_break_glass(db, cfg)
    return {
        **duo.public_config(cfg),
        # 저장 후 정지·삭제되어 더 이상 사용할 수 없는 비상 계정
        "break_glass_unusable": [n for n in cfg["break_glass"] if n not in usable],
    }


@router.get("/api/admin/auth/duo")
async def admin_get(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _config_out(db, await duo.get_config(db))


@router.put("/api/admin/auth/duo")
async def admin_put(body: DuoConfigBody, request: Request, admin: User = Depends(require_admin),
                    db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, admin)
    before = await duo.get_config(db)
    try:
        changed = await duo.set_config(db, body.model_dump(exclude_none=True))
        await db.flush()
        after = await duo.get_config(db, reveal=True)
        # 비상 계정은 비밀번호 로그인의 차단과 공용이므로 함께 확인한다
        reason = await duo.check_enable_safety(db, after) or await external_idp.block_problem(db)
    except ValueError as e:
        reason = str(e)
    if reason:
        await db.rollback()
        raise HTTPException(status_code=400, detail=reason)
    audit.stage_action(
        db, admin.id, "settings.duo.update", "settings", "duo",
        {"keys": sorted(set(changed)), **{k: after[k] for k in ("enabled", "mode", "failmode", "scope")}}, _ip(request),
    )
    await db.commit()
    security_policy.invalidate_cache()

    def opened(cfg: dict) -> bool:
        return cfg["enabled"] and cfg["failmode"] == "open"

    if opened(after) and not opened(before):
        # 장애 시 2단계 없이 로그인하는 경로를 여는 결정이므로 다른 관리자 전원에게 알린다
        mfa.notify_admins(
            "Duo 장애 시 정책이 '통과'로 저장되었습니다",
            f"관리자 {admin.username} 이(가) Duo 연결 실패 시의 정책을 '통과'로 저장했습니다. Duo 에 연결할 수 없는 동안 OTP 앱이 없는 "
            "적용 대상 사용자는 비밀번호만으로 로그인합니다. 의도한 변경이 아니면 관리 › 로그인·보안 › 2단계 인증에서 '차단'으로 변경하십시오.",
            admin.id,
        )
    return await _config_out(db, after)


@router.post("/api/admin/auth/duo/test")
@limiter.limit("10/minute")
async def admin_test(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    ok, message = await duo.health_check(await duo.get_config(db, reveal=True))
    return {"ok": ok, "message": message}


@router.get("/api/admin/auth/duo/impact")
async def admin_impact(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Duo 를 끄기 전에 표시할 영향 — OTP 앱이 없는 적용 대상 사용자 수.

    duo_only_users      끄면 비밀번호만으로 로그인하게 되는 사용자(아래 forced_totp_setup 포함)
    forced_totp_setup   그 가운데 2단계 필수 정책의 대상이라 다음 로그인 시 OTP 앱을 등록해야 하는 사용자
    """
    cfg = await duo.get_config(db)
    users = (await db.execute(
        select(User).where(User.is_active.is_(True), User.totp_secret.is_(None))
    )).scalars().all()
    scoped = await duo.scoped_user_ids(db, [u.id for u in users], cfg)
    pol = await security_policy.get_policy_cached(db)
    only = [u for u in users if u.id in scoped and not duo.is_break_glass(cfg, u)]
    return {"duo_only_users": len(only),
            "forced_totp_setup": sum(1 for u in only if security_policy.totp_required_for(pol, u))}


@router.get("/api/admin/auth/duo/break-glass")
async def admin_break_glass(admin: User = Depends(require_admin)):
    """비상 계정의 최근 로그인. 세션 종료는 POST /api/admin/sessions/{sid}/revoke 를 사용한다."""
    return {"items": await mfa.recent_break_glass()}


# ── 관리: Duo 관리 API ──────────────────────────────────


class DuoAdminBody(BaseModel):
    ikey: str | None = None
    skey: str | None = None
    api_host: str | None = None
    collect_enabled: bool | None = None
    interval_minutes: int | None = None
    deprovision_action: str | None = None


def _bad_gateway(e: Exception) -> HTTPException:
    return HTTPException(status_code=502, detail=f"Duo 관리 API 오류: {e}")


async def _target(db, user_id: str) -> User:
    target = await db.get(User, user_id)
    if not target:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다")
    return target


@router.get("/api/admin/auth/duo-admin")
async def duo_admin_get(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return {**duo_admin.public_config(await duo_admin.get_config(db)), "collector": await duo_admin.read_status()}


@router.put("/api/admin/auth/duo-admin")
async def duo_admin_put(body: DuoAdminBody, request: Request, admin: User = Depends(require_admin),
                        db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, admin)
    try:
        changed = await duo_admin.set_config(db, body.model_dump(exclude_none=True))
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    audit.stage_action(db, admin.id, "settings.duo_admin.update", "settings", "duo_admin",
                       {"keys": sorted(changed)}, _ip(request))
    await db.commit()
    return await duo_admin_get(admin, db)


@router.post("/api/admin/auth/duo-admin/test")
@limiter.limit("10/minute")
async def duo_admin_test(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    ok, message = await duo_admin.test(await duo_admin.get_config(db, reveal=True))
    return {"ok": ok, "message": message}


@router.get("/api/admin/auth/duo-admin/users")
@limiter.limit("20/minute")
async def duo_admin_users(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """사용자별 등록 상태. 워크스페이스의 잠금은 workspace_locked_seconds, Duo 의 잠금은 status "locked out" 이다."""
    return await duo_admin.users_status(db)


class UnlockBody(BaseModel):
    kind: str   # workspace | duo


@router.post("/api/admin/auth/duo-admin/users/{user_id}/unlock")
async def duo_admin_unlock(user_id: str, body: UnlockBody, request: Request, admin: User = Depends(require_admin),
                           db: AsyncSession = Depends(get_db)):
    """잠금 해제 — workspace(2단계 연속 실패) 또는 duo(Duo 사용자의 상태를 active 로 변경)."""
    await require_recent_mfa_for(request, db, admin)
    target = await _target(db, user_id)
    if body.kind == "workspace":
        await security_policy.clear_2fa_failures(target.id)
    elif body.kind == "duo":
        try:
            await duo_admin.activate(db, target)
        except duo_admin.DuoAdminError as e:
            raise _bad_gateway(e)
    else:
        raise HTTPException(status_code=400, detail="kind 는 workspace·duo 중 하나입니다")
    await audit.log_action(db, admin.id, f"auth.unlock.{body.kind}", "user", target.id,
                           {"username": target.username}, _ip(request))
    return {"ok": True}


@router.post("/api/admin/auth/duo-admin/collect")
@limiter.limit("2/minute")
async def duo_admin_collect(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """즉시 한 번 수집한다(Duo 인증 로그 API 는 분당 2회로 제한된다)."""
    return await duo_admin.collect_once(db)


@router.post("/api/admin/auth/duo-admin/users/{user_id}/enroll")
@limiter.limit("30/minute")
async def duo_admin_enroll(user_id: str, request: Request, admin: User = Depends(require_admin),
                           db: AsyncSession = Depends(get_db)):
    target = await _target(db, user_id)
    try:
        sent_to = await duo_admin.enroll(db, target)
    except duo_admin.DuoAdminError as e:
        raise _bad_gateway(e)
    await audit.log_action(db, admin.id, "duo.user.enroll", "user", target.id, {"username": target.username}, _ip(request))
    return {"ok": True, "sent_to": sent_to}


@router.post("/api/admin/auth/duo-admin/enroll-unregistered")
@limiter.limit("2/minute")
async def duo_admin_enroll_all(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """Duo 에 등록되지 않은 적용 대상 사용자 전원에게 등록 메일을 보낸다."""
    st = await duo_admin.users_status(db)
    if st["error"]:
        # 조회하지 못한 사용자는 미등록으로 보이므로 이미 등록한 사용자에게도 발송하게 된다
        raise _bad_gateway(Exception(st["error"]))
    sent = failed = 0
    for row in st["users"]:
        if row["in_scope"] and not row["in_duo"]:
            try:
                await duo_admin.enroll(db, await _target(db, row["user_id"]))
                sent += 1
            except duo_admin.DuoAdminError:
                failed += 1
    await audit.log_action(db, admin.id, "duo.user.enroll_bulk", "duo", None, {"sent": sent, "failed": failed}, _ip(request))
    return {"sent": sent, "failed": failed}
