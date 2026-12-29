"""관리 › 로그인·보안 › SSO 앱 — 등록부(app/auth/sso_apps.py)와 서명 키.

  GET    /api/admin/sso/apps                       등록부, .env, 내장, 동적 등록 클라이언트의 목록
  GET    /api/admin/sso/templates                  템플릿, 상대 서비스에 입력할 주소, SAML 서명 인증서
  POST   /api/admin/sso/apps                       등록. Client Secret 은 이 응답에서만 반환한다. 같은 템플릿의 앱이 있으면 409
  PUT    /api/admin/sso/apps/{id}                  수정
  DELETE /api/admin/sso/apps/{id}                  삭제. .env 에 원본이 남아 있으면 409. dynamic:<client_id> 는 동적 등록 클라이언트
  POST   /api/admin/sso/apps/{id}/secret           Client Secret 재발급. 이전 값은 즉시 무효가 된다
  POST   /api/admin/sso/apps/{id}/check            설정과 접근 허용 그룹의 점검
  POST   /api/admin/sso/import                     .env 의 항목을 등록부로 옮긴다
  GET    /api/admin/sso/keys                       OIDC 서명 키와 SAML 서명 인증서
  POST   /api/admin/sso/keys/{prepublish|promote|revoke}   다음 키 미리 게시, 즉시 교체, 전체 폐기(유출 대응)
  GET|PUT /api/admin/sso/settings                  SAML 2단계 인증 등급의 발급, 단일 로그아웃
"""

# from __future__ import annotations 를 사용하지 않는다 — FastAPI 가 본문 모델을 쿼리로 인식한다(internal_router.py 참고)
import base64
import hashlib
import re
from typing import Literal
from urllib.parse import quote

import httpx
from cryptography import x509
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth import jwks, sso_apps
from app.auth import sessions as sess_mod
from app.auth.admin_guard import require_admin
from app.auth.stepup import require_recent_mfa_for
from app.config import get_settings
from app.db.models import SsoApp, User
from app.db.session import get_db
from app.setup import config_store
from app.zones import zone_installed

router = APIRouter(prefix="/api/admin/sso", tags=["admin"])


def _ip(request: Request) -> str | None:
    return sess_mod.client_ip(request) or None


async def require_fresh_admin(request: Request, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)) -> User:
    """변경 작업용. 관리 API 를 재인증 대상에서 제외한 설정(auth.stepup.admin=false)에서도 로그인에 관련된 변경에는 재인증을 요구한다."""
    await require_recent_mfa_for(request, db, admin)
    return admin


class AppBody(BaseModel):
    name: str | None = None
    enabled: bool | None = None
    allowed_groups: list[str] | None = None
    # OIDC
    redirect_uris: list[str] | None = None
    post_logout_redirect_uris: list[str] | None = None
    scopes: list[str] | None = None
    skip_consent: bool | None = None
    backchannel_logout_uri: str | None = None
    # SAML
    acs_url: str | None = None
    slo_url: str | None = None
    cert: str | None = None
    name_id_format: str | None = None
    attribute_map: dict[str, str] | None = None
    want_authn_requests_signed: bool | None = None
    allow_idp_initiated: bool | None = None
    honor_login_hint: bool | None = None
    mfa_authn_context: str | None = None
    strict_authn_context: bool | None = None


class CreateBody(AppBody):
    template: str
    client_id: str | None = None
    public: bool = False
    entity_id: str | None = None
    # 같은 템플릿의 앱이 이미 있어도 새로 등록한다
    duplicate: bool = False


# null 로 값을 삭제할 수 있는 항목. 나머지의 null 은 변경하지 않음을 의미한다
_CLEARABLE = ("slo_url", "cert", "mfa_authn_context", "backchannel_logout_uri")


def _values(body: BaseModel) -> dict:
    return {k: v for k, v in body.model_dump(exclude_unset=True).items() if v is not None or k in _CLEARABLE}


async def _get(db, app_id: str) -> SsoApp:
    app = await db.get(SsoApp, app_id)
    if app is None:
        raise HTTPException(status_code=404, detail="등록된 앱이 없습니다")
    return app


