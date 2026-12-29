"""외부 IdP 로그인 — 대역 OpenID Provider(discovery·JWKS·토큰 엔드포인트)로 시험한다. 외부에 연결하지 않는다."""
from __future__ import annotations

import base64
import hashlib
import json
import time
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pyotp
import pytest
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import delete, select

from app.auth import external_idp as idp
from app.db.models import AuditLog, ExternalIdentity, User
from app.db.session import async_session
from tests.duo_fakes import FakeDuo, clear_settings, duo_env, enable_duo, make_user, set_settings, web  # noqa: F401

PW = "Correct-Horse-9"
ISS = "https://sso.example.test/realms/company"
KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def _jwk(key, kid) -> dict:
    return {**json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key())), "kid": kid, "use": "sig", "alg": "RS256"}


class FakeOP:
    """시험용 OpenID Provider. down 이면 연결에 실패한다."""

    def __init__(self):
        self.down = False
        self.issuer = ISS
        self.sub = "sub-" + str(time.time_ns())
        self.claims: dict = {}
        self.drop: tuple = ()
        self.key, self.kid = KEY, "k1"
        self.keys = [_jwk(KEY, "k1")]
        self.codes: dict[str, dict] = {}
        self.jwks_requests = 0

    def approve(self, url: str) -> dict:
        """인가 화면에서 승인 — 콜백 쿼리를 반환한다."""
        q = {k: v[0] for k, v in parse_qs(urlparse(url).query).items()}
        assert q["code_challenge_method"] == "S256" and q["client_id"] == "rp"
        code = "code-" + q["state"][:10]
        self.codes[code] = q
        self.last = q
        return {"state": q["state"], "code": code}

    def token(self, q: dict) -> str:
        now = int(time.time())
        claims = {"iss": self.issuer, "aud": "rp", "sub": self.sub, "iat": now, "exp": now + 300, "nonce": q["nonce"], **self.claims}
        if "max_age" in q and "auth_time" not in self.claims:
            claims["auth_time"] = now
        for k in self.drop:
            claims.pop(k, None)
        return jwt.encode(claims, self.key, algorithm="RS256", headers={"kid": self.kid})

    def handle(self, request: httpx.Request) -> httpx.Response:
        if self.down:
            raise httpx.ConnectError("down", request=request)
        path = urlparse(str(request.url)).path.removeprefix("/realms/company")
        if path == "/.well-known/openid-configuration":
            return httpx.Response(200, json={
                "issuer": self.issuer, "authorization_endpoint": ISS + "/auth", "token_endpoint": ISS + "/token",
                "jwks_uri": ISS + "/jwks", "code_challenge_methods_supported": ["S256"]})
        if path == "/jwks":
            self.jwks_requests += 1
            return httpx.Response(200, json={"keys": self.keys})
        form = {k: v[0] for k, v in parse_qs(request.content.decode()).items()}
        q = self.codes.pop(form.get("code"), None)
        assert request.headers["authorization"] == "Basic " + base64.b64encode(b"rp:rp-secret").decode()
        challenge = base64.urlsafe_b64encode(hashlib.sha256(form["code_verifier"].encode()).digest()).rstrip(b"=").decode()
        if not q or q["code_challenge"] != challenge or q["redirect_uri"] != form["redirect_uri"]:
            return httpx.Response(400, json={"error": "invalid_grant"})
        return httpx.Response(200, json={"access_token": "at", "token_type": "Bearer", "id_token": self.token(q)})


@pytest.fixture()
async def op(client, duo_env, monkeypatch):  # noqa: F811
    fake = FakeOP()
    real = httpx.AsyncClient

    def _client(**kw):
        return real(transport=httpx.MockTransport(fake.handle), **kw)

    monkeypatch.setattr(idp.httpx, "AsyncClient", _client)
    idp._doc_cache.clear()
    await clear_settings()
    async with async_session() as s:
        await s.execute(delete(ExternalIdentity))
        await s.commit()
    yield fake
    await clear_settings()
    idp._doc_cache.clear()


async def _login(client, user, password=PW):
    return await client.post("/api/auth/login", json={"username": user.username, "password": password}, headers=web())


async def _admin(client):
    client.cookies.clear()
    admin = await make_user(is_admin=True)
    assert (await _login(client, admin)).status_code == 200
    return admin


async def _register(client, **over) -> dict:
    await _admin(client)
    body = {"id": "corp", "name": "회사 계정", "enabled": True, "template": "keycloak",
            "template_params": {"host": "sso.example.test", "realm": "company"}, "client_id": "rp", "client_secret": "rp-secret", **over}
    r = await client.post("/api/admin/auth/idp", json=body, headers=web())
    assert r.status_code == 201, r.text
    client.cookies.clear()
    return r.json()


async def _go(client, fake, **params):
    """로그인 화면의 버튼 → IdP 승인 → 콜백."""
    r = await client.get("/api/auth/idp/corp/start", params=params)
    assert r.status_code == 302 and r.headers["location"].startswith(ISS + "/auth?"), r.headers.get("location")
    return await client.get("/api/auth/idp/corp/callback", params=fake.approve(r.headers["location"]))


