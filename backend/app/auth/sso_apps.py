"""SSO 앱 등록부 — 워크스페이스 계정으로 로그인하는 외부 서비스(OIDC 클라이언트와 SAML SP).

앱의 출처와 우선순위
  내장(BUILTIN_CLIENTS)  데스크톱 앱. 등록부로 덮어쓸 수 없다
  등록부(sso_apps 표)    관리 › 로그인·보안 › SSO 앱에서 등록하거나 .env 에서 가져온 앱
  .env                  OAUTH_CLIENTS_JSON·SAML_SPS_JSON. 가져오기 전에는 이전과 같이 동작하며 화면에서는 조회만 할 수 있다
  동적 등록              AI 앱 등이 /oauth/register 로 등록한 클라이언트
등록부에 같은 client_id·entity_id 가 있으면 .env 의 항목을 사용하지 않는다. 끈 앱도 .env 의 항목을 가린다.

config 의 형식은 .env 의 항목과 같으므로(docs/CONFIG.md 4절, sso/README.md 2절) 가져온 앱의 설정이 유실되지 않는다. 예외:
  secret        저장하지 않는다. SHA-256 해시로 옮기므로 상대 서비스의 설정을 변경할 필요가 없다
  trusted·api_access  1st-party 표식과 일반 API 의 호출 허용이다(oauth_provider.client_api_access). .env 에서 가져온 값만 유지하고
                화면에서는 지정할 수 없다. 동의 화면의 생략은 별도의 값(skip_consent)으로 지정한다
  pkce_optional PKCE 를 지원하지 않는 서비스의 템플릿만 지정한다

설치 관리자가 관리하는 클라이언트(MANAGED)는 가져올 수 없다. 가져오면 설치 관리자가 이후에 변경한 비밀값과 주소가 적용되지 않는다.
"""

from __future__ import annotations

import json
import logging
import re
import secrets
import time
from datetime import datetime, timezone
from urllib.parse import urlparse

from sqlalchemy import select, text

from app.config import get_settings
from app.db.models import OAuthDynamicClient, SsoApp

logger = logging.getLogger(__name__)

ADMIN_MARKER = "admin"
MANAGED = frozenset({"gitea"})
SLO_KEY = "sso.saml.slo"
MFA_CONTEXT_KEY = "sso.saml.mfa_authn_context"
OIDC_SCOPES = ("openid", "profile", "email", "groups")
NAME_ID_FORMATS = ("persistent", "emailaddress", "unspecified")
ATTRIBUTE_SOURCES = ("username", "email", "display_name", "first_name", "last_name", "groups")

_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{2,63}")
_ATTR_RE = re.compile(r"[^\s<>\"'&\x00-\x1f]{1,256}")
_LOOPBACK = ("localhost", "127.0.0.1", "::1")
_CREATE_LOCK = 0x6A77_550A


# ── 템플릿 ──────────────────────────────────────────────
# config 의 {자리}는 params 의 값으로 채운다. paste 는 상대 서비스에 입력할 값이며, label 은 그 서비스의 화면에 표시되는 이름이다.
# paste 의 value 는 endpoints() 의 key 또는 client_id·client_secret·saml_cert 이고 text 는 고정 값이다.
# 입력할 것이 없는 템플릿(auto)은 [등록]만 누르면 등록된다. 설명은 프런트엔드 번역 파일(admin.sso.tpl.<id>)에 있다.


def _oidc(tid: str, name: str, redirect: list[str], paste: list[tuple], params: tuple = (), scopes: tuple = OIDC_SCOPES, **config) -> dict:
    return {
        "id": tid, "name": name, "protocol": "oidc",
        "params": [{"key": k, "placeholder": ph} for k, ph in params],
        "config": {"redirect_uris": redirect, "scopes": list(scopes), **config},
        "auto": bool(redirect) and not params,
        "paste": [{"label": p[0], ("text" if len(p) > 2 else "value"): p[1]} for p in paste],
    }