def _audit(db, admin: User, action: str, app: SsoApp, request: Request, **details) -> None:
    audit.stage_action(db, admin.id, f"settings.sso_app.{action}", "sso_app", app.id,
                       {"name": app.name, "key": app.client_id or app.entity_id, **details}, _ip(request))


@router.get("/apps")
async def list_apps(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return await sso_apps.list_apps(db)


@router.get("/templates")
async def templates(admin: User = Depends(require_admin)):
    saml = zone_installed("sso")
    return {
        "templates": sso_apps.APP_TEMPLATES, "endpoints": sso_apps.endpoints(), "attribute_sources": sso_apps.ATTRIBUTE_SOURCES,
        "scopes": sso_apps.OIDC_SCOPES, "saml_available": saml,
        "saml_cert": ((await saml_certificate()) or {}).get("pem") if saml else None,
    }


@router.post("/apps", status_code=201)
async def create(body: CreateBody, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    try:
        app, secret = await sso_apps.create_app(db, _values(body), admin.id)
    except sso_apps.Duplicate as e:
        existing = [{"id": a.id, "name": a.name} for a in e.apps]
        await db.rollback()
        raise HTTPException(status_code=409, detail={"code": "duplicate", "message": str(e), "apps": existing})
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    _audit(db, admin, "create", app, request, protocol=app.protocol, template=app.template)
    await db.commit()
    return {**sso_apps.public_app(app), "client_secret": secret}


@router.put("/apps/{app_id}")
async def update(app_id: str, body: AppBody, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    app = await _get(db, app_id)
    values = _values(body)
    try:
        await sso_apps.update_app(db, app, values)
    except ValueError as e:
        await db.rollback()
        raise HTTPException(status_code=400, detail=str(e))
    _audit(db, admin, "update", app, request, keys=sorted(values))
    await db.commit()
    return sso_apps.public_app(app)


@router.delete("/apps/{app_id:path}")
async def delete(app_id: str, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    if app_id.startswith("dynamic:"):
        from app.auth.oauth_provider import delete_dynamic_client

        client_id = app_id.removeprefix("dynamic:")
        if not await delete_dynamic_client(db, client_id):
            raise HTTPException(status_code=404, detail="등록된 앱이 없습니다")
        audit.stage_action(db, admin.id, "oauth.client.delete_dynamic", "oauth_client", None, {"client_id": client_id}, _ip(request))
        await db.commit()
        return {"ok": True}
    app = await _get(db, app_id)
    if sso_apps.has_env_original(app):
        raise HTTPException(status_code=409, detail="설정 파일(.env)에 원본이 남아 있어 삭제하면 그 값이 다시 적용됩니다. 끄거나 .env 에서 먼저 삭제하십시오")
    _audit(db, admin, "delete", app, request, protocol=app.protocol)
    await db.delete(app)
    await db.commit()
    sso_apps._bcl_cache.clear()
    return {"ok": True}


@router.post("/apps/{app_id}/secret")
async def regenerate(app_id: str, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    app = await _get(db, app_id)
    try:
        secret = sso_apps.regenerate_secret(app)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    _audit(db, admin, "secret", app, request)
    await db.commit()
    return {**sso_apps.public_app(app), "client_secret": secret}


class CheckBody(BaseModel):
    username: str | None = None


@router.post("/apps/{app_id}/check")
async def check(app_id: str, body: CheckBody, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """실제 로그인은 상대 서비스에서 시작하므로, 이 서버에서 확인할 수 있는 항목만 점검한다. 항목의 문구는 화면이 key 로 표시한다."""
    app = await _get(db, app_id)
    pub = sso_apps.public_app(app)
    cfg = pub["config"]
    target = admin
    if body.username:
        target = (await db.execute(select(User).where(User.username == body.username.strip()))).scalar_one_or_none()
        if target is None:
            raise HTTPException(status_code=404, detail="해당 사용자가 없습니다")
    checks = {"enabled": app.enabled}
    launch = None
    if app.protocol == "oidc":
        checks["redirect"] = bool(cfg.get("redirect_uris"))
        checks["secret"] = bool(cfg.get("public") or pub["has_secret"])
    else:
        checks["acs"] = bool(cfg.get("acs_url"))
        checks["saml_service"] = await saml_certificate() is not None
        if cfg.get("allow_idp_initiated"):
            launch = f"{sso_apps.endpoints()['saml_sso']}?sp={quote(app.entity_id, safe='')}"
    checks["access"] = target.is_active and await sso_apps.user_allowed(db, target, pub["allowed_groups"])
    return {"ok": all(checks.values()), "checks": checks, "username": target.username, "launch_url": launch}


class ImportBody(BaseModel):
    protocol: Literal["oidc", "saml"]
    key: str


@router.post("/import", status_code=201)
async def import_entry(body: ImportBody, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    try:
        app = await sso_apps.import_app(db, body.protocol, body.key, admin.id)
    except (LookupError, ValueError) as e:
        await db.rollback()
        raise HTTPException(status_code=404 if isinstance(e, LookupError) else 400, detail=str(e))
    _audit(db, admin, "import", app, request, protocol=app.protocol)
    await db.commit()
    return sso_apps.public_app(app)


# ── 서명 키 ─────────────────────────────────────────────

# 네임스페이스 접두어는 생성기마다 다르다(ds:, ns1:, 없음)
_CERT_RE = re.compile(r"<(?:\w+:)?X509Certificate>([A-Za-z0-9+/=\s]+)</")


async def saml_certificate() -> dict | None:
    """ws-sso 의 메타데이터에서 읽은 SAML 서명 인증서. SSO 구역이 없거나 응답하지 않으면 None."""
    if not zone_installed("sso"):
        return None
    try:
        async with httpx.AsyncClient(timeout=5, follow_redirects=False) as c:
            r = await c.get(f"{get_settings().sso_internal_url.rstrip('/')}/sso/saml/metadata")
        der = base64.b64decode("".join(_CERT_RE.search(r.text).group(1).split()))
        cert = x509.load_der_x509_certificate(der)
    except Exception:  # noqa: BLE001 — 연결 실패와 예상하지 못한 응답을 구분하지 않는다
        return None
    body = base64.b64encode(der).decode()
    return {
        "subject": cert.subject.rfc4514_string(), "not_after": cert.not_valid_after_utc.isoformat(),
        "fingerprint_sha256": hashlib.sha256(der).hexdigest(),
        "pem": "-----BEGIN CERTIFICATE-----\n" + "\n".join(body[i:i + 64] for i in range(0, len(body), 64)) + "\n-----END CERTIFICATE-----\n",
    }


@router.get("/keys")
async def keys(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return {"oidc": await jwks.key_status(db), "saml_available": zone_installed("sso"), "saml": await saml_certificate()}


@router.post("/keys/{action}")
async def key_action(action: Literal["prepublish", "promote", "revoke"], request: Request, admin: User = Depends(require_fresh_admin),
                     db: AsyncSession = Depends(get_db)):
    run = {"prepublish": jwks.prepublish_now, "promote": jwks.promote_now, "revoke": jwks.revoke_all_now}[action]
    key = await run(db)
    name = "revoke_all" if action == "revoke" else action
    await audit.log_action(db, admin.id, f"oauth.signing_key.{name}", "oidc_key", None, {"kid": key.kid}, _ip(request))
    return {"oidc": await jwks.key_status(db)}


# ── SAML 설정 ───────────────────────────────────────────


class SettingsBody(BaseModel):
    slo: bool | None = None
    mfa_authn_context: bool | None = None


@router.get("/settings")
async def settings_get(admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    return {
        "slo": await config_store.get_bool(db, sso_apps.SLO_KEY),
        "mfa_authn_context": await config_store.get_bool(db, sso_apps.MFA_CONTEXT_KEY),
    }


@router.put("/settings")
async def settings_put(body: SettingsBody, request: Request, admin: User = Depends(require_fresh_admin), db: AsyncSession = Depends(get_db)):
    values = body.model_dump(exclude_none=True)
    for k, key in (("slo", sso_apps.SLO_KEY), ("mfa_authn_context", sso_apps.MFA_CONTEXT_KEY)):
        if k in values:
            await config_store.set(db, key, "true" if values[k] else "false")
    audit.stage_action(db, admin.id, "settings.sso.update", "settings", "sso", values, _ip(request))
    await db.commit()
    return await settings_get(admin, db)