async def _me(client) -> str | None:
    r = await client.get("/api/auth/me")
    return r.json()["username"] if r.status_code == 200 else None


async def _links(user_id: str) -> list[ExternalIdentity]:
    async with async_session() as s:
        return list((await s.execute(select(ExternalIdentity).where(ExternalIdentity.user_id == user_id))).scalars())


async def _link(user, fake) -> None:
    async with async_session() as s:
        s.add(ExternalIdentity(user_id=user.id, provider_id="corp", subject=fake.sub))
        await s.commit()


async def _user(**where) -> User | None:
    async with async_session() as s:
        return (await s.execute(select(User).filter_by(**where))).scalar_one_or_none()


# ── 등록 정보 ───────────────────────────────────────────


async def test_nothing_changes_until_an_idp_is_registered(client, op):
    opts = (await client.get("/api/auth/login-options")).json()
    assert opts == {"idps": [], "local_login_disabled": False, "saml_slo": False}
    user = await make_user()
    r = await _login(client, user)
    assert r.status_code == 200 and "requires_2fa" not in r.json()
    assert (await client.get("/api/auth/idp/links")).json() == {"links": [], "available": []}
    client.cookies.clear()
    assert (await client.get("/api/auth/idp/corp/start")).headers["location"] == "/login?idp_error=unknown"


async def test_register_from_template_and_mask_secret(client, op):
    p = await _register(client)
    assert p["issuer"] == ISS and p["mfa_method"] == "acr" and p["mfa_acr"] == ["2"]
    assert p["has_client_secret"] is True and "rp-secret" not in json.dumps(p) and "client_secret_enc" not in p
    assert p["redirect_uri"].endswith("/api/auth/idp/corp/callback")
    # 사용자에게 영향을 주는 스위치는 모두 꺼진 상태로 시작한다
    assert not any(p[f] for f in idp.FLAGS)
    assert (await client.get("/api/auth/login-options")).json()["idps"] == [{"id": "corp", "name": "회사 계정"}]
    await _admin(client)
    # 템플릿이 관리하는 값은 '직접 수정'으로 지정하지 않으면 바뀌지 않는다
    r = await client.put("/api/admin/auth/idp/corp", json={"scopes": "openid"}, headers=web())
    assert r.json()["scopes"] == "openid email profile"
    r = await client.put("/api/admin/auth/idp/corp", json={"scopes": "openid", "overrides": ["scopes"]}, headers=web())
    assert r.json()["scopes"] == "openid"
    d = (await client.post("/api/admin/auth/idp/discover", json={"issuer": ISS}, headers=web())).json()
    assert d == {"ok": True, "issuer": ISS, "signing_keys": 1, "pkce_s256": True}
    for bad in ({"id": "corp"}, {"id": "UPPER CASE"}, {"id": "x", "template": "saml"},
                {"id": "x", "template": "keycloak", "template_params": {"host": "a/b", "realm": "r"}},
                {"id": "x", "template": "google", "trust_mfa": True},
                {"id": "x", "template": "oidc", "issuer": "http://idp.example.test"},
                {"id": "x", "template": "oidc", "issuer": ISS, "enabled": True, "client_id": "rp"},
                {"id": "x", "template": "oidc", "group_map": {"a": "no-such-group"}}):
        assert (await client.post("/api/admin/auth/idp", json=bad, headers=web())).status_code == 400, bad


async def test_every_template_renders(client, op):
    for tid, params, issuer in (("google", {}, "https://accounts.google.com"),
                                ("entra", {"tenant": "contoso.example"}, "https://login.microsoftonline.com/contoso.example/v2.0"),
                                ("okta", {"host": "company.okta.example"}, "https://company.okta.example"),
                                ("duo", {"host": "sso-1.sso.duo.example"}, "https://sso-1.sso.duo.example/oidc/rp")):
        p = await _register(client, id=tid, template=tid, template_params=params)
        assert p["issuer"] == issuer
    assert p["mfa_method"] == "amr"


# ── 계정의 결정 ─────────────────────────────────────────


async def test_matching_name_and_email_do_not_take_over_a_local_account(client, op):
    """로컬 계정의 이메일은 사용자명으로 만든 주소이다. 확인된 이메일이 같아도 연결하지 않는다."""
    await _register(client, link_by_email=True, jit=True)
    local = await make_user()
    admin = await make_user(is_admin=True, auth_source="ldap")
    for target in (local, admin):
        op.claims = {"email": target.email.upper(), "email_verified": True, "preferred_username": target.username}
        r = await _go(client, op, redirect="/mail")
        assert r.headers["location"] == "/login?idp_error=account_exists&redirect=%2Fmail"
        assert await _me(client) is None and not await _links(target.id)