def _saml(tid: str, name: str, paste: list[tuple], params: tuple = (), hints: dict | None = None, **config) -> dict:
    return {
        "id": tid, "name": name, "protocol": "saml",
        "params": [{"key": k, "placeholder": ph} for k, ph in params],
        "config": {"name_id_format": "persistent", **config},
        "hints": hints or {},           # 상대 서비스가 발급하는 값의 예시(입력란의 안내)
        "auto": False,
        "paste": [{"label": label, "value": value} for label, value in paste],
    }


APP_TEMPLATES: list[dict] = [
    _oidc("grafana", "Grafana", ["https://{host}/login/generic_oauth"], [
        ("client_id", "client_id"), ("client_secret", "client_secret"), ("auth_url", "authorize"), ("token_url", "token"),
        ("api_url", "userinfo"), ("scopes", "openid profile email groups", True), ("use_pkce", "true", True),
    ], (("host", "grafana.example.com"),)),
    _oidc("gitea", "Gitea", ["https://{host}/user/oauth2/{source}/callback"], [
        ("OpenID Connect Auto Discovery URL", "discovery"), ("Client ID (Key)", "client_id"), ("Client Secret", "client_secret"),
        ("Additional Scopes", "groups", True), ("Claim name providing group names", "groups", True),
    ], (("host", "git.example.com"), ("source", "workspace")), pkce_optional=True),
    # Tailscale 은 이메일 도메인의 WebFinger 로 발급자를 찾으며 PKCE 를 보내지 않는다
    _oidc("tailscale", "Tailscale", ["https://login.tailscale.com/a/oauth_response"], [
        ("Client ID", "client_id"), ("Client secret", "client_secret"),
    ], scopes=("openid", "profile", "email"), pkce_optional=True),
    _saml("aws", "AWS IAM Identity Center", [
        ("IdP sign-in URL", "saml_sso"), ("IdP issuer URL", "saml_entity_id"), ("IdP certificate", "saml_cert"),
    ], hints={"entity_id": "https://us-east-1.signin.aws.amazon.com/platform/saml/d-xxxxxxxxxx",
              "acs_url": "https://us-east-1.signin.aws.amazon.com/platform/saml/acs/…"}, name_id_format="emailaddress"),
    _saml("atlassian", "Atlassian", [
        ("Identity provider Entity ID", "saml_entity_id"), ("Identity provider SSO URL", "saml_sso"),
        ("Public x509 certificate", "saml_cert"),
    ], hints={"entity_id": "https://auth.atlassian.com/saml/…",
              "acs_url": "https://auth.atlassian.com/login/callback?connection=saml-…"}, name_id_format="emailaddress"),
    _saml("slack", "Slack", [
        ("SAML 2.0 Endpoint (HTTP)", "saml_sso"), ("Identity Provider Issuer", "saml_entity_id"), ("Public Certificate", "saml_cert"),
    ], (("workspace", "company"),), entity_id="https://slack.com", acs_url="https://{workspace}.slack.com/sso/saml",
        attribute_map={"User.Email": "email", "User.Username": "username", "first_name": "first_name", "last_name": "last_name"}),
    _saml("duo", "Duo SSO", [
        ("Entity ID", "saml_entity_id"), ("Single Sign-On URL", "saml_sso"), ("Single Logout URL", "saml_slo"),
        ("Metadata URL", "saml_metadata"), ("Certificate", "saml_cert"),
    ], hints={"entity_id": "https://sso-xxxxxxxx.sso.duosecurity.com/saml2/idp/…/metadata",
              "acs_url": "https://sso-xxxxxxxx.sso.duosecurity.com/saml2/idp/…/acs"},
        name_id_format="unspecified", honor_login_hint=True,
        attribute_map={"Username": "username", "Email": "email", "DisplayName": "display_name",
                       "FirstName": "first_name", "LastName": "last_name"}),
    _oidc("oidc", "OpenID Connect", [], [
        ("Issuer", "issuer"), ("Client ID", "client_id"), ("Client Secret", "client_secret"), ("Authorization endpoint", "authorize"),
        ("Token endpoint", "token"), ("UserInfo endpoint", "userinfo"), ("JWKS URI", "jwks"),
    ], scopes=("openid", "profile", "email")),
    _saml("saml", "SAML 2.0", [
        ("Metadata URL", "saml_metadata"), ("Entity ID", "saml_entity_id"), ("SSO URL", "saml_sso"), ("SLO URL", "saml_slo"),
        ("Certificate", "saml_cert"),
    ]),
]
_TPL = {t["id"]: t for t in APP_TEMPLATES}
GENERIC = ("oidc", "saml")


