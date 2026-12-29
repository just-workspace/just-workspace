"""외부 IdP 로그인 API(app/auth/external_idp.py).

공개
  GET    /api/auth/login-options            로그인 화면의 IdP 목록, 비밀번호 로그인의 차단 여부, SAML 단일 로그아웃의 사용 여부
  GET    /api/auth/idp/{id}/start           IdP 로 이동하는 로그인
  GET    /api/auth/idp/{id}/callback        IdP 에서 돌아오는 주소. 로그인·연결·재인증·시험이 공용한다
  GET    /api/auth/idp/pending/{handle}     워크스페이스의 2단계가 남은 로그인의 임시 토큰(한 번만)
사용자
  GET    /api/auth/idp/links                연결된 외부 계정
  POST   /api/auth/idp/links/{id}           연결 시작 — IdP 의 주소를 반환한다
  DELETE /api/auth/idp/links/{id}           연결 해제
  POST   /api/auth/stepup/idp               IdP 에 다시 로그인하는 재인증 시작
관리
  /api/admin/auth/idp                       목록·추가·수정·삭제·템플릿·발급자 확인·시험 로그인
  /api/admin/auth/local-login               비밀번호 로그인의 차단과 비상 계정
  /api/admin/users/{id}/idp-links           사용자의 연결된 외부 계정 조회·해제

연결·재인증·시험은 로그인된 세션에서 POST 로 시작한다. GET 으로 시작하면 공격자가 피해자의 브라우저를 자신의 IdP 계정으로 로그인시킨 후
이 주소로 이동시키는 것만으로 공격자의 IdP 계정이 피해자의 계정에 연결된다(SameSite=Lax 쿠키는 최상위 GET 이동에 포함된다).
콜백의 실패는 화면으로 돌려보낸다 — 로그인은 /login?idp_error=<코드>, 연결은 시작한 화면에 idp_error, 재인증은 stepup_error.
"""

# from __future__ import annotations 를 사용하지 않는다 — FastAPI 가 본문 모델을 쿼리로 인식한다(internal_router.py 참고)
import logging
from datetime import datetime, timezone
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth import duo, flow_binding, idp_templates, two_factor
from app.auth import external_idp as idp
from app.auth import sessions as sess_mod
from app.auth.admin_guard import require_admin
from app.auth.deps import get_current_user
from app.auth.stepup import current_sid, record, require_recent_mfa_for, user_methods
from app.db.models import ExternalIdentity, User
from app.db.session import get_db
from app.rate_limit import limiter
from app.setup import config_store
from app.zones import zone_installed

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])

FLOW = "idp"
FLOW_PATH = "/api/auth/idp/"
ADMIN_PAGE = "/admin/security/sources"


def _ip(request: Request) -> str | None:
    return sess_mod.client_ip(request) or None


def _redirect(url: str) -> RedirectResponse:
    return RedirectResponse(url, status_code=302, headers={"Cache-Control": "no-store"})


def _with_param(path: str, key: str, value: str) -> RedirectResponse:
    return _redirect(f"{path}{'&' if '?' in path else '?'}{key}={quote(value)}")


def _login_page(key: str, value: str, redirect: str) -> RedirectResponse:
    tail = f"&redirect={quote(redirect, safe='')}" if redirect != "/" else ""
    return _redirect(f"/login?{key}={quote(value)}{tail}")


def _back(data: dict, code: str) -> RedirectResponse:
    """실패를 시작한 화면에 알린다."""
    if data["purpose"] == "login":
        return _login_page("idp_error", code, data["redirect"])
    return _with_param(data["redirect"], "stepup_error" if data["purpose"] == "stepup" else "idp_error", code)


# ── 로그인 ──────────────────────────────────────────────


@router.get("/api/auth/login-options")
async def login_options(db: AsyncSession = Depends(get_db)):
    return {
        "idps": [{"id": p["id"], "name": p["name"]} for p in await idp.list_providers(db) if p["enabled"]],
        "local_login_disabled": await config_store.get_bool(db, idp.LOCAL_LOGIN_KEY),
        "saml_slo": zone_installed("sso") and await config_store.get_bool(db, "sso.saml.slo"),
    }