async def test_verified_email_links_a_directory_account(client, op):
    await _register(client, link_by_email=True)
    user = await make_user(auth_source="ldap")
    op.claims = {"email": user.email, "email_verified": False}
    assert "idp_error=no_account" in (await _go(client, op)).headers["location"]
    op.claims["email_verified"] = True
    r = await _go(client, op, redirect="/mail")
    assert r.headers["location"] == "/mail" and await _me(client) == user.username
    # 이후에는 고유 ID 로 찾으므로 이메일이 바뀌어도 같은 계정이다
    client.cookies.clear()
    op.claims = {"email": "renamed@example.test", "email_verified": True}
    await _go(client, op)
    assert await _me(client) == user.username
    # 같은 이메일 주소를 물려받은 다른 사람(다른 고유 ID)은 연결하지 않는다
    client.cookies.clear()
    op.sub, op.claims = "someone-else", {"email": user.email, "email_verified": True}
    assert "idp_error=account_exists" in (await _go(client, op)).headers["location"]


async def test_jit_creates_account_without_trusting_unverified_email(client, op):
    await _register(client, jit=True)
    op.claims = {"email": "victim@corp.example", "email_verified": False, "preferred_username": "New.Person", "name": "새 사용자"}
    assert (await _go(client, op)).headers["location"] == "/"
    u = await _user(username="new.person")
    assert u.auth_source == "oidc" and u.password_hash is None and not u.is_admin
    assert u.email == "new.person@corp.idp.local"          # 확인되지 않은 주소는 저장하지 않는다
    # 그 주소가 확인된 사용자는 별도의 계정을 받는다
    client.cookies.clear()
    op.sub, op.claims = "victim", {"email": "victim@corp.example", "email_verified": True, "preferred_username": "New.Person"}
    await _go(client, op)
    v = await _user(email="victim@corp.example")
    assert v.username == "new.person2" and await _me(client) == "new.person2"


async def test_jit_never_uses_reserved_names_or_foreign_mailboxes(client, op, monkeypatch):
    from app.config import get_settings

    domain = get_settings().domain
    await _register(client, jit=True)
    op.claims = {"email": f"ceo@{domain}", "email_verified": True, "preferred_username": "postmaster"}
    await _go(client, op)
    u = await _user(external_id=f"corp:{op.sub}")
    assert u.username == "postmaster2" and u.email == "postmaster2@corp.idp.local"

    async def _taken(db, username, email, *, exclude_user_id):
        return False

    from app.auth import router as auth_router
    monkeypatch.setattr(auth_router, "_ldap_email_usable", _taken)
    client.cookies.clear()
    op.sub, op.claims = "shared", {"email": "shared@corp.example", "email_verified": True}
    assert "idp_error=mail_conflict" in (await _go(client, op)).headers["location"]
    assert await _user(external_id="corp:shared") is None


async def test_missing_subject_claim_is_not_replaced_by_sub(client, op):
    await _register(client, id="corp", template="entra", template_params={"tenant": "contoso"}, subject_claim="oid", jit=True,
                    overrides=["issuer"], issuer=ISS)
    op.claims = {"preferred_username": "x"}
    assert "idp_error=no_subject" in (await _go(client, op)).headers["location"]
    op.claims["oid"] = "object-1"
    await _go(client, op)
    assert await _user(external_id="corp:object-1") is not None


async def test_allowed_domains_apply_to_linked_accounts_too(client, op):
    await _register(client, allowed_domains=["@Corp.example"])
    user = await make_user()
    await _link(user, op)
    for claims, reason in (({"email": "a@other.example", "email_verified": True}, "domain"), ({}, "domain"),
                           ({"email": "a@corp.example", "email_verified": False}, "email_unverified")):
        op.claims = claims
        assert f"idp_error={reason}" in (await _go(client, op)).headers["location"]
    op.claims = {"email": "a@corp.example", "email_verified": True}
    await _go(client, op)
    assert await _me(client) == user.username


async def test_inactive_account_is_refused_and_recorded(client, op):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    async with async_session() as s:
        (await s.get(User, user.id)).is_active = False
        await s.commit()
    assert "idp_error=inactive" in (await _go(client, op)).headers["location"]
    async with async_session() as s:
        row = (await s.execute(select(AuditLog).where(AuditLog.action == "auth.idp.fail").order_by(AuditLog.created_at.desc()))).scalars().first()
    assert json.loads(row.details)["username"] == user.username


async def test_group_map_uses_group_ids_and_keeps_managers(client, op):
    from app.groups.models import Group, GroupMember

    async with async_session() as s:
        groups = [Group(name=f"g{i}-{time.time_ns()}") for i in range(2)]
        s.add_all(groups)
        await s.commit()
        a, b = (g.id for g in groups)
    await _register(client, group_map={"staff": a, "lead": b})
    user = await make_user()
    await _link(user, op)
    async with async_session() as s:
        s.add(GroupMember(group_id=b, user_id=user.id, role="manager"))
        # 이름을 변경해도 매핑이 유지된다
        (await s.get(Group, a)).name = f"renamed-{time.time_ns()}"
        await s.commit()

    async def member_of() -> set[str]:
        async with async_session() as s:
            return set((await s.execute(select(GroupMember.group_id).where(GroupMember.user_id == user.id))).scalars())

    op.claims = {"groups": ["staff", "unmapped"]}
    await _go(client, op)
    assert await member_of() == {a, b}
    op.claims = {"groups": []}
    await _go(client, op)
    assert await member_of() == {b}