def endpoints() -> dict:
    import os

    base = get_settings().app_url.rstrip("/")
    metadata = f"{base}/sso/saml/metadata"
    return {
        "issuer": get_settings().app_url, "discovery": f"{base}/.well-known/openid-configuration",
        "authorize": f"{base}/oauth/authorize", "token": f"{base}/oauth/token", "userinfo": f"{base}/oauth/userinfo",
        "jwks": f"{base}/oauth/jwks.json", "saml_metadata": metadata,
        "saml_entity_id": os.environ.get("SAML_ENTITY_ID") or metadata,
        "saml_sso": f"{base}/sso/saml/sso", "saml_slo": f"{base}/sso/saml/slo",
    }


# ── 조회(OIDC 인가·토큰, 백채널 로그아웃, WebFinger) ────


def _load(raw: str | None, default):
    try:
        v = json.loads(raw or "")
    except ValueError:
        return default
    return v if isinstance(v, type(default)) else default


async def get_oidc(db, client_id: str) -> SsoApp | None:
    return (await db.execute(select(SsoApp).where(
        SsoApp.protocol == "oidc", SsoApp.client_id == client_id))).scalar_one_or_none() if client_id else None


async def any_oidc_enabled(db) -> bool:
    return (await db.execute(select(SsoApp.id).where(SsoApp.protocol == "oidc", SsoApp.enabled.is_(True)).limit(1))).first() is not None


def client_cfg(app: SsoApp) -> dict:
    """oauth_provider._lookup_client 의 형태."""
    from app.auth.oauth_provider import static_client_cfg

    cfg = _load(app.config, {})
    return {
        **static_client_cfg(app.client_id, {**cfg, "client_name": app.name}),
        "secret": None, "secret_hash": app.client_secret_hash, "app_id": app.id,
        "skip_consent": bool(cfg.get("skip_consent")), "allowed_groups": _load(app.allowed_groups, []),
    }


async def user_allowed(db, user, allowed: list[str] | None) -> bool:
    """접근 허용 그룹의 판정. 비어 있으면 모두 허용한다. 삭제된 그룹의 id 는 아무와도 일치하지 않는다(전체 허용으로 바뀌지 않는다)."""
    if not allowed:
        return True
    if user is None:
        return False
    if user.is_admin and ADMIN_MARKER in allowed:
        return True
    from app.groups.models import GroupMember

    return (await db.execute(select(GroupMember.id).where(
        GroupMember.user_id == user.id, GroupMember.group_id.in_(allowed)).limit(1))).first() is not None


async def touch_login(db, app_id: str) -> None:
    app = await db.get(SsoApp, app_id)
    if app is not None:
        app.last_login_at = datetime.now(timezone.utc)
        await db.commit()


_bcl_cache: dict = {}
BCL_TTL = 30


