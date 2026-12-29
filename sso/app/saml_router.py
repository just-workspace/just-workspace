"""SAML 2.0 IdP 엔드포인트 (/sso/saml/*).

  GET       /sso/saml/metadata   IdP 메타데이터
  GET|POST  /sso/saml/sso        AuthnRequest 수신(HTTP-Redirect·HTTP-POST), IdP 개시(?sp=)
  GET       /sso/saml/continue   로그인 후 보류 요청 재개
  GET|POST  /sso/saml/slo        SP 개시 LogoutRequest 수신

인증은 backend 가 수행한다(app/identity.py). 세션이 없으면 보류 요청을 서명 토큰에 담아
backend 로그인 화면으로 보내고, 로그인 후 /continue 로 복귀하여 응답을 발급한다.

HTTP-POST 바인딩으로 SP 가 전송한 요청에는 ws_session 쿠키가 포함되지 않는다(SameSite=Lax 는
교차 사이트 POST 에 쿠키를 전송하지 않는다). 이 경우에도 위 보류 경로를 거치며, 로그인 화면은
이미 로그인된 사용자를 즉시 /continue 로 전달하므로(최상위 GET 이동에는 쿠키가 포함된다) 사용자는
추가 입력 없이 진행된다.
"""

from __future__ import annotations

import hashlib
import hmac
import html
import logging
import secrets
import time
from urllib.parse import parse_qsl, quote, urlparse

from fastapi import APIRouter, Depends, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from itsdangerous import BadSignature, SignatureExpired, URLSafeTimedSerializer
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.saml import NAMEID_FORMAT_EMAILADDRESS, NAMEID_FORMAT_PERSISTENT
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from app import identity
from app.config import settings
from app.identity import SESSION_COOKIE, get_db
from app.saml_idp import SamlIdp, SamlRequestError, decoded_redirect_params
from app.saml_sps import ServiceProvider, load_sps

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/sso/saml")

# OIDC 의 ADMIN_GROUP_MARKER(backend/app/auth/oauth_provider.py)와 동일한 값·규칙.
ADMIN_GROUP_MARKER = "admin"

PENDING_SALT = "saml-pending"
PENDING_MAX_AGE = 600
# RelayState 는 명세상 80바이트 이하(SAML Bindings §3.4.3)이나 이를 초과하는 SP 가 많아 여유를 둔다.
MAX_RELAY_STATE = 2048
MAX_FORM_BODY = 512 * 1024

_idp: SamlIdp | None = None


def get_idp() -> SamlIdp:
    """IdP 인스턴스(최초 사용 시 생성). SP 등록부는 env 로 고정되므로 프로세스 수명 동안 유지한다."""
    global _idp
    if _idp is None:
        _idp = SamlIdp(
            entity_id=settings.entity_id,
            base_url=settings.base_url,
            data_dir=settings.sso_data_dir,
            xmlsec_binary=settings.xmlsec_binary,
            sps=load_sps(settings.saml_sps_json),
        )
    return _idp


def reset_idp() -> None:
    """테스트용: 설정 변경 후 IdP 를 재생성하게 한다."""
    global _idp
    _idp = None


def _pending_serializer() -> URLSafeTimedSerializer:
    return URLSafeTimedSerializer(settings.secret_key, salt=PENDING_SALT)


# ── HTML ────────────────────────────────────────────────


def _esc(value: str) -> str:
    return html.escape(value, quote=True)


_PAGE_STYLE = (
    "body{font-family:system-ui,sans-serif;background:#111;color:#eee;display:flex;"
    "align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;box-sizing:border-box}"
    "main{max-width:28rem;text-align:center}"
    "button{font:inherit;padding:.6rem 1.4rem;border-radius:6px;border:0;background:#3b82f6;color:#fff;cursor:pointer}"
)


