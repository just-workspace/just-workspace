"""SSO 앱 등록부 — 등록·중복 방지·Client Secret·접근 허용 그룹·.env 가져오기·서명 키, WebFinger, 업그레이드 호환성."""

import json
import uuid

import pytest
from sqlalchemy import delete, select

from app.auth import jwks as jwks_mod
from app.auth import oauth_provider as op
from app.auth import sso_apps
from app.db.models import AuditLog, OAuthDynamicClient, OAuthSigningKey, SsoApp, User
from app.db.session import async_session
from app.groups.models import Group, GroupMember
from tests.test_oidc_groups_backchannel import LAB_BCL, LAB_CB, _flow, _login, _pkce, _user, env  # noqa: F401

API = "/api/admin/sso"
CB = "https://grafana.example.test/login/generic_oauth"
SP = "https://sp.example.test/saml/metadata"
SPS = {SP: {"acs_url": "https://sp.example.test/saml/acs", "name_id_format": "emailAddress", "display_name": "예시 서비스",
            "allow_idp_initiated": True}}


class Admin:
    """관리자 세션으로 요청한다."""

    def __init__(self, client, cookie):
        self.c, self.cookies = client, {"ws_session": cookie}

    async def __call__(self, method, path, status=200, **body):
        r = await self.c.request(method, API + path, json=body or None, cookies=self.cookies, headers={"Origin": "http://test"})
        self.c.cookies.clear()
        assert r.status_code == status, r.text
        return r.json()


@pytest.fixture()
async def admin(env, monkeypatch):  # noqa: F811
    async with async_session() as db:
        await db.execute(delete(SsoApp))
        await db.commit()
    sso_apps._bcl_cache.clear()
    monkeypatch.setattr(op.settings, "saml_sps_json", json.dumps(SPS))
    _, cookie = await _login(await _user(is_admin=True))
    yield Admin(env["client"], cookie)
    async with async_session() as db:
        await db.execute(delete(SsoApp))
        await db.commit()
    sso_apps._bcl_cache.clear()


async def _authorize(env, uid, client_id, redirect_uri, scope="openid", pkce=True, **params):  # noqa: F811
    _, cookie = await _login(uid)
    q = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri, "scope": scope, **params}
    if pkce:
        q.update(code_challenge=_pkce()[1], code_challenge_method="S256")
    r = await env["client"].get("/oauth/authorize", params=q, cookies={"ws_session": cookie})
    env["client"].cookies.clear()
    return r


# ── 등록 ────────────────────────────────────────────────


async def test_register_and_log_in(env, admin):  # noqa: F811
    app = await admin("POST", "/apps", 201, template="grafana", name="모니터링", redirect_uris=[CB])
    secret = app["client_secret"]
    assert app["secret_last4"] == secret[-4:] and app["config"]["scopes"] == ["openid", "profile", "email", "groups"]
    async with async_session() as db:
        row = await db.get(SsoApp, app["id"])
        assert secret not in json.dumps([row.config, row.client_secret_hash])
    uid = await _user()
    # 처음에는 동의 화면을 표시한다
    r = await _authorize(env, uid, app["client_id"], CB)
    assert r.headers["location"].startswith("/consent?rq=")
    await admin("PUT", f"/apps/{app['id']}", skip_consent=True)
    tok, _ = await _flow(env, uid, app["client_id"], "openid groups", CB, secret=secret)
    env["client"].cookies.clear()
    assert "refresh_token" not in tok
    listed = next(a for a in (await admin("GET", "/apps"))["apps"] if a["id"] == app["id"])
    assert listed["last_login_at"] and "client_secret" not in listed
    # PKCE 는 화면에서 등록한 앱에도 필수이다
    r = await _authorize(env, uid, app["client_id"], CB, pkce=False)
    assert "error=invalid_request" in r.headers["location"]