async def backchannel_clients() -> dict[str, dict | None]:
    """백채널 로그아웃 — {client_id: {uri, session_required}}. 꺼졌거나 주소가 없는 앱은 None. 다른 워커에는 30초 이내에 반영된다."""
    hit = _bcl_cache.get("v")
    if hit and time.monotonic() - hit[0] < BCL_TTL:
        return hit[1]
    from app.db.session import async_session

    async with async_session() as db:
        apps = (await db.execute(select(SsoApp).where(SsoApp.protocol == "oidc"))).scalars().all()
    out = {}
    for a in apps:
        cfg = _load(a.config, {})
        uri = cfg.get("backchannel_logout_uri") if a.enabled else None
        out[a.client_id] = {"uri": uri, "session_required": bool(cfg.get("backchannel_logout_session_required"))} if uri else None
    _bcl_cache["v"] = (time.monotonic(), out)
    return out


# ── 입력 검사 ───────────────────────────────────────────


def _url(v, field: str) -> str:
    v = str(v or "").strip()
    try:
        u = urlparse(v)
        ok = bool(u.hostname) and (u.scheme == "https" or (u.scheme == "http" and u.hostname in _LOOPBACK))
    except ValueError:
        ok = False
    if not ok or len(v) > 1024 or u.fragment or "…" in v or "{" in v or any(c.isspace() for c in v):
        raise ValueError(f"{field} 의 형식이 올바르지 않습니다. https 주소여야 하며 '#'은 사용할 수 없습니다")
    return v


def _cert(pem: str) -> str:
    from cryptography import x509

    pem = pem.strip()
    if "BEGIN CERTIFICATE" not in pem:
        pem = f"-----BEGIN CERTIFICATE-----\n{''.join(pem.split())}\n-----END CERTIFICATE-----\n"
    try:
        x509.load_pem_x509_certificate(pem.encode("ascii"))
    except Exception as e:  # noqa: BLE001 — 형식 오류의 종류를 구분하지 않는다
        raise ValueError("SP 인증서를 X.509 PEM 으로 읽을 수 없습니다") from e
    return pem


def _attributes(value: dict) -> dict:
    out = {str(k).strip(): v for k, v in value.items() if str(k).strip()}
    if len(out) > 30 or any(not _ATTR_RE.fullmatch(k) or v not in ATTRIBUTE_SOURCES for k, v in out.items()):
        raise ValueError("속성 매핑의 형식이 올바르지 않습니다")
    return out


async def _groups(db, value: list[str]) -> list[str]:
    from app.groups.models import Group

    ids = set((await db.execute(select(Group.id))).scalars().all())
    out = list(dict.fromkeys(str(g) for g in value))
    if any(g != ADMIN_MARKER and g not in ids for g in out):
        raise ValueError("접근 허용 그룹에 존재하지 않는 그룹이 있습니다")
    return out