@router.get("/api/auth/idp/{pid}/start")
@limiter.limit("20/minute")
async def start_login(request: Request, pid: str, redirect: str = "/", remember: bool = False, reauth: bool = False,
                      db: AsyncSession = Depends(get_db)):
    from app.auth.router import safe_local_redirect

    redirect = safe_local_redirect(redirect)
    p = await idp.get_provider(db, pid)
    if not p or not p["enabled"]:
        return _login_page("idp_error", "unknown", redirect)
    try:
        url, state = await idp.start(p, {"purpose": "login", "redirect": redirect, "remember": remember},
                                     reauth=reauth or _reauth_requested(redirect))
    except idp.IdpError as e:
        logger.warning("[idp] 로그인을 시작하지 못함 provider=%s: %s", pid, e)
        return _login_page("idp_error", "unavailable", redirect)
    resp = _redirect(url)
    flow_binding.bind(request, resp, FLOW, state, path=FLOW_PATH, ttl=idp.STATE_TTL)
    return resp


def _reauth_requested(redirect: str) -> bool:
    """연동 앱이 재로그인(prompt=login·max_age)을 요구하여 표시한 로그인인지 여부. 인가 엔드포인트는 복귀 주소에 기준 시각(_la)을 추가한다.

    화면이 전달하는 reauth 에만 의존하면 주소를 수정하여 IdP 의 기존 세션으로 요구를 충족할 수 있다.
    """
    u = urlsplit(redirect)
    return u.path == "/oauth/authorize" and "_la" in parse_qs(u.query)


async def _start_from_session(request: Request, response: Response, db, pid: str, user: User, purpose: str, back: str) -> dict:
    """로그인된 세션에서 시작하는 흐름(연결·재인증·시험). 콜백에서 같은 사용자와 같은 세션인지 확인한다."""
    from app.auth.router import safe_local_redirect

    sid = current_sid(request)
    if not sid:
        raise HTTPException(status_code=400, detail="웹 로그인 세션에서만 사용할 수 있습니다")
    p = await idp.get_provider(db, pid)
    if not p or not (p["enabled"] or purpose == "test"):
        raise HTTPException(status_code=404, detail="등록된 IdP 가 없습니다")
    try:
        url, state = await idp.start(p, {"purpose": purpose, "redirect": safe_local_redirect(back), "user_id": user.id, "sid": sid},
                                     reauth=purpose == "stepup")
    except idp.IdpError as e:
        raise HTTPException(status_code=503, detail=str(e))
    flow_binding.bind(request, response, FLOW, state, path=FLOW_PATH, ttl=idp.STATE_TTL)
    return {"auth_url": url}


@router.get("/api/auth/idp/{pid}/callback")
@limiter.limit("30/minute")
async def callback(request: Request, pid: str, db: AsyncSession = Depends(get_db)):
    q = request.query_params
    state = q.get("state") or ""
    # 이 흐름을 시작한 브라우저인지 확인한다. 불일치하면 state 를 소비하지 않는다(app/auth/flow_binding.py)
    if not flow_binding.verify(request, FLOW, state):
        logger.warning("[idp] 콜백의 브라우저 불일치 provider=%s", pid)
        return _login_page("idp_error", "browser", "/")
    data = await idp.pop_state(state)
    if not data or data["provider"] != pid:
        return _login_page("idp_error", "state", "/")

    async def fail(reason: str, message: str = "", **details) -> RedirectResponse:
        await db.rollback()
        logger.warning("[idp] 실패 provider=%s purpose=%s reason=%s %s", pid, data["purpose"], reason, message)
        await audit.log_action(db, data.get("user_id"), "auth.idp.fail", "idp", pid,
                               {"purpose": data["purpose"], "reason": reason, **details}, _ip(request))
        if data["purpose"] == "test":
            h = await idp.put_once("test", {"ok": False, "provider": pid, "user_id": data["user_id"], "reason": reason,
                                            "message": message}, ttl=600)
            return _with_param(ADMIN_PAGE, "idp_test", h)
        return _back(data, reason)

    user = None
    if data["purpose"] != "login":
        user = await db.get(User, data["user_id"])
        if user is None or not user.is_active or current_sid(request) != data["sid"] or await sess_mod.get_session(data["sid"]) is None:
            return await fail("session")
    if q.get("error"):
        return await fail("denied", error=str(q["error"])[:64])
    p = await idp.get_provider(db, pid, with_secret=True)
    if not p or not (p["enabled"] or data["purpose"] == "test"):
        return await fail("unknown")
    try:
        claims = await idp.verify_id_token(p, await idp.exchange(p, q.get("code") or "", data["verifier"]), data["nonce"])
    except idp.IdpError as e:
        return await fail(e.reason, str(e))
    s = idp.summarize(p, claims)
    if data["reauth"] and not idp.reauthenticated(data, claims):
        # IdP 가 prompt=login 을 지원하지 않거나 기존 세션을 사용했다. 추측할 값이 없으므로 실패 횟수에는 집계하지 않는다
        return await fail("not_reauthenticated")

    if data["purpose"] == "test":
        return await _finish_test(db, p, s, data)
    if data["purpose"] == "link":
        return await _finish_link(request, db, p, s, data, user, fail)
    if data["purpose"] == "stepup":
        return await _finish_stepup(request, db, p, s, data, user, fail)
    return await _finish_login(request, db, p, s, data, fail)