async def test_skipping_consent_does_not_grant_the_workspace_api(env, admin):  # noqa: F811
    """동의 화면의 생략은 1st-party 표식(trusted)이 아니다 — 발급된 토큰으로 일반 API 를 호출할 수 없다."""
    app = await admin("POST", "/apps", 201, template="grafana", redirect_uris=[CB], skip_consent=True)
    uid = await _user()
    tok, _ = await _flow(env, uid, app["client_id"], "openid profile", CB, secret=app["client_secret"])
    env["client"].cookies.clear()
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    assert (await env["client"].get("/api/auth/me", headers=h)).status_code == 401
    assert (await env["client"].get("/oauth/userinfo", headers=h)).status_code == 200
    # 화면에서 trusted 를 지정하려고 해도 무시한다
    await admin("PUT", f"/apps/{app['id']}", trusted=True, name="x")
    async with async_session() as db:
        assert "trusted" not in (await db.get(SsoApp, app["id"])).config


async def test_workspace_api_needs_a_native_app_or_explicit_access(env, admin):  # noqa: F811
    """동의만 생략하는 연동 서비스(Git 구역의 gitea 등)의 토큰으로 사용자의 일반 API 를 호출할 수 없다."""
    uid = await _user()

    async def me(client_id="netlab", secret="lab-secret", cb=LAB_CB):
        tok, _ = await _flow(env, uid, client_id, "openid profile", cb, secret=secret)
        env["client"].cookies.clear()
        h = {"Authorization": f"Bearer {tok['access_token']}"}
        assert (await env["client"].get("/oauth/userinfo", headers=h)).status_code == 200
        return (await env["client"].get("/api/auth/me", headers=h)).status_code

    assert await me() == 401
    lab = {**env["clients"]["netlab"], "api_access": True}
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps({"netlab": lab}))
    assert await me() == 200
    await admin("POST", "/import", 201, protocol="oidc", key="netlab")          # 등록부로 가져와도 유지한다
    assert await me() == 200
    allowed = op.client_api_access
    assert allowed(op.static_client_cfg("desktop-app", op.BUILTIN_CLIENTS["desktop-app"]))
    assert not allowed(op.static_client_cfg("x", {"public": True})) and not allowed(op.static_client_cfg("x", {"api_access": True}))
    assert not allowed({"trusted": True, "public": True, "dynamic": True})


async def test_auto_template_registers_once(env, admin):  # noqa: F811
    """입력할 것이 없는 템플릿은 바로 등록하고, 같은 템플릿의 앱이 있으면 알린다."""
    t = {x["id"]: x for x in (await admin("GET", "/templates"))["templates"]}
    assert [i for i, x in t.items() if x["auto"]] == ["tailscale"]
    app = await admin("POST", "/apps", 201, template="tailscale")
    assert app["name"] == "Tailscale" and app["config"]["redirect_uris"] == ["https://login.tailscale.com/a/oauth_response"]
    dup = (await admin("POST", "/apps", 409, template="tailscale"))["detail"]
    assert dup["code"] == "duplicate" and dup["apps"] == [{"id": app["id"], "name": "Tailscale"}]
    second = await admin("POST", "/apps", 201, template="tailscale", duplicate=True, name="Tailscale 2")
    assert second["client_id"] != app["client_id"]
    # 일반 템플릿은 서로 다른 서비스에 사용하므로 중복으로 판정하지 않는다
    for i in range(2):
        await admin("POST", "/apps", 201, template="oidc", redirect_uris=[f"https://a{i}.example.test/cb"])
    # Tailscale 은 PKCE 를 보내지 않는다. 면제는 템플릿만 지정하며 일반 템플릿에서는 지정할 수 없다
    uid = await _user()
    r = await _authorize(env, uid, app["client_id"], app["config"]["redirect_uris"][0], pkce=False)
    assert r.headers["location"].startswith("/consent?rq=")
    gen = await admin("POST", "/apps", 201, template="oidc", redirect_uris=[CB], pkce_optional=True)
    assert "pkce_optional" not in gen["config"]


async def test_public_client_has_no_secret_and_needs_pkce(env, admin):  # noqa: F811
    app = await admin("POST", "/apps", 201, template="tailscale", public=True)
    assert app["client_secret"] is None and not app["has_secret"]
    r = await _authorize(env, await _user(), app["client_id"], app["config"]["redirect_uris"][0], pkce=False)
    assert "error=invalid_request" in r.headers["location"]
    await admin("POST", f"/apps/{app['id']}/secret", 400)