async def _apply(db, app: SsoApp, body: dict) -> None:
    """화면의 입력을 검사하여 반영한다. 화면에서 다루지 않는 항목(가져온 앱의 jwks 등)은 유지한다."""
    cfg = _load(app.config, {})
    if "name" in body:
        app.name = str(body["name"]).strip()[:120]
    if not app.name:
        raise ValueError("앱 이름을 입력하십시오")
    if "enabled" in body:
        app.enabled = bool(body["enabled"])
    if "allowed_groups" in body:
        app.allowed_groups = json.dumps(await _groups(db, body["allowed_groups"]))

    if app.protocol == "oidc":
        for key, field in (("redirect_uris", "리디렉션 URI"), ("post_logout_redirect_uris", "로그아웃 후 이동할 주소")):
            if key in body:
                cfg[key] = list(dict.fromkeys(_url(u, field) for u in body[key] if str(u).strip()))[:20]
        if "scopes" in body:
            if "openid" not in body["scopes"] or not set(body["scopes"]) <= set(OIDC_SCOPES):
                raise ValueError(f"scope 는 openid 를 포함하여 {'·'.join(OIDC_SCOPES)} 중에서 선택합니다")
            cfg["scopes"] = [s for s in OIDC_SCOPES if s in body["scopes"]]
        if "skip_consent" in body:
            cfg["skip_consent"] = bool(body["skip_consent"])
        if "backchannel_logout_uri" in body:
            cfg["backchannel_logout_uri"] = _url(body["backchannel_logout_uri"], "백채널 로그아웃 주소") if body["backchannel_logout_uri"] else None
        if not cfg.get("redirect_uris"):
            raise ValueError("리디렉션 URI 를 하나 이상 입력하십시오")
    else:
        if "acs_url" in body:
            cfg["acs_url"] = _url(body["acs_url"], "ACS URL")
        if "slo_url" in body:
            cfg["slo_url"] = _url(body["slo_url"], "SLO URL") if body["slo_url"] else None
        if "cert" in body:
            cfg["cert"] = _cert(body["cert"]) if body["cert"] else None
        if "name_id_format" in body:
            if body["name_id_format"] not in NAME_ID_FORMATS:
                raise ValueError(f"NameID 형식은 {'·'.join(NAME_ID_FORMATS)} 중 하나여야 합니다")
            cfg["name_id_format"] = body["name_id_format"]
        for key in ("want_authn_requests_signed", "allow_idp_initiated", "strict_authn_context", "honor_login_hint"):
            if key in body:
                cfg[key] = bool(body[key])
        if "mfa_authn_context" in body:
            v = str(body["mfa_authn_context"] or "").strip()
            if len(v) > 512 or any(c.isspace() for c in v):
                raise ValueError("2단계 인증 등급은 URI 여야 합니다")
            cfg["mfa_authn_context"] = v or None
        if "attribute_map" in body:
            cfg["attribute_map"] = _attributes(body["attribute_map"])
        if not cfg.get("acs_url"):
            raise ValueError("ACS URL 을 입력하십시오")
        if cfg.get("want_authn_requests_signed") and not cfg.get("cert"):
            raise ValueError("서명된 요청만 허용하려면 SP 인증서가 필요합니다")
    app.config = json.dumps({k: v for k, v in cfg.items() if v is not None}, ensure_ascii=False)


# ── 등록·수정·Client Secret·가져오기 ────────────────────


def static_oidc() -> dict:
    """OAUTH_CLIENTS_JSON 의 항목. 형식 오류이면 빈 값."""
    return {k: v for k, v in _load(get_settings().oauth_clients_json, {}).items() if isinstance(v, dict)}


def static_saml() -> tuple[dict, bool]:
    """(SAML_SPS_JSON 의 항목, 형식 오류 여부)."""
    raw = get_settings().saml_sps_json.strip()
    data = _load(raw, {}) if raw else {}
    return {k: v for k, v in data.items() if isinstance(v, dict)}, bool(raw) and not data and raw != "{}"


def _issue_secret(app: SsoApp) -> str:
    from app.auth.oauth_store import hash_client_secret

    secret = "ws_" + secrets.token_urlsafe(32)
    app.client_secret_hash = hash_client_secret(secret)
    app.secret_last4 = secret[-4:]
    app.secret_issued_at = datetime.now(timezone.utc)
    return secret


async def _lock(db) -> None:
    """동시에 전송된 등록 요청을 순서대로 처리한다(같은 앱의 중복 등록 방지)."""
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _CREATE_LOCK})


class Duplicate(ValueError):
    """같은 템플릿으로 등록한 앱이 이미 있다."""

    def __init__(self, apps: list[SsoApp]):
        super().__init__("같은 서비스의 앱이 이미 등록되어 있습니다")
        self.apps = apps