# ── id_token 과 흐름의 검증 ─────────────────────────────


@pytest.mark.parametrize("tamper", ["aud", "iss", "exp", "nonce", "azp", "key", "alg", "issuer"])
async def test_id_token_is_validated(client, op, tamper):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    if tamper == "key":
        op.key = OTHER_KEY
    elif tamper == "alg":
        op.token = lambda q: jwt.encode({"iss": ISS, "aud": "rp", "sub": op.sub, "nonce": q["nonce"], "iat": 1, "exp": 9999999999},
                                        "x" * 32, algorithm="HS256")
    elif tamper == "issuer":
        op.issuer = "https://evil.example"
        assert "idp_error=unavailable" in (await client.get("/api/auth/idp/corp/start")).headers["location"]
        return
    else:
        op.claims = {"aud": {"aud": "other"}, "iss": {"iss": "https://evil.example"}, "exp": {"exp": 1000}, "nonce": {"nonce": "é"},
                     "azp": {"aud": ["rp", "other"], "azp": "other"}}[tamper]
    assert "idp_error=id_token" in (await _go(client, op)).headers["location"]
    assert await _me(client) is None


async def test_rotated_signing_key_is_fetched_once(client, op):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    await _go(client, op)
    client.cookies.clear()
    op.key, op.kid, op.keys = OTHER_KEY, "k2", [_jwk(OTHER_KEY, "k2")]
    before = op.jwks_requests
    await _go(client, op)
    assert await _me(client) == user.username and op.jwks_requests == before + 1


async def test_callback_needs_the_browser_that_started_the_flow(client, op):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    start = await client.get("/api/auth/idp/corp/start")
    q = op.approve(start.headers["location"])
    jar = dict(client.cookies)
    client.cookies.clear()
    assert (await client.get("/api/auth/idp/corp/callback", params=q)).headers["location"] == "/login?idp_error=browser"
    for k, v in jar.items():
        client.cookies.set(k, v)
    r = await client.get("/api/auth/idp/corp/callback", params=q)
    assert r.headers["location"] == "/" and await _me(client) == user.username
    # state 는 한 번만 사용할 수 있다
    assert (await client.get("/api/auth/idp/corp/callback", params=q)).headers["location"] == "/login?idp_error=state"


async def test_idp_failures_return_to_the_login_screen(client, op):
    await _register(client)
    start = await client.get("/api/auth/idp/corp/start", params={"redirect": "//evil.example"})
    q = op.approve(start.headers["location"])
    r = await client.get("/api/auth/idp/corp/callback", params={"state": q["state"], "error": "access_denied"})
    assert r.headers["location"] == "/login?idp_error=denied"
    # 콜백 처리 중 IdP 가 중단된 경우
    start = await client.get("/api/auth/idp/corp/start")
    q = op.approve(start.headers["location"])
    op.down = True
    assert (await client.get("/api/auth/idp/corp/callback", params=q)).headers["location"] == "/login?idp_error=token"
    idp._doc_cache.clear()
    assert (await client.get("/api/auth/idp/corp/start")).headers["location"] == "/login?idp_error=unavailable"


# ── 2단계 인증 ──────────────────────────────────────────


async def test_workspace_second_factor_still_applies(client, op):
    await _register(client)
    secret = pyotp.random_base32()
    user = await make_user(totp_secret=secret)
    await _link(user, op)
    op.claims = {"acr": "2"}                         # 인정하도록 지정하지 않았으므로 무시한다
    loc = (await _go(client, op, redirect="/mail")).headers["location"]
    assert loc.startswith("/login?pending=") and loc.endswith("&redirect=%2Fmail") and await _me(client) is None
    handle = parse_qs(urlparse(loc).query)["pending"][0]
    pending = (await client.get(f"/api/auth/idp/pending/{handle}")).json()
    assert pending["requires_2fa"] and pending["methods"] == ["totp"]
    assert (await client.get(f"/api/auth/idp/pending/{handle}")).status_code == 404
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": pending["temp_token"], "code": pyotp.TOTP(secret).now()}, headers=web())
    assert r.status_code == 200 and await _me(client) == user.username
    async with async_session() as s:
        row = (await s.execute(select(AuditLog).where(AuditLog.action == "auth.login", AuditLog.actor_id == user.id))).scalar_one()
    assert json.loads(row.details) == {"username": user.username, "amr": ["fed", "otp", "mfa"], "method": "totp", "idp": "corp", "how": "linked"}