async def test_input_is_validated(env, admin):  # noqa: F811
    ok = {"template": "oidc", "redirect_uris": [CB]}
    for bad in ({**ok, "redirect_uris": ["http://app.example.test/cb"]}, {**ok, "redirect_uris": ["https://{host}/cb"]},
                {**ok, "redirect_uris": []}, {**ok, "scopes": ["profile"]}, {**ok, "scopes": ["openid", "mcp:write"]},
                {**ok, "client_id": "netlab"}, {**ok, "client_id": "desktop-app"}, {**ok, "client_id": "gitea"},
                {**ok, "allowed_groups": ["no-such-group"]}, {"template": "nope"},
                {"template": "saml", "entity_id": SP, "acs_url": "https://x.example.test/acs"},
                {"template": "saml", "entity_id": "https://x.example.test"},
                {"template": "saml", "entity_id": "x", "acs_url": "https://x.example.test/acs", "want_authn_requests_signed": True},
                {"template": "saml", "entity_id": "x", "acs_url": "https://x.example.test/acs", "attribute_map": {"a": "password_hash"}},
                {"template": "saml", "entity_id": "x", "acs_url": "https://x.example.test/acs", "cert": "not a cert"}):
        await admin("POST", "/apps", 400, **bad)
    async with async_session() as db:
        assert (await db.execute(select(SsoApp.id))).first() is None


async def test_regenerated_secret_replaces_the_old_one_at_once(env, admin):  # noqa: F811
    app = await admin("POST", "/apps", 201, template="grafana", redirect_uris=[CB], skip_consent=True)
    new = (await admin("POST", f"/apps/{app['id']}/secret"))["client_secret"]
    c = env["client"]
    for secret, code in ((app["client_secret"], 401), (new, 200), ("", 401)):
        r = await c.post("/oauth/introspect", data={"client_id": app["client_id"], "client_secret": secret, "token": "x"})
        assert r.status_code == code
    # 끈 앱은 알 수 없는 클라이언트와 같다
    await admin("PUT", f"/apps/{app['id']}", enabled=False)
    assert (await c.post("/oauth/introspect", data={"client_id": app["client_id"], "client_secret": new, "token": "x"})).status_code == 401
    assert (await _authorize(env, await _user(), app["client_id"], CB)).status_code == 400
    await admin("DELETE", f"/apps/{app['id']}")
    await admin("DELETE", f"/apps/{app['id']}", 404)


async def test_client_without_a_secret_cannot_authenticate_with_an_empty_one(env, admin):  # noqa: F811
    clients = {**env["clients"], "jwt-only": {"redirect_uris": [CB], "jwks": {"keys": []}, "grant_types": ["client_credentials"], "scopes": ["x"]}}
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(clients))
    for form in ({}, {"client_secret": ""}):
        r = await env["client"].post("/oauth/token", data={"grant_type": "client_credentials", "client_id": "jwt-only", **form})
        assert r.status_code == 401


# ── 접근 허용 그룹 ──────────────────────────────────────


async def test_allowed_groups(env, admin):  # noqa: F811
    member, outsider, boss = await _user(groups=["staff"]), await _user(), await _user(is_admin=True)
    async with async_session() as db:
        gid = (await db.execute(select(GroupMember.group_id).where(GroupMember.user_id == member))).scalar_one()
    app = await admin("POST", "/apps", 201, template="grafana", redirect_uris=[CB], skip_consent=True, allowed_groups=[gid])

    async def result(uid) -> str:
        loc = (await _authorize(env, uid, app["client_id"], CB)).headers["location"]
        return "ok" if "code=" in loc else loc.split("error=")[1].split("&")[0]

    assert [await result(u) for u in (member, outsider, boss)] == ["ok", "access_denied", "access_denied"]
    # 그룹의 이름을 변경해도 유지되고, 삭제하면 전체 허용으로 바뀌지 않는다
    async with async_session() as db:
        (await db.get(Group, gid)).name = f"renamed-{uuid.uuid4()}"
        await db.commit()
    assert await result(member) == "ok"
    async with async_session() as db:
        await db.execute(delete(GroupMember).where(GroupMember.group_id == gid))
        await db.delete(await db.get(Group, gid))
        await db.commit()
    assert await result(member) == "access_denied"
    await admin("PUT", f"/apps/{app['id']}", allowed_groups=["admin"])
    assert [await result(u) for u in (member, boss)] == ["access_denied", "ok"]
    async with async_session() as db:
        name = (await db.get(User, outsider)).username
    got = await admin("POST", f"/apps/{app['id']}/check", username=name)
    assert got["ok"] is False and got["checks"] == {"enabled": True, "redirect": True, "secret": True, "access": False}