async def _finish_login(request, db, p, s, data, fail):
    from app.auth.router import begin_second_factor, finalize_login

    try:
        try:
            user, how = await idp.resolve_user(db, p, s)
        except IntegrityError:
            # 같은 사용자의 첫 로그인이 동시에 처리되었다. 먼저 저장된 계정을 사용한다
            await db.rollback()
            user, how = await idp.resolve_user(db, p, s)
    except idp.Refused as e:
        return await fail(e.reason, sub=s["sub"][:64])
    if not user.is_active:
        return await fail("inactive", username=user.username)
    await idp.sync_groups(db, p, user, s)
    link = (await db.execute(select(ExternalIdentity).where(
        ExternalIdentity.provider_id == p["id"], ExternalIdentity.subject == s["sub"]))).scalar_one()
    link.last_login_at = datetime.now(timezone.utc)
    if how == "email":
        audit.stage_action(db, None, "auth.idp.link", "user", user.id,
                           {"username": user.username, "provider": p["id"], "how": how}, _ip(request))
    await db.commit()

    amr = idp.session_amr(p, s)
    details = {"idp": p["id"], "how": how}
    if "mfa" in amr:
        return await finalize_login(request, db, user, remember_me=data["remember"], amr=amr, details=details,
                                    response=_redirect(data["redirect"]))
    plan, challenge = await begin_second_factor(request, db, user, remember_me=data["remember"], primary_amr=amr, details=details)
    if plan["failclosed"]:
        return _login_page("duo_error", "unavailable", data["redirect"])
    if challenge:
        return _login_page("pending", await idp.put_once("pending", challenge), data["redirect"])
    notice = plan["notice"]
    return await finalize_login(
        request, db, user, remember_me=data["remember"], amr=amr, details=details, break_glass=plan["break_glass"],
        response=_login_page("notice", notice, data["redirect"]) if notice else _redirect(data["redirect"]),
    )


@router.get("/api/auth/idp/pending/{handle}")
@limiter.limit("20/minute")
async def take_pending(request: Request, handle: str):
    data = await idp.take_once("pending", handle)
    if not data:
        raise HTTPException(status_code=404, detail="만료되었거나 이미 사용한 요청입니다. 다시 로그인하십시오")
    return data


# ── 연결된 외부 계정 ────────────────────────────────────


class ReturnTo(BaseModel):
    return_to: str = "/settings/security"


async def _can_unlink(db, user: User, link: dict) -> bool:
    """다른 로그인 수단이 있고, 관리자가 IdP 로그인을 강제하지 않은 경우에만 본인이 해제할 수 있다."""
    if link["enabled"] and link["block_local_password"]:
        return False
    if user.auth_source == "ldap":
        return True
    return bool(user.password_hash) and await idp.local_password_state(db, user) != "blocked"