async def test_trusted_idp_mfa_replaces_the_second_factor_and_enrollment(client, op):
    await _register(client, trust_mfa=True)
    user = await make_user(totp_secret=pyotp.random_base32())
    await _link(user, op)
    op.claims = {"acr": "1"}
    assert "pending=" in (await _go(client, op)).headers["location"]
    op.claims = {"acr": "2"}
    assert (await _go(client, op)).headers["location"] == "/" and await _me(client) == user.username
    # 2단계 필수 정책 — IdP 에서 2단계를 거친 세션에는 OTP 앱의 등록을 요구하지 않는다
    async with async_session() as s:
        (await s.get(User, user.id)).totp_secret = None
        await s.commit()
    await set_settings({"auth.require_2fa": "all"})
    from app.auth import security_policy
    security_policy.invalidate_cache()
    try:
        assert (await client.get("/api/auth/me")).json()["totp_setup_required"] is False
        client.cookies.clear()
        op.claims = {}
        await _go(client, op)
        assert (await client.get("/api/auth/me")).json()["totp_setup_required"] is True
    finally:
        await clear_settings(("auth.require_2fa",))
        security_policy.invalidate_cache()


async def test_duo_outage_policy_applies_after_idp_login(client, op):
    await _register(client)
    glass = await make_user(is_admin=True)
    await enable_duo(mode="required", break_glass=json.dumps([glass.username]))
    user = await make_user()
    await _link(user, op)
    FakeDuo.health_ok = False
    from app.auth import duo
    assert (await _go(client, op)).headers["location"] == "/login?duo_error=unavailable"
    await set_settings({"auth.duo.failmode": "open"})
    duo._health_cache.clear()
    assert (await _go(client, op, redirect="/mail")).headers["location"] == "/login?notice=duo_failopen&redirect=%2Fmail"
    assert await _me(client) == user.username


# ── 연결과 해제 ─────────────────────────────────────────


async def test_link_from_settings_requires_post_and_the_same_session(client, op):
    await _register(client)
    user, other = await make_user(), await make_user()
    await _login(client, user)
    # GET 이동으로는 연결을 시작할 수 없다(연결 CSRF)
    assert (await client.get("/api/auth/idp/links/corp")).status_code == 405
    r = await client.post("/api/auth/idp/links/corp", json={}, headers=web())
    q = op.approve(r.json()["auth_url"])
    # 진행 중에 다른 사용자로 로그인하면 거부한다
    await _login(client, other)
    r = await client.get("/api/auth/idp/corp/callback", params=q)
    assert r.headers["location"] == "/settings/security?idp_error=session" and not await _links(other.id)

    r = await client.post("/api/auth/idp/links/corp", json={}, headers=web())
    r = await client.get("/api/auth/idp/corp/callback", params=op.approve(r.json()["auth_url"]))
    assert r.headers["location"] == "/settings/security?idp_linked=corp" and len(await _links(other.id)) == 1
    # 다른 계정에 연결된 IdP 계정은 연결할 수 없다
    await _login(client, user)
    r = await client.post("/api/auth/idp/links/corp", json={}, headers=web())
    r = await client.get("/api/auth/idp/corp/callback", params=op.approve(r.json()["auth_url"]))
    assert "idp_error=linked_elsewhere" in r.headers["location"] and not await _links(user.id)

    await _login(client, other)
    links = (await client.get("/api/auth/idp/links")).json()
    assert links["links"][0]["can_unlink"] is True and links["available"] == []
    assert (await client.delete("/api/auth/idp/links/corp", headers=web())).status_code == 200
    assert not await _links(other.id)


async def test_unlink_is_refused_when_it_would_lock_the_user_out(client, op):
    await _register(client, jit=True)
    op.claims = {"preferred_username": "only-idp"}
    await _go(client, op)
    assert (await client.get("/api/auth/idp/links")).json()["links"][0]["can_unlink"] is False
    assert (await client.delete("/api/auth/idp/links/corp", headers=web())).status_code == 400
    # 관리자는 해제할 수 있다. 해제한 IdP 계정으로는 더 이상 로그인할 수 없다
    u = await _user(username="only-idp")
    await _admin(client)
    url = f"/api/admin/users/{u.id}/idp-links"
    assert (await client.get(url)).json()["links"][0]["provider_id"] == "corp"
    assert (await client.delete(f"{url}/corp", headers=web())).status_code == 200
    assert (await client.delete(f"{url}/corp", headers=web())).status_code == 404 and not await _links(u.id)


async def test_deleting_or_repointing_an_idp_does_not_hand_accounts_to_others(client, op):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    await _admin(client)
    r = await client.put("/api/admin/auth/idp/corp", json={"template_params": {"host": "new.example.test", "realm": "company"}}, headers=web())
    assert r.status_code == 409 and r.json()["detail"]["code"] == "links_affected" and r.json()["detail"]["count"] == 1
    r = await client.put("/api/admin/auth/idp/corp", headers=web(), json={
        "template_params": {"host": "new.example.test", "realm": "company"}, "links": "keep"})
    assert r.status_code == 200 and r.json()["linked"] == 1
    r = await client.put("/api/admin/auth/idp/corp", headers=web(), json={
        "template_params": {"host": "sso.example.test", "realm": "company"}, "links": "reset"})
    assert r.json()["linked"] == 0
    await _link(user, op)
    r = await client.delete("/api/admin/auth/idp/corp", headers=web())
    assert r.json() == {"ok": True, "links_removed": 1}
    # 같은 식별자로 다시 등록해도 이전 연결이 되살아나지 않는다
    await _register(client)
    assert "idp_error=no_account" in (await _go(client, op)).headers["location"]