async def test_leaving_the_group_ends_the_refresh_token(env, admin):  # noqa: F811
    uid = await _user(groups=["staff"])
    async with async_session() as db:
        gid = (await db.execute(select(GroupMember.group_id).where(GroupMember.user_id == uid))).scalar_one()
    app = await admin("POST", "/import", 201, protocol="oidc", key="netlab")
    await admin("PUT", f"/apps/{app['id']}", allowed_groups=[gid])
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")

    async def refresh(token):
        return await env["client"].post("/oauth/token", data={
            "grant_type": "refresh_token", "refresh_token": token, "client_id": "netlab", "client_secret": "lab-secret"})

    r = await refresh(tok["refresh_token"])
    assert r.status_code == 200
    async with async_session() as db:
        await db.execute(delete(GroupMember).where(GroupMember.group_id == gid))
        await db.commit()
    assert (await refresh(r.json()["refresh_token"])).json()["error"] == "invalid_grant"


# ── 업그레이드 호환성과 .env 가져오기 ───────────────────


async def test_existing_env_clients_keep_working(env, admin):  # noqa: F811
    """1.1.0 에서 등록한 OAuth 클라이언트는 등록부를 사용하지 않아도 이전과 같이 동작한다."""
    uid = await _user(groups=["ops"])
    tok, _ = await _flow(env, uid, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    assert tok["refresh_token"]
    cb = env["clients"]["portal-gitea"]["redirect_uris"][0]
    await _flow(env, uid, "portal-gitea", "openid", cb, secret="gitea-secret", pkce=False)
    env["client"].cookies.clear()
    apps = {a["id"]: a for a in (await admin("GET", "/apps"))["apps"]}
    assert apps["config:netlab"]["readonly"] and apps["config:netlab"]["importable"]
    assert apps["builtin:desktop-app"]["importable"] is False
    assert apps[f"config:{SP}"]["config"]["name_id_format"] == "emailaddress"
    assert "lab-secret" not in json.dumps(apps)


async def test_import_keeps_every_setting_and_the_secret(env, admin):  # noqa: F811
    uid = await _user()
    before = await _flow(env, uid, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    env["client"].cookies.clear()
    app = await admin("POST", "/import", 201, protocol="oidc", key="netlab")
    assert app["source"] == "config" and app["name"] == "랩" and app["secret_last4"] == "cret"
    tok, _ = await _flow(env, uid, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    env["client"].cookies.clear()
    assert set(tok) == set(before[0])
    # trusted(동의 생략·리프레시 토큰)·백채널 로그아웃도 유지된다. 비밀값을 사용하는 앱이므로 일반 API 는 호출할 수 없다
    h = {"Authorization": f"Bearer {tok['access_token']}"}
    assert (await env["client"].get("/api/auth/me", headers=h)).status_code == 401
    from app.auth import backchannel
    assert (await backchannel.all_clients())["netlab"] == {"uri": LAB_BCL, "session_required": True}
    # 가져온 후에는 등록부가 우선한다
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps({"netlab": {**env["clients"]["netlab"], "secret": "changed"}}))
    await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    env["client"].cookies.clear()
    # .env 에 원본이 있으면 삭제할 수 없고, 끄면 원본도 사용하지 않는다
    await admin("DELETE", f"/apps/{app['id']}", 409)
    await admin("PUT", f"/apps/{app['id']}", enabled=False)
    assert (await _authorize(env, uid, "netlab", LAB_CB)).status_code == 400
    sso_apps._bcl_cache.clear()
    assert "netlab" not in await backchannel.all_clients()
    await admin("POST", "/import", 400, protocol="oidc", key="netlab")
    await admin("POST", "/import", 404, protocol="oidc", key="nope")
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", "{}")
    await admin("DELETE", f"/apps/{app['id']}")


async def test_installer_managed_client_cannot_be_imported_or_shadowed(env, admin):  # noqa: F811
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps({"gitea": {"secret": "g", "redirect_uris": [CB], "pkce_optional": True}}))
    await admin("POST", "/import", 400, protocol="oidc", key="gitea")
    apps = {a["id"]: a for a in (await admin("GET", "/apps"))["apps"]}
    assert apps["builtin:gitea"]["importable"] is False


async def test_import_saml_sp(env, admin):  # noqa: F811
    app = await admin("POST", "/import", 201, protocol="saml", key=SP)
    assert app["entity_id"] == SP and app["name"] == "예시 서비스" and app["config"]["allow_idp_initiated"] is True
    async with async_session() as db:
        # ws-sso 는 .env 와 같은 형식의 값을 읽는다
        assert json.loads((await db.get(SsoApp, app["id"])).config) == {k: v for k, v in SPS[SP].items() if k != "display_name"}
    env["monkeypatch"].setattr(op.settings, "saml_sps_json", "{broken")
    assert (await admin("GET", "/apps"))["saml_error"] is True


async def test_dynamic_client_can_be_deleted_from_the_screen(env, admin):  # noqa: F811
    cid = f"dcr_{uuid.uuid4().hex}"
    async with async_session() as db:
        db.add(OAuthDynamicClient(client_id=cid, client_secret_hash="x", redirect_uris=json.dumps([CB]), client_name="AI 앱"))
        await db.commit()
    assert any(a["id"] == f"dynamic:{cid}" and a["readonly"] for a in (await admin("GET", "/apps"))["apps"])
    await admin("DELETE", f"/apps/dynamic:{cid}")
    await admin("DELETE", f"/apps/dynamic:{cid}", 404)
    async with async_session() as db:
        rows = (await db.execute(select(AuditLog).where(AuditLog.action == "oauth.client.delete_dynamic"))).scalars().all()
    assert any(cid in r.details for r in rows)


async def test_backchannel_uri_from_the_screen(env, admin):  # noqa: F811
    from app.auth import backchannel

    app = await admin("POST", "/apps", 201, template="grafana", redirect_uris=[CB], skip_consent=True,
                      backchannel_logout_uri="https://grafana.example.test/logout")
    assert (await backchannel.all_clients())[app["client_id"]]["uri"] == "https://grafana.example.test/logout"
    await admin("PUT", f"/apps/{app['id']}", backchannel_logout_uri=None)
    assert app["client_id"] not in await backchannel.all_clients()


async def test_changes_need_recent_verification_even_if_admin_pages_do_not(env, admin):  # noqa: F811
    from app.auth import stepup
    from tests.duo_fakes import clear_settings, set_settings

    await set_settings({"auth.stepup.enabled": "true", "auth.stepup.admin": "false"})
    stepup.invalidate_cache()
    try:
        await admin("GET", "/apps")
        for method, path, body in (("POST", "/apps", {"template": "tailscale"}), ("POST", "/keys/revoke", {}), ("PUT", "/settings", {"slo": True}),
                                   ("PUT", "/apps/x", {}), ("DELETE", "/apps/x", {}), ("POST", "/apps/x/secret", {}),
                                   ("POST", "/import", {"protocol": "oidc", "key": "netlab"})):
            await admin(method, path, 403, **body)
    finally:
        await clear_settings()
        stepup.invalidate_cache()


# ── 서명 키 ─────────────────────────────────────────────


async def test_signing_key_screen(env, admin):  # noqa: F811
    async with async_session() as db:
        await db.execute(delete(OAuthSigningKey))
        await db.commit()
    jwks_mod._cache.update(active=None, at=0.0, gen=None)

    def states(r):
        return sorted(k["state"] for k in r["oidc"])

    first = await admin("GET", "/keys")
    assert states(first) == ["active"] and "private" not in json.dumps(first)
    assert states(await admin("POST", "/keys/prepublish")) == ["active", "next"]
    assert states(await admin("POST", "/keys/prepublish")) == ["active", "next"]
    nxt = next(k["kid"] for k in (await admin("GET", "/keys"))["oidc"] if k["state"] == "next")
    after = await admin("POST", "/keys/promote")
    assert states(after) == ["active", "retired"] and next(k["kid"] for k in after["oidc"] if k["state"] == "active") == nxt
    # 이전 키로 서명된 토큰을 검증할 수 있도록 JWKS 에는 유지한다
    assert len((await env["client"].get("/oauth/jwks.json")).json()["keys"]) == 2
    assert states(await admin("POST", "/keys/revoke")) == ["active"]
    assert len((await env["client"].get("/oauth/jwks.json")).json()["keys"]) == 1
    await admin("POST", "/keys/unknown", 422)


async def test_saml_certificate_is_read_from_ws_sso(env, admin, monkeypatch):  # noqa: F811
    import base64
    from datetime import datetime, timedelta, timezone

    import httpx
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa

    from app.auth import sso_apps_router

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "idp")])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key()).serial_number(1)
            .not_valid_before(now).not_valid_after(now + timedelta(days=9)).sign(key, hashes.SHA256()))
    body = base64.b64encode(cert.public_bytes(serialization.Encoding.DER)).decode()
    xml = f"<ns0:X509Data><ns1:X509Certificate>{body}</ns1:X509Certificate></ns0:X509Data>"
    real = httpx.AsyncClient
    reply = {"r": httpx.Response(200, text=xml)}

    def _client(**kw):
        return real(transport=httpx.MockTransport(lambda req: reply["r"]), **kw)

    monkeypatch.setattr(sso_apps_router.httpx, "AsyncClient", _client)
    saml = (await admin("GET", "/keys"))["saml"]
    assert saml["subject"] == "CN=idp" and x509.load_pem_x509_certificate(saml["pem"].encode()) == cert
    reply["r"] = httpx.Response(502)
    got = await admin("GET", "/keys")
    assert got["saml"] is None and got["saml_available"] is True
    # SSO 구역이 없는 설치
    monkeypatch.setenv("JW_ZONES", "mail")
    assert (await admin("GET", "/keys"))["saml_available"] is False
    await admin("PUT", "/settings", slo=True)
    assert (await env["client"].get("/api/auth/login-options")).json()["saml_slo"] is False
    monkeypatch.delenv("JW_ZONES")
    assert (await env["client"].get("/api/auth/login-options")).json()["saml_slo"] is True
    assert await admin("PUT", "/settings", slo=False, mfa_authn_context=False) == {"slo": False, "mfa_authn_context": False}