async def create_app(db, body: dict, actor_id: str) -> tuple[SsoApp, str | None]:
    """(앱, Client Secret). Client Secret 은 이때만 반환하며 저장하지 않는다. 커밋은 호출자가 수행한다.

    같은 템플릿의 앱이 있으면 body["duplicate"] 가 참인 경우에만 등록한다. 템플릿을 누를 때마다 앱이 늘어나는 것을 방지한다.
    """
    from app.auth.oauth_provider import BUILTIN_CLIENTS

    t = _TPL.get(body.get("template") or "")
    if t is None:
        raise ValueError("알 수 없는 템플릿입니다")
    await _lock(db)
    if t["id"] not in GENERIC and not body.get("duplicate"):
        same = (await db.execute(select(SsoApp).where(SsoApp.template == t["id"]).order_by(SsoApp.created_at))).scalars().all()
        if same:
            raise Duplicate(list(same))
    app = SsoApp(protocol=t["protocol"], template=t["id"], name=t["name"], enabled=True, source="screen", created_by=actor_id, allowed_groups="[]")
    secret = None
    if t["protocol"] == "oidc":
        cid = str(body.get("client_id") or "").strip() or f"{t['id']}-{secrets.token_hex(4)}"
        if not _CLIENT_ID_RE.fullmatch(cid):
            raise ValueError("Client ID 는 영문·숫자로 시작하는 3~64자이며 '.', '_', '-'을 사용할 수 있습니다")
        dynamic = (await db.execute(select(OAuthDynamicClient.id).where(OAuthDynamicClient.client_id == cid))).first()
        if cid in BUILTIN_CLIENTS or cid in MANAGED or cid in static_oidc() or dynamic or await get_oidc(db, cid):
            raise ValueError("이미 사용 중인 Client ID 입니다")
        app.client_id = cid
        public = bool(body.get("public"))
        app.config = json.dumps({"public": public, **{k: v for k, v in t["config"].items() if k == "pkce_optional" and not public}})
        body = {"scopes": t["config"]["scopes"], **({"redirect_uris": t["config"]["redirect_uris"]} if t["auto"] else {}), **body}
        if not public:
            secret = _issue_secret(app)
    else:
        eid = str(body.get("entity_id") or "").strip()
        if not eid or len(eid) > 512 or "…" in eid or any(c.isspace() for c in eid):
            raise ValueError("SP Entity ID 를 입력하십시오")
        if eid in static_saml()[0] or (await db.execute(select(SsoApp.id).where(SsoApp.entity_id == eid))).first():
            raise ValueError("이미 등록된 SP Entity ID 입니다")
        app.entity_id = eid
        app.config = json.dumps(t["config"])
        body = {k: v for k, v in body.items()}
    await _apply(db, app, body)
    db.add(app)
    await db.flush()
    _bcl_cache.clear()
    return app, secret


async def update_app(db, app: SsoApp, body: dict) -> None:
    await _apply(db, app, body)
    await db.flush()
    _bcl_cache.clear()


def regenerate_secret(app: SsoApp) -> str:
    """새 Client Secret. 이전 값은 즉시 무효가 된다."""
    if app.protocol != "oidc" or _load(app.config, {}).get("public"):
        raise ValueError("Client Secret 을 사용하지 않는 앱입니다")
    return _issue_secret(app)


def has_env_original(app: SsoApp) -> bool:
    """.env 에 같은 항목이 남아 있는지 여부. 남아 있으면 등록부에서 삭제했을 때 .env 의 값이 다시 적용된다."""
    return app.client_id in static_oidc() if app.protocol == "oidc" else app.entity_id in static_saml()[0]


async def import_app(db, kind: str, key: str, actor_id: str) -> SsoApp:
    """.env 의 항목 하나를 등록부로 옮긴다. 없으면 LookupError."""
    from app.auth.oauth_store import hash_client_secret

    cfg = dict((static_oidc() if kind == "oidc" else static_saml()[0]).get(key) or {})
    if not cfg:
        raise LookupError("설정 파일(.env)에 해당 항목이 없습니다")
    if kind == "oidc" and key in MANAGED:
        raise ValueError("설치 관리자가 관리하는 항목은 가져올 수 없습니다")
    await _lock(db)
    column = SsoApp.client_id if kind == "oidc" else SsoApp.entity_id
    if (await db.execute(select(SsoApp.id).where(column == key))).first():
        raise ValueError("이미 가져온 항목입니다")
    app = SsoApp(protocol=kind, enabled=True, source="config", created_by=actor_id, allowed_groups="[]")
    if kind == "oidc":
        app.client_id = key
        app.name = str(cfg.pop("client_name", None) or key)[:120]
        secret = str(cfg.pop("secret", None) or "")
        if secret and not cfg.get("public"):
            app.client_secret_hash = hash_client_secret(secret)
            app.secret_last4 = secret[-4:]
    else:
        app.entity_id = key
        app.name = str(cfg.pop("display_name", None) or key)[:120]
    app.config = json.dumps(cfg, ensure_ascii=False)
    db.add(app)
    await db.flush()
    _bcl_cache.clear()
    return app