async def test_deleting_a_user_removes_the_link(client, op):
    await _register(client, jit=True)
    op.claims = {"preferred_username": "leaver"}
    await _go(client, op)
    u = await _user(username="leaver")
    await _admin(client)
    r = await client.delete(f"/api/admin/users/{u.id}", params={"confirm": "leaver"}, headers=web())
    assert r.status_code == 200, r.text
    assert not await _links(u.id)
    client.cookies.clear()
    assert (await _go(client, op)).headers["location"] == "/" and await _me(client) == "leaver"


# ── 재인증 ──────────────────────────────────────────────


async def _stepup_on() -> None:
    from app.auth import stepup

    await set_settings({"auth.stepup.enabled": "true"})
    stepup.invalidate_cache()


async def test_passwordless_account_reauthenticates_at_the_idp(client, op):
    await _register(client, jit=True)
    op.claims = {"preferred_username": "nopw"}
    await _go(client, op)
    await _stepup_on()
    st = (await client.get("/api/auth/stepup/status")).json()
    assert st["methods"] == ["idp"] and st["idps"] == [{"id": "corp", "name": "회사 계정"}] and st["fresh"] is False
    create = {"name": "app", "scopes": ["mail"]}
    assert (await client.post("/api/auth/me/app-passwords", json=create, headers=web())).headers["x-stepup-required"] == "1"

    async def reauth() -> str:
        r = await client.post("/api/auth/stepup/idp", json={"provider_id": "corp", "return_to": "/settings/security"}, headers=web())
        url = r.json()["auth_url"]
        assert "prompt=login" in url and "max_age=0" in url
        return (await client.get("/api/auth/idp/corp/callback", params=op.approve(url))).headers["location"]

    # IdP 가 기존 세션을 사용한 경우
    op.claims["auth_time"] = int(time.time()) - 3600
    assert await reauth() == "/settings/security?stepup_error=not_reauthenticated"
    # 다른 사람의 IdP 계정
    del op.claims["auth_time"]
    mine, op.sub = op.sub, "someone-else"
    assert await reauth() == "/settings/security?stepup_error=not_linked"
    op.sub = mine
    assert (await client.get("/api/auth/stepup/status")).json()["fresh"] is False
    assert await reauth() == "/settings/security"
    assert (await client.get("/api/auth/stepup/status")).json()["fresh"] is True


async def test_idp_is_not_offered_when_a_password_is_available(client, op):
    await _register(client)
    user = await make_user()
    await _link(user, op)
    await _login(client, user)
    await _stepup_on()
    assert (await client.get("/api/auth/stepup/status")).json()["methods"] == ["password"]
    r = await client.post("/api/auth/stepup/idp", json={"provider_id": "corp"}, headers=web())
    assert r.status_code == 400


async def test_forced_reauth_login_needs_a_fresh_idp_login(client, op):
    """연동 앱의 prompt=login 으로 표시된 로그인 화면에서 IdP 의 기존 세션을 재사용하지 않는다."""
    await _register(client)
    user = await make_user()
    await _link(user, op)
    op.claims["auth_time"] = int(time.time()) - 3600
    assert "idp_error=not_reauthenticated" in (await _go(client, op, reauth="1")).headers["location"]
    # 화면의 매개변수를 삭제해도 인가 요청으로 돌아가는 로그인이면 재로그인을 요구한다
    back = "/oauth/authorize?client_id=x&_la=1"
    assert "idp_error=not_reauthenticated" in (await _go(client, op, redirect=back)).headers["location"]
    del op.claims["auth_time"]
    assert (await _go(client, op, reauth="1")).headers["location"] == "/"
    assert (await _go(client, op, redirect=back)).headers["location"] == back


async def test_forced_enrollment_accepts_the_login_that_just_finished(client, op):
    """인증 시각을 전달하지 않는 IdP 의 계정은 재인증할 수 없다. 2단계 등록이 강제되면 방금 완료한 로그인으로 등록할 수 있어야 한다."""
    from app.auth import security_policy

    await _register(client, jit=True)
    op.claims, op.drop = {"preferred_username": "enroll"}, ("auth_time",)
    await _go(client, op)
    await _stepup_on()
    setup = lambda: client.post("/api/auth/2fa/setup", headers=web())  # noqa: E731
    assert (await setup()).headers["x-stepup-required"] == "1"           # 등록이 강제되지 않은 계정은 재인증한다
    await set_settings({"auth.require_2fa": "all"})
    security_policy.invalidate_cache()
    try:
        secret = (await setup()).json()["secret"]
        r = await client.post("/api/auth/2fa/enable", json={"secret": secret, "code": pyotp.TOTP(secret).now()}, headers=web())
        assert r.status_code == 200, r.text
        # 로그인한 지 오래된 세션은 인정하지 않는다
        from app.auth import sessions
        user = await _user(username="enroll")
        old = await sessions.create_session(user.id, "", "", "", 3600, amr=["fed"], login_at=int(time.time()) - 3600)
        async with async_session() as s:
            (await s.get(User, user.id)).totp_secret = None
            await s.commit()
        from app.auth.deps import sign_value
        client.cookies.clear()
        client.cookies.set("ws_session", sign_value({"user_id": user.id, "tv": user.token_version, "sid": old, "amr": ["fed"]}))
        assert (await setup()).headers["x-stepup-required"] == "1"
    finally:
        await clear_settings(("auth.require_2fa",))
        security_policy.invalidate_cache()