# ── ws-sso 의 세션 종료 ─────────────────────────────────


async def test_internal_session_revoke_checks_the_owner(env, monkeypatch):  # noqa: F811
    from app.auth import internal_router
    from app.auth import sessions as sess_mod

    monkeypatch.setattr(internal_router.settings, "internal_api_key", "k" * 32)
    uid = await _user()
    sid, _ = await _login(uid)
    c = env["client"]

    async def revoke(user_id, key="k" * 32):
        return await c.post("/api/internal/sessions/revoke", json={"sid": sid, "user_id": user_id}, headers={"X-Internal-Key": key})

    assert (await revoke(uid, "wrong")).status_code == 401
    assert (await revoke("someone-else")).json() == {"ok": False} and await sess_mod.get_session(sid)
    assert (await revoke(uid)).json() == {"ok": True} and await sess_mod.get_session(sid) is None
    assert (await revoke(uid)).json() == {"ok": True}


# ── WebFinger ───────────────────────────────────────────

REL = "http://openid.net/specs/connect/1.0/issuer"


async def test_webfinger(env, admin):  # noqa: F811
    c = env["client"]
    domain = op.settings.domain

    async def ask(**params):
        return await c.get("/.well-known/webfinger", params=params)

    # 등록한 앱이 없으면 제공하지 않는다
    assert (await ask(resource=f"acct:alice@{domain}")).status_code == 404
    await admin("POST", "/apps", 201, template="tailscale")
    r = await ask(resource=f"acct:alice@{domain.upper()}", rel=REL)
    assert r.status_code == 200 and r.headers["content-type"].startswith("application/jrd+json")
    assert r.headers["access-control-allow-origin"] == "*"
    assert r.json()["links"] == [{"rel": REL, "href": op.settings.app_url}]
    # 사용자의 존재 여부를 알 수 없다
    assert (await ask(resource=f"acct:{uuid.uuid4()}@{domain}")).json()["links"] == r.json()["links"]
    assert (await ask(resource=f"acct:alice@{domain}", rel="http://webfinger.net/rel/avatar")).json()["links"] == []
    assert (await ask()).status_code == 400
    for bad in ("acct:eve@evil.example", f"https://{domain}/alice", f"acct:@{domain}", "acct:alice", f"acct:a@{domain}@evil.example"):
        assert (await ask(resource=bad)).status_code == 404, bad