def _error_page(message: str, status: int = 400) -> HTMLResponse:
    nonce = secrets.token_urlsafe(16)
    body = (
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>SAML 오류</title><style nonce=\"{nonce}\">{_PAGE_STYLE}</style></head>"
        f"<body><main><h1>로그인을 진행할 수 없습니다</h1><p>{_esc(message)}</p>"
        "<p>접속하려던 서비스로 돌아가 다시 시도하십시오. 문제가 계속되면 관리자에게 문의하십시오.</p>"
        "</main></body></html>"
    )
    return HTMLResponse(
        body,
        status_code=status,
        headers={
            "Content-Security-Policy": (
                f"default-src 'none'; style-src 'nonce-{nonce}'; base-uri 'none'; "
                "form-action 'none'; frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
        },
    )


def _post_form(action: str, field: str, value: str, relay_state: str | None, sp_name: str) -> HTMLResponse:
    """SP 로 SAML 메시지를 POST 하는 화면.

    nginx 는 /sso/ 에 전역 CSP 를 적용하지 않으며(전역 CSP 의 form-action 'self' 가 SP 로의 POST 를
    차단한다) 이 응답이 자체 CSP 를 지정한다. 인라인 스크립트는 nonce 로만 허용하며, 스크립트가
    차단되는 환경을 위해 제출 버튼을 항상 표시한다. 모든 값은 HTML 이스케이프한다.

    form-action 에 https: 를 함께 지정하는 이유: 브라우저는 폼 제출 후의 리디렉션에도 form-action 을
    적용한다. ACS 가 SP 의 다른 호스트로 리디렉션하는 경우가 많아 ACS 출처만 지정하면 로그인이 중단된다.
    폼 대상은 등록부 값이며 사용자 입력이 아니므로 이 완화의 영향은 제한적이다.
    """
    nonce = secrets.token_urlsafe(16)
    u = urlparse(action)
    origin = f"{u.scheme}://{u.netloc}"
    relay = (
        f'<input type="hidden" name="RelayState" value="{_esc(relay_state)}">' if relay_state else ""
    )
    body = (
        "<!doctype html><html lang=\"ko\"><head><meta charset=\"utf-8\">"
        "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
        f"<title>로그인 진행</title><style nonce=\"{nonce}\">{_PAGE_STYLE}</style></head>"
        "<body><main>"
        f'<form id="saml-form" method="post" action="{_esc(action)}">'
        f'<input type="hidden" name="{_esc(field)}" value="{_esc(value)}">{relay}'
        f"<p>{_esc(sp_name)} 서비스로 이동합니다.</p>"
        "<p>자동으로 이동하지 않으면 아래 버튼을 누르십시오.</p>"
        '<button type="submit">계속</button>'
        "</form></main>"
        f'<script nonce="{nonce}">document.getElementById("saml-form").submit();</script>'
        "</body></html>"
    )
    return HTMLResponse(
        body,
        headers={
            "Content-Security-Policy": (
                f"default-src 'none'; script-src 'nonce-{nonce}'; style-src 'nonce-{nonce}'; "
                f"form-action {origin} https:; base-uri 'none'; frame-ancestors 'none'"
            ),
            "Cache-Control": "no-store",
            "Pragma": "no-cache",
        },
    )


# ── 요청 파싱 보조 ──────────────────────────────────────


async def _read_form(request: Request) -> dict[str, str]:
    """application/x-www-form-urlencoded 본문 파싱(python-multipart 비의존). 중복 키는 거부한다."""
    ctype = request.headers.get("content-type", "").split(";")[0].strip().lower()
    if ctype != "application/x-www-form-urlencoded":
        raise SamlRequestError("지원하지 않는 요청 형식입니다")
    body = await request.body()
    if len(body) > MAX_FORM_BODY:
        raise SamlRequestError("요청이 너무 큽니다")
    try:
        pairs = parse_qsl(body.decode("utf-8"), keep_blank_values=True)
    except UnicodeDecodeError as exc:
        raise SamlRequestError("요청을 해석할 수 없습니다") from exc
    out: dict[str, str] = {}
    for k, v in pairs:
        if k in out:
            raise SamlRequestError(f"매개변수 {k} 가 중복되었습니다")
        out[k] = v
    return out


def _check_relay_state(relay_state: str | None) -> str | None:
    if relay_state is None or relay_state == "":
        return None
    if len(relay_state) > MAX_RELAY_STATE:
        raise SamlRequestError("RelayState 가 너무 깁니다")
    return relay_state


# ── 신원 → 응답 ─────────────────────────────────────────


def persistent_name_id(user_id: str, sp_entity_id: str) -> str:
    """SP 별로 상이한 불투명 식별자. 사용자 ID 를 그대로 노출하지 않으며, SP 간 계정 연계도 방지한다."""
    return hmac.new(
        settings.secret_key.encode("utf-8"),
        f"{user_id}|{sp_entity_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()


async def _groups_attr(db: AsyncSession, ident: identity.Identity) -> list[str]:
    """OIDC groups 클레임과 동일한 규칙: 관리자이면 "admin" 표식을 맨 앞에 두고, 이름이 "admin" 인 실제 그룹은 제외한다."""
    out = [ADMIN_GROUP_MARKER] if ident.is_admin else []
    for name in await identity.get_group_names(db, ident.id):
        if name and name.strip().lower() != ADMIN_GROUP_MARKER:
            out.append(name)
    return out


async def _issue(db: AsyncSession, sp: ServiceProvider, info: identity.SessionInfo,
                 in_response_to: str | None, relay_state: str | None) -> Response:
    ident = info.identity
    if sp.name_id_format == NAMEID_FORMAT_PERSISTENT:
        name_id_value = persistent_name_id(ident.id, sp.entity_id)
    elif sp.name_id_format == NAMEID_FORMAT_EMAILADDRESS:
        if not ident.email:
            return _error_page("계정에 이메일 주소가 없어 이 서비스에 로그인할 수 없습니다.")
        name_id_value = ident.email
    else:
        name_id_value = ident.username

    attributes: dict[str, list[str]] = {
        "uid": [ident.username],
        "displayName": [ident.display_name or ident.username],
    }
    if ident.email:
        attributes["mail"] = [ident.email]
    groups = await _groups_attr(db, ident)
    if groups:
        attributes["groups"] = groups

    idp = get_idp()
    # xmlsec1 하위 프로세스를 두 번(어설션·응답 서명) 호출하므로 이벤트 루프 외부에서 실행한다.
    saml_response = await run_in_threadpool(
        idp.create_authn_response,
        sp,
        in_response_to=in_response_to,
        name_id_value=name_id_value,
        attributes=attributes,
        authn_instant=info.signed_at,
    )
    logger.info("SAML 응답 발급 sp=%s user=%s", sp.entity_id, ident.username)
    return _post_form(sp.acs_url, "SAMLResponse", saml_response, relay_state, sp.display_name)


def _login_redirect(token: str, *, force: bool) -> RedirectResponse:
    target = f"/sso/saml/continue?p={token}"
    prefix = "/login?force=1&redirect=" if force else "/login?redirect="
    return RedirectResponse(prefix + quote(target, safe=""), status_code=302)


def _enroll_redirect(token: str, sp: ServiceProvider, info: identity.SessionInfo) -> RedirectResponse:
    """2단계 인증 등록이 필수이나 미등록인 사용자 — 어설션을 발급하지 않고 등록 화면(설정 › 보안)으로 보낸다.

    backend 가 일반 API 와 OAuth 인가를 거절하는 것과 같은 규칙이다. 등록을 마치면 같은 SAML 요청으로 복귀하도록
    next 에 재개 주소를 싣는다(PENDING_MAX_AGE 이내 유효).
    """
    logger.info("SAML 2단계 등록 필요 — 발급 보류 sp=%s user=%s", sp.entity_id, info.identity.username)
    target = f"/sso/saml/continue?p={token}"
    return RedirectResponse("/settings/security?enroll=1&next=" + quote(target, safe=""), status_code=302)


async def _authn(request: Request, db: AsyncSession, sp: ServiceProvider, request_id: str | None,
                 force_authn: bool, relay_state: str | None) -> Response:
    pending = {"sp": sp.entity_id, "rid": request_id, "rs": relay_state, "fa": None}

    if force_authn:
        # ForceAuthn: 기존 세션 유무와 무관하게 재로그인을 요구해야 한다.
        #
        # 원칙적으로는 backend 세션 레지스트리(Redis)의 생성 시각을 확인해야 하나 ws-sso 는 Redis 에
        # 접근하지 않는다. 대신 ws_session 쿠키의 **서명 시각**을 사용한다. backend 는 로그인
        # (및 데스크톱 앱의 1회용 링크 토큰 교환) 시에만 쿠키를 새로 서명하고 요청마다 갱신하지 않으므로,
        # 서명 시각이 곧 마지막 로그인 시각이다. 요청 시각(fa)을 보류 토큰에 포함하고, /continue 에서
        # 쿠키 서명 시각이 그 이후인 경우에만 응답한다. /login?force=1 은 이미 로그인된 상태에서도
        # 입력 화면을 표시한다.
        pending["fa"] = int(time.time())
        token = _pending_serializer().dumps(pending)
        return _login_redirect(token, force=True)

    info = await identity.resolve_session_info(db, request.cookies.get(SESSION_COOKIE))
    if info is None:
        token = _pending_serializer().dumps(pending)
        return _login_redirect(token, force=False)
    if info.mfa_setup_required:
        return _enroll_redirect(_pending_serializer().dumps(pending), sp, info)
    return await _issue(db, sp, info, request_id, relay_state)


async def _sp_initiated(request: Request, db: AsyncSession, binding: str, params: dict[str, str]) -> Response:
    saml_request = params.get("SAMLRequest")
    relay_state = _check_relay_state(params.get("RelayState"))
    raw_query = request.scope.get("query_string", b"") if binding == BINDING_HTTP_REDIRECT else None
    idp = get_idp()
    parsed = await run_in_threadpool(
        idp.parse_authn_request,
        binding,
        saml_request,
        relay_state,
        sigalg=params.get("SigAlg") if binding == BINDING_HTTP_REDIRECT else None,
        raw_query=raw_query,
    )
    return await _authn(request, db, parsed.sp, parsed.request_id, parsed.force_authn, relay_state)


# ── 엔드포인트 ──────────────────────────────────────────


@router.get("/metadata")
async def metadata() -> Response:
    xml = get_idp().metadata_xml()
    return Response(
        xml,
        media_type="application/samlmetadata+xml",
        headers={"Cache-Control": "public, max-age=300"},
    )


@router.get("/sso")
async def sso_redirect(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    try:
        params = decoded_redirect_params(request.scope.get("query_string", b""))
    except (SamlRequestError, UnicodeDecodeError):
        return _error_page("요청 매개변수가 올바르지 않습니다.")
    try:
        if params.get("SAMLRequest"):
            return await _sp_initiated(request, db, BINDING_HTTP_REDIRECT, params)
        if params.get("sp"):
            return await _idp_initiated(request, db, params)
    except SamlRequestError as exc:
        return _error_page(str(exc))
    return _error_page("SAML 요청이 없습니다.")


@router.post("/sso")
async def sso_post(request: Request, db: AsyncSession = Depends(get_db)) -> Response:
    try:
        params = await _read_form(request)
        if not params.get("SAMLRequest"):
            return _error_page("SAML 요청이 없습니다.")
        return await _sp_initiated(request, db, BINDING_HTTP_POST, params)
    except SamlRequestError as exc:
        return _error_page(str(exc))


async def _idp_initiated(request: Request, db: AsyncSession, params: dict[str, str]) -> Response:
    """IdP 개시 로그인(GET /sso/saml/sso?sp=<entityID>&RelayState=).

    요청 ID 가 없어 SP 가 응답을 자신의 요청과 대조할 수 없으므로 로그인 CSRF 에 취약하다.
    따라서 기본값은 거부이며, allow_idp_initiated 를 지정한 SP 만 허용한다.
    """
    sp = get_idp().sps.get(params["sp"])
    if sp is None:
        raise SamlRequestError("등록되지 않은 서비스(SP)입니다")
    if not sp.allow_idp_initiated:
        raise SamlRequestError("이 서비스는 IdP 개시 로그인을 허용하지 않습니다")
    relay_state = _check_relay_state(params.get("RelayState"))
    return await _authn(request, db, sp, None, False, relay_state)


@router.get("/continue")
async def resume(request: Request, p: str = "", db: AsyncSession = Depends(get_db)) -> Response:
    if not p:
        return _error_page("재개할 요청이 없습니다.")
    try:
        data = _pending_serializer().loads(p, max_age=PENDING_MAX_AGE)
    except SignatureExpired:
        return _error_page("로그인 요청이 만료되었습니다.")
    except BadSignature:
        return _error_page("로그인 요청이 올바르지 않습니다.")
    if not isinstance(data, dict):
        return _error_page("로그인 요청이 올바르지 않습니다.")

    sp = get_idp().sps.get(data.get("sp") or "")
    if sp is None:
        return _error_page("등록되지 않은 서비스(SP)입니다.")

    fa = data.get("fa")
    info = await identity.resolve_session_info(db, request.cookies.get(SESSION_COOKIE))
    if info is None:
        return _login_redirect(p, force=bool(fa))
    if fa is not None and info.signed_at.timestamp() <= float(fa):
        # 재인증 요청 이전에 생성된 세션 — 재로그인을 요구한다(동일 보류 토큰, 만료 시각도 유지).
        return _login_redirect(p, force=True)
    if info.mfa_setup_required:
        return _enroll_redirect(_pending_serializer().dumps(data), sp, info)
    return await _issue(db, sp, info, data.get("rid"), data.get("rs"))


async def _slo(request: Request, binding: str, params: dict[str, str]) -> Response:
    """SP 개시 단일 로그아웃.

    제한 사항: ws-sso 는 워크스페이스(backend) 세션을 종료할 수 없다. backend 의 내부 API
    (backend/app/auth/internal_router.py)에 세션 폐기 엔드포인트가 없으며, 서비스 간 쓰기 경로를
    여기서 새로 만들지 않는다. 따라서 요청을 검증한 후 PartialLogout 상태로 응답만 한다.
    워크스페이스 로그아웃은 사용자가 별도로 수행해야 한다.
    """
    if params.get("SAMLResponse") and not params.get("SAMLRequest"):
        # IdP 는 SP 로 LogoutRequest 를 전송하지 않으므로 LogoutResponse 를 수신할 일이 없다.
        raise SamlRequestError("이 IdP 는 로그아웃 응답을 받지 않습니다")
    saml_request = params.get("SAMLRequest")
    if not saml_request:
        raise SamlRequestError("SAML 로그아웃 요청이 없습니다")
    relay_state = _check_relay_state(params.get("RelayState"))
    raw_query = request.scope.get("query_string", b"") if binding == BINDING_HTTP_REDIRECT else None
    idp = get_idp()
    sp, msg = await run_in_threadpool(
        idp.parse_logout_request,
        binding,
        saml_request,
        relay_state,
        sigalg=params.get("SigAlg") if binding == BINDING_HTTP_REDIRECT else None,
        raw_query=raw_query,
    )
    if not sp.slo_url:
        raise SamlRequestError("이 서비스에는 로그아웃 응답 주소(slo_url)가 등록되어 있지 않습니다")
    out = await run_in_threadpool(idp.create_logout_response, sp, msg, binding, relay_state)
    logger.info("SAML SLO 응답 sp=%s (워크스페이스 세션은 유지)", sp.entity_id)
    if out["binding"] == BINDING_HTTP_REDIRECT:
        return RedirectResponse(out["location"], status_code=302, headers={"Cache-Control": "no-store"})
    return _post_form(out["url"], "SAMLResponse", out["saml"], relay_state, sp.display_name)


@router.get("/slo")
async def slo_redirect(request: Request) -> Response:
    try:
        params = decoded_redirect_params(request.scope.get("query_string", b""))
        return await _slo(request, BINDING_HTTP_REDIRECT, params)
    except (SamlRequestError, UnicodeDecodeError) as exc:
        msg = str(exc) if isinstance(exc, SamlRequestError) else "요청 매개변수가 올바르지 않습니다."
        return _error_page(msg)


@router.post("/slo")
async def slo_post(request: Request) -> Response:
    try:
        params = await _read_form(request)
        return await _slo(request, BINDING_HTTP_POST, params)
    except SamlRequestError as exc:
        return _error_page(str(exc))