# ── 비밀번호 로그인의 차단과 비상 계정 ──────────────────


async def test_block_requires_a_usable_break_glass_admin_and_a_login_method(client, op):
    admin = await _admin(client)
    url = "/api/admin/auth/local-login"
    assert (await client.put(url, json={"disabled": True}, headers=web())).status_code == 400
    member = await make_user()
    assert (await client.put(url, json={"disabled": True, "break_glass": [member.username]}, headers=web())).status_code == 400
    # 비상 계정이 있어도 다른 로그인 수단(외부 IdP·LDAP)이 없으면 거부한다
    assert (await client.put(url, json={"disabled": True, "break_glass": [admin.username]}, headers=web())).status_code == 400
    assert (await client.get(url)).json() == {"disabled": False, "break_glass": [], "break_glass_unusable": []}
    # IdP 별 차단도 비상 계정이 필요하다
    body = {"id": "corp", "enabled": True, "template": "oidc", "issuer": ISS, "client_id": "rp", "client_secret": "s"}
    assert (await client.post("/api/admin/auth/idp", json={**body, "block_local_password": True}, headers=web())).status_code == 400
    assert (await client.post("/api/admin/auth/idp", json=body, headers=web())).status_code == 201
    r = await client.put(url, json={"disabled": True, "break_glass": [admin.username]}, headers=web())
    assert r.status_code == 200 and r.json()["disabled"] is True
    # 차단한 동안 비상 계정이나 유일한 IdP 를 제거할 수 없다
    assert (await client.put(url, json={"break_glass": []}, headers=web())).status_code == 400
    assert (await client.put("/api/admin/auth/duo", json={"break_glass": []}, headers=web())).status_code == 400
    assert (await client.put("/api/admin/auth/idp/corp", json={"enabled": False}, headers=web())).status_code == 400
    assert (await client.delete("/api/admin/auth/idp/corp", headers=web())).status_code == 400
    assert (await client.get(url)).json()["break_glass"] == [admin.username]


async def test_idp_outage_while_passwords_are_blocked(client, op, duo_env):  # noqa: F811
    """비밀번호 로그인을 차단한 후 IdP 가 중단된 경우 — 비상 계정은 로그인하여 차단을 해제할 수 있다."""
    await _register(client)
    glass = await _admin(client)
    r = await client.put("/api/admin/auth/local-login", json={"disabled": True, "break_glass": [glass.username]}, headers=web())
    assert r.status_code == 200
    client.cookies.clear()
    user, other_admin = await make_user(), await make_user(is_admin=True)
    op.down = True
    idp._doc_cache.clear()
    assert (await client.get("/api/auth/idp/corp/start")).headers["location"] == "/login?idp_error=unavailable"
    for u in (user, other_admin):
        r = await _login(client, u)
        assert r.status_code == 403 and r.json()["code"] == "local_login_blocked"
        # 비밀번호가 틀리면 차단 여부를 알리지 않는다
        assert (await _login(client, u, "wrong")).status_code == 401
    r = await _login(client, glass)
    assert r.status_code == 200 and r.json()["notice"] == "break_glass" and glass.username in duo_env.notified
    r = await client.put("/api/admin/auth/local-login", json={"disabled": False}, headers=web())
    assert r.status_code == 200
    client.cookies.clear()
    assert (await _login(client, user)).status_code == 200


async def test_no_reset_link_while_passwords_are_blocked(client, op, monkeypatch):
    from app.auth import router as auth_router

    sent = []

    async def _send(to, username, url):
        sent.append(username)

    monkeypatch.setattr(auth_router, "_send_recovery_email", _send)
    glass, user = await make_user(is_admin=True, recovery_email="a@x.test"), await make_user(recovery_email="b@x.test")
    for blocked in (False, True):
        await set_settings({"auth.local_login_disabled": str(blocked).lower(), "auth.duo.break_glass": json.dumps([glass.username])})
        for u in (glass, user):
            assert (await client.post("/api/auth/forgot-password", json={"username": u.username}, headers=web())).status_code == 200
    assert sent == [glass.username, user.username, glass.username]