@router.get("/api/auth/idp/links")
async def my_links(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    links = await idp.user_links(db, user.id)
    linked = {lk["provider_id"] for lk in links}
    return {
        "links": [{**lk, "can_unlink": await _can_unlink(db, user, lk)} for lk in links],
        "available": [{"id": p["id"], "name": p["name"]} for p in await idp.list_providers(db)
                      if p["enabled"] and p["id"] not in linked],
    }


@router.post("/api/auth/idp/links/{pid}")
@limiter.limit("10/minute")
async def link_start(request: Request, pid: str, body: ReturnTo, response: Response, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, user)
    return await _start_from_session(request, response, db, pid, user, "link", body.return_to)


async def _finish_link(request, db, p, s, data, user, fail):
    if not s["sub"]:
        return await fail("no_subject")
    if (dc := idp.domain_check(p, s)) != "ok":
        return await fail(dc)
    rows = (await db.execute(select(ExternalIdentity).where(
        ExternalIdentity.provider_id == p["id"],
        (ExternalIdentity.subject == s["sub"]) | (ExternalIdentity.user_id == user.id)))).scalars().all()
    if any(r.user_id != user.id for r in rows):
        return await fail("linked_elsewhere")
    if any(r.subject != s["sub"] for r in rows):
        return await fail("already_linked")
    if not rows:
        db.add(ExternalIdentity(user_id=user.id, provider_id=p["id"], subject=s["sub"], email=s["email"] or None))
        audit.stage_action(db, user.id, "auth.idp.link", "user", user.id,
                           {"username": user.username, "provider": p["id"], "how": "self"}, _ip(request))
        try:
            await db.commit()
        except IntegrityError:
            return await fail("linked_elsewhere")
    return _with_param(data["redirect"], "idp_linked", p["id"])


@router.delete("/api/auth/idp/links/{pid}")
async def unlink(pid: str, request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, user)
    link = next((lk for lk in await idp.user_links(db, user.id) if lk["provider_id"] == pid), None)
    if link is None:
        raise HTTPException(status_code=404, detail="연결된 계정이 없습니다")
    if not await _can_unlink(db, user, link):
        raise HTTPException(status_code=400, detail="다른 로그인 수단이 없거나 관리자가 이 IdP 로그인을 지정하여 해제할 수 없습니다. 관리자에게 요청하십시오")
    row = (await db.execute(select(ExternalIdentity).where(
        ExternalIdentity.user_id == user.id, ExternalIdentity.provider_id == pid))).scalar_one()
    await db.delete(row)
    audit.stage_action(db, user.id, "auth.idp.unlink", "user", user.id, {"username": user.username, "provider": pid}, _ip(request))
    await db.commit()
    return {"ok": True}


# ── 재인증 ──────────────────────────────────────────────


class StepupIdpBody(BaseModel):
    provider_id: str
    return_to: str = "/"


@router.post("/api/auth/stepup/idp")
@limiter.limit("10/minute")
async def stepup_start(request: Request, body: StepupIdpBody, response: Response, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    """다른 확인 수단이 없는 계정의 재인증 — 연결된 IdP 에 다시 로그인한다."""
    await two_factor.raise_if_2fa_locked(user.id)
    if body.provider_id not in {i["id"] for i in (await user_methods(db, user))["idps"]}:
        raise HTTPException(status_code=400, detail="이 계정에서 사용할 수 없는 확인 방법입니다")
    return await _start_from_session(request, response, db, body.provider_id, user, "stepup", body.return_to)


async def _finish_stepup(request, db, p, s, data, user, fail):
    linked = (await db.execute(select(ExternalIdentity.id).where(
        ExternalIdentity.provider_id == p["id"], ExternalIdentity.subject == s["sub"],
        ExternalIdentity.user_id == user.id))).first()
    if not s["sub"] or linked is None:
        return await fail("not_linked")
    amr = idp.session_amr(p, s)
    resp = _redirect(data["redirect"])
    # IdP 의 2단계를 인정하는 경우에만 2단계 인증으로 기록한다. 그 외에는 비밀번호 재확인과 같은 수준이다
    if not await record(request, db, user, data["sid"], "idp", amr if "mfa" in amr else [], response=resp,
                        details={"provider": p["id"], "amr": s["amr"]}):
        return await fail("session")
    return resp


# ── 관리: 외부 IdP ──────────────────────────────────────


class IdpBody(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    template: str | None = None
    template_params: dict[str, str] | None = None
    overrides: list[str] | None = None
    issuer: str | None = None
    client_id: str | None = None
    client_secret: str | None = None
    scopes: str | None = None
    token_auth_method: str | None = None
    subject_claim: str | None = None
    email_claim: str | None = None
    email_verified_claim: str | None = None
    name_claim: str | None = None
    username_claim: str | None = None
    groups_claim: str | None = None
    allowed_domains: list[str] | None = None
    group_map: dict[str, str] | None = None
    jit: bool | None = None
    jit_mailbox: bool | None = None
    link_by_email: bool | None = None
    trust_email: bool | None = None
    block_local_password: bool | None = None
    trust_mfa: bool | None = None
    mfa_method: str | None = None
    mfa_amr: list[str] | None = None
    mfa_acr: list[str] | None = None
    # 연결된 계정이 있는 상태에서 발급자나 고유 ID 클레임을 변경할 때: keep | reset
    links: str | None = None


class IdpCreateBody(IdpBody):
    id: str


async def _stats(db) -> dict[str, dict]:
    rows = (await db.execute(
        select(ExternalIdentity.provider_id, func.count(ExternalIdentity.id), func.max(ExternalIdentity.last_login_at))
        .group_by(ExternalIdentity.provider_id))).all()
    # 연결이 해제되면 로그인할 수 없게 되는 계정(로컬 비밀번호와 디렉터리 비밀번호가 없음)
    only = dict((await db.execute(
        select(ExternalIdentity.provider_id, func.count(ExternalIdentity.id)).join(User, User.id == ExternalIdentity.user_id)
        .where(User.password_hash.is_(None), User.auth_source != "ldap").group_by(ExternalIdentity.provider_id))).all())
    return {pid: {"linked": n, "idp_only": only.get(pid, 0), "last_login_at": at.isoformat() if at else None} for pid, n, at in rows}


async def _provider_out(db, pid: str) -> dict:
    empty = {"linked": 0, "idp_only": 0, "last_login_at": None}
    return {**idp.public_provider(await idp.get_provider(db, pid)), **(await _stats(db)).get(pid, empty)}


async def _save(db, request, admin: User, body: dict, *, create: bool) -> dict:
    await require_recent_mfa_for(request, db, admin)
    pid = str(body["id"]).strip().lower()
    try:
        changed = await idp.save_provider(db, body, create=create)
        await db.flush()
        if problem := await idp.block_problem(db):
            raise ValueError(problem)
    except idp.LinksAffected as e:
        await db.rollback()
        raise HTTPException(status_code=409, detail={"code": "links_affected", "count": e.count, "message": str(e)})
    except LookupError as e:
        await db.rollback()
        raise HTTPException(status_code=404, detail=str(e))
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    audit.stage_action(db, admin.id, "settings.idp.create" if create else "settings.idp.update", "idp", pid,
                       {"keys": changed}, _ip(request))
    await db.commit()
    return await _provider_out(db, pid)


@router.get("/api/admin/auth/idp")
async def admin_list(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return {
        "providers": [await _provider_out(db, p["id"]) for p in await idp.list_providers(db)],
        "templates": idp_templates.IDP_TEMPLATES,
        "redirect_uri_format": idp.redirect_uri("{id}"),
    }


@router.post("/api/admin/auth/idp", status_code=201)
async def admin_create(body: IdpCreateBody, request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await _save(db, request, admin, body.model_dump(exclude_none=True), create=True)


@router.put("/api/admin/auth/idp/{pid}")
async def admin_update(pid: str, body: IdpBody, request: Request, admin: User = Depends(require_admin),
                       db: AsyncSession = Depends(get_db)):
    return await _save(db, request, admin, {**body.model_dump(exclude_none=True), "id": pid}, create=False)


@router.delete("/api/admin/auth/idp/{pid}")
async def admin_delete(pid: str, request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, admin)
    removed = await idp.delete_provider(db, pid)
    if removed is None:
        raise HTTPException(status_code=404, detail="등록된 IdP 가 없습니다")
    await db.flush()
    if problem := await idp.block_problem(db):
        await db.rollback()
        raise HTTPException(status_code=400, detail=problem)
    audit.stage_action(db, admin.id, "settings.idp.delete", "idp", pid, {"links_removed": removed}, _ip(request))
    await db.commit()
    return {"ok": True, "links_removed": removed}


class DiscoverBody(BaseModel):
    issuer: str


@router.post("/api/admin/auth/idp/discover")
@limiter.limit("20/minute")
async def admin_discover(request: Request, body: DiscoverBody, admin: User = Depends(require_admin)):
    try:
        return {"ok": True, **await idp.inspect_issuer(body.issuer)}
    except (ValueError, idp.IdpError) as e:
        return {"ok": False, "message": str(e)}


@router.post("/api/admin/auth/idp/{pid}/test")
@limiter.limit("10/minute")
async def admin_test(request: Request, pid: str, response: Response, admin: User = Depends(require_admin),
                     db: AsyncSession = Depends(get_db)):
    return await _start_from_session(request, response, db, pid, admin, "test", ADMIN_PAGE)


async def _finish_test(db, p, s, data):
    """시험 로그인 — 계정을 만들거나 연결하지 않고, 실제 로그인의 결과를 표시한다."""
    try:
        user, how = await idp.resolve_user(db, p, s, dry_run=True)
        refused = None
    except idp.Refused as e:
        user, how, refused = None, None, e.reason
    result = {
        "ok": True, "provider": p["id"], "user_id": data["user_id"], "claims": s, "how": how, "refused": refused,
        "username": user.username if user else None, "active": user.is_active if user else None,
        "groups": await idp.sync_groups(db, p, user, s, dry_run=True),
        "mfa_evidence": idp.mfa_evidence(p, s), "trust_mfa": p["trust_mfa"], "mfa_method": p["mfa_method"],
    }
    await db.rollback()
    return _with_param(ADMIN_PAGE, "idp_test", await idp.put_once("test", result, ttl=600))


@router.get("/api/admin/auth/idp/test/{handle}")
async def admin_test_result(handle: str, admin: User = Depends(require_admin)):
    data = await idp.take_once("test", handle)
    if not data or data.pop("user_id") != admin.id:
        raise HTTPException(status_code=404, detail="시험 결과가 만료되었습니다. 다시 시험하십시오")
    return data


# ── 관리: 사용자의 외부 계정 연결 ───────────────────────


@router.get("/api/admin/users/{user_id}/idp-links")
async def admin_user_links(user_id: str, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return {"links": await idp.user_links(db, user_id)}


@router.delete("/api/admin/users/{user_id}/idp-links/{pid}")
async def admin_unlink(user_id: str, pid: str, request: Request, admin: User = Depends(require_admin),
                       db: AsyncSession = Depends(get_db)):
    """본인이 해제할 수 없는 연결(다른 로그인 수단이 없거나 비밀번호 로그인이 차단된 계정)을 관리자가 해제한다. 세션은 종료하지 않는다."""
    await require_recent_mfa_for(request, db, admin)
    row = (await db.execute(select(ExternalIdentity).where(
        ExternalIdentity.user_id == user_id, ExternalIdentity.provider_id == pid))).scalar_one_or_none()
    user = await db.get(User, user_id)
    if row is None or user is None:
        raise HTTPException(status_code=404, detail="연결된 계정이 없습니다")
    await db.delete(row)
    audit.stage_action(db, admin.id, "auth.idp.unlink", "user", user_id, {"username": user.username, "provider": pid}, _ip(request))
    await db.commit()
    return {"ok": True}


# ── 관리: 비밀번호 로그인의 차단과 비상 계정 ────────────


class LocalLoginBody(BaseModel):
    disabled: bool | None = None
    break_glass: list[str] | None = None


@router.get("/api/admin/auth/local-login")
async def local_login_get(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    names = (await duo.get_config(db))["break_glass"]
    usable = await idp.usable_break_glass_admins(db)
    return {
        "disabled": await config_store.get_bool(db, idp.LOCAL_LOGIN_KEY),
        # 비상 계정은 Duo 설정과 공용이다
        "break_glass": names,
        "break_glass_unusable": [n for n in names if n not in usable],
    }


@router.put("/api/admin/auth/local-login")
async def local_login_put(body: LocalLoginBody, request: Request, admin: User = Depends(require_admin),
                          db: AsyncSession = Depends(get_db)):
    await require_recent_mfa_for(request, db, admin)
    if body.disabled is not None:
        await config_store.set(db, idp.LOCAL_LOGIN_KEY, "true" if body.disabled else "false")
    if body.break_glass is not None:
        await duo.set_config(db, {"break_glass": body.break_glass})
    await db.flush()
    problem = await idp.block_problem(db) or await duo.check_enable_safety(db, await duo.get_config(db, reveal=True))
    if problem:
        await db.rollback()
        raise HTTPException(status_code=400, detail=problem)
    audit.stage_action(db, admin.id, "settings.local_login.update", "settings", "local_login",
                       body.model_dump(exclude_none=True), _ip(request))
    await db.commit()
    return await local_login_get(admin, db)