# ── 화면 출력 ───────────────────────────────────────────


def _config_out(cfg: dict) -> dict:
    """비밀값과 화면에서 사용하지 않는 항목을 제외한 설정."""
    out = {k: v for k, v in cfg.items() if k not in ("secret", "cert", "jwks", "client_name", "display_name")}
    if cfg.get("name_id_format"):
        fmt = str(cfg["name_id_format"]).rpartition(":")[2].lower()
        out["name_id_format"] = fmt if fmt in NAME_ID_FORMATS else "persistent"
    return {**out, "has_cert": bool(cfg.get("cert"))}


def _iso(d: datetime | None) -> str | None:
    return d.isoformat() if d else None


def public_app(app: SsoApp) -> dict:
    return {
        "id": app.id, "protocol": app.protocol, "name": app.name, "template": app.template, "enabled": app.enabled,
        "source": app.source, "readonly": False, "importable": False, "client_id": app.client_id, "entity_id": app.entity_id,
        "has_secret": bool(app.client_secret_hash), "secret_last4": app.secret_last4, "secret_issued_at": _iso(app.secret_issued_at),
        "config": _config_out(_load(app.config, {})), "allowed_groups": _load(app.allowed_groups, []),
        "last_login_at": _iso(app.last_login_at),
    }


async def list_apps(db) -> dict:
    """등록부와, 등록부에 없는 내장·.env·동적 등록 클라이언트의 목록."""
    from app.auth.oauth_provider import BUILTIN_CLIENTS

    rows = (await db.execute(select(SsoApp).order_by(SsoApp.created_at))).scalars().all()
    apps = [public_app(r) for r in rows]
    have = {r.client_id or r.entity_id for r in rows}

    def readonly(source: str, protocol: str, key: str, name: str, cfg: dict, **extra) -> dict:
        return {
            "id": f"{source}:{key}", "protocol": protocol, "name": name, "template": None, "enabled": True, "source": source,
            "readonly": True, "importable": source == "config" and key not in MANAGED,
            "client_id": key if protocol == "oidc" else None, "entity_id": key if protocol == "saml" else None,
            "has_secret": bool(cfg.get("secret")), "config": _config_out(cfg), "allowed_groups": [], "last_login_at": None, **extra,
        }

    static = static_oidc()
    for cid, cfg in {**BUILTIN_CLIENTS, **static}.items():
        if cid not in have:
            source = "config" if cid in static and cid not in MANAGED else "builtin"
            apps.append(readonly(source, "oidc", cid, str(cfg.get("client_name") or cid), cfg))
    sps, saml_error = static_saml()
    apps += [readonly("config", "saml", eid, str(cfg.get("display_name") or eid), cfg) for eid, cfg in sps.items() if eid not in have]
    dynamic = (await db.execute(select(OAuthDynamicClient).order_by(OAuthDynamicClient.created_at.desc()).limit(500))).scalars().all()
    apps += [readonly("dynamic", "oidc", d.client_id, d.client_name or d.client_id,
                      {"redirect_uris": _load(d.redirect_uris, []), "scopes": _load(d.scopes, [])},
                      last_login_at=_iso(d.last_used_at)) for d in dynamic]
    return {"apps": apps, "saml_error": saml_error}