async def test_server_rescue_when_nobody_can_log_in(client, op):
    """비상 계정까지 사용할 수 없게 된 경우의 서버 명령(auth-rescue)."""
    from app import cli

    await _register(client, jit=True, block_local_password=False)
    op.claims = {"preferred_username": "idpadmin"}
    await _go(client, op)
    glass = await _admin(client)
    await client.put("/api/admin/auth/local-login", json={"disabled": True, "break_glass": [glass.username]}, headers=web())
    user = await make_user(is_admin=True)
    async with async_session() as s:
        (await s.get(User, glass.id)).is_active = False
        (await s.execute(select(User).where(User.username == "idpadmin"))).scalar_one().is_admin = True
        await s.commit()
    client.cookies.clear()
    op.down = True
    shown = "\n".join(await cli.auth_rescue())
    assert "비밀번호 로그인: 차단" in shown and "회사 계정" in shown and "사용할 수 있는 비상 계정: 없음" in shown
    assert (await _login(client, user)).status_code == 403
    shown = "\n".join(await cli.auth_rescue(local_login_on=True))
    assert "비밀번호 로그인: 허용" in shown
    assert (await _login(client, user)).status_code == 200
    # 관리자가 외부 IdP 계정뿐인 경우 — IdP 를 끄고 임시 비밀번호를 발급한다
    async with async_session() as s:
        name = (await s.execute(select(User).where(User.username == "idpadmin"))).scalar_one()
    client.cookies.clear()
    password = await cli.reset_admin("idpadmin")
    assert (await _login(client, name, password)).status_code == 401
    assert "외부 IdP: 없음" in "\n".join(await cli.auth_rescue(idp_off=True))
    assert (await _login(client, name, password)).status_code == 200
    # 연결은 유지되므로 IdP 를 다시 켜면 이전과 같이 로그인할 수 있다
    assert len(await _links(name.id)) == 1
    args = cli.build_parser().parse_args(["auth-rescue", "--local-login-on", "--idp-off"])
    assert args.local_login_on and args.idp_off


async def test_per_idp_block_covers_mail_and_ldap_but_not_app_passwords(client, op):
    from app.auth import protocol_guard, security_policy

    await _register(client)
    glass = await _admin(client)
    await client.put("/api/admin/auth/local-login", json={"break_glass": [glass.username]}, headers=web())
    r = await client.put("/api/admin/auth/idp/corp", json={"block_local_password": True}, headers=web())
    assert r.status_code == 200
    client.cookies.clear()
    linked, plain = await make_user(), await make_user()
    await _link(linked, op)
    await _link(glass, FakeOP())
    assert (await _login(client, linked)).status_code == 403
    assert (await _login(client, plain)).status_code == 200
    assert (await _login(client, glass)).status_code == 200
    async with async_session() as s:
        pol = await security_policy.get_policy(s)
        got = [await protocol_guard.account_password_permitted(s, pol, await s.get(User, u.id)) for u in (linked, plain, glass)]
    assert got == [False, True, True]
    # 본인은 관리자가 지정한 IdP 의 연결을 해제할 수 없다
    client.cookies.clear()
    await _go(client, op)
    assert (await client.delete("/api/auth/idp/links/corp", headers=web())).status_code == 400


async def test_admin_can_issue_a_reset_link_after_the_idp_is_removed(client, op):
    await _register(client, jit=True)
    op.claims = {"preferred_username": "orphan"}
    await _go(client, op)
    u = await _user(username="orphan")
    await _admin(client)
    url = f"/api/admin/users/{u.id}/password-reset-link"
    assert (await client.post(url, headers=web())).status_code == 400
    assert (await client.get("/api/admin/auth/idp")).json()["providers"][0]["idp_only"] == 1
    await client.delete("/api/admin/auth/idp/corp", headers=web())
    r = await client.post(url, headers=web())
    assert r.status_code == 200, r.text


# ── 시험 로그인 ─────────────────────────────────────────


async def test_trial_login_reports_without_changing_anything(client, op):
    await _register(client, enabled=False, jit=True)
    admin = await _admin(client)
    op.claims = {"email": "new@corp.example", "email_verified": True, "preferred_username": "trial", "acr": "2"}
    r = await client.post("/api/admin/auth/idp/corp/test", headers=web())
    r = await client.get("/api/auth/idp/corp/callback", params=op.approve(r.json()["auth_url"]))
    assert r.headers["location"].startswith("/admin/security/sources?idp_test=")
    handle = r.headers["location"].split("idp_test=")[1]
    result = (await client.get(f"/api/admin/auth/idp/test/{handle}")).json()
    assert result["ok"] and result["how"] == "jit" and result["mfa_evidence"] is True and result["claims"]["email_ok"] is True
    assert (await client.get(f"/api/admin/auth/idp/test/{handle}")).status_code == 404
    assert await _user(username="trial") is None and await _me(client) == admin.username
    # 일반 사용자는 시작할 수 없다
    client.cookies.clear()
    await _login(client, await make_user())
    assert (await client.post("/api/admin/auth/idp/corp/test", headers=web())).status_code == 403
