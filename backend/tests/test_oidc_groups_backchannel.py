"""OIDC 제공자 — groups 스코프·클레임 + Back-Channel Logout 1.0.

실제 FastAPI 앱에서 authorize → token → userinfo 를 수행하고, 로그아웃 경로가 RP 로
logout_token 을 전송하는지 확인한다. Redis 는 모의 객체, RP 는 httpx.MockTransport.
기존 클라이언트(Gitea 형 레거시·claude.ai MCP·데스크톱 앱) 회귀도 함께 확인한다.
"""

import base64
import hashlib
import json
import secrets
import uuid
from urllib.parse import parse_qs, urlparse

import httpx
import jwt
import pytest

from app.auth import backchannel
from app.auth import jwks as jwks_mod
from app.auth import oauth_provider as op
from app.auth import sessions as sess_mod
from app.auth.deps import sign_value
from app.db.models import User
from app.db.session import async_session
from app.groups.models import Group, GroupMember

ISS = "http://localhost:8000"   # conftest APP_URL
LAB_BCL = "https://lab.example.test/auth/backchannel-logout"
LAB_CB = "https://lab.example.test/auth/callback"


# ── 가짜 Redis ──────────────────────────────────────────────


class FakeRedis:
    def __init__(self):
        self.kv, self.sets = {}, {}

    async def setex(self, k, ttl, v):
        self.kv[k] = v

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def incr(self, k):
        self.kv[k] = str(int(self.kv.get(k) or 0) + 1)
        return int(self.kv[k])

    async def getdel(self, k):
        return self.kv.pop(k, None)

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)
            self.sets.pop(k, None)

    async def sadd(self, k, *v):
        self.sets.setdefault(k, set()).update(v)

    async def srem(self, k, *v):
        self.sets.get(k, set()).difference_update(v)

    async def smembers(self, k):
        return set(self.sets.get(k, set()))

    async def expire(self, k, ttl):
        return True

    async def scan_iter(self, match="*", count=None):
        prefix = match.rstrip("*")
        for k in list(self.kv) + list(self.sets):
            if k.startswith(prefix):
                yield k


class BrokenRedis(FakeRedis):
    """세션 레지스트리는 정상이고 백채널 추적만 조회 불가한 상황."""

    async def smembers(self, k):
        raise ConnectionError("redis down")


class RP:
    """MockTransport 로 수신하는 RP. ``plan`` 은 시도별 응답(정수=상태코드, 'err'=연결 실패)."""

    def __init__(self, plan=None):
        self.plan = list(plan or [])
        self.calls: list[httpx.Request] = []

    def handler(self, request: httpx.Request):
        self.calls.append(request)
        step = self.plan.pop(0) if self.plan else 200
        if step == "err":
            raise httpx.ConnectError("refused", request=request)
        return httpx.Response(step)

    def tokens(self):
        return [parse_qs(c.content.decode())["logout_token"][0] for c in self.calls]


@pytest.fixture()
async def env(client, monkeypatch):
    r = FakeRedis()

    async def _get():
        return r

    import app.chat.redis_client as rc
    monkeypatch.setattr(rc, "get_redis", _get)          # oauth_store (지연 import)
    monkeypatch.setattr(sess_mod, "get_redis", _get)
    monkeypatch.setattr(backchannel, "get_redis", _get)
    monkeypatch.setattr(backchannel, "RETRY_DELAYS", (0.0, 0.0))
    monkeypatch.setattr(backchannel, "_session_factory", async_session)
    rp = RP()
    monkeypatch.setattr(backchannel, "_transport", httpx.MockTransport(rp.handler))
    clients = {
        "netlab": {
            "secret": "lab-secret", "trusted": True, "client_name": "랩",
            "redirect_uris": [LAB_CB],
            "scopes": ["openid", "profile", "email", "groups"],
            "backchannel_logout_uri": LAB_BCL,
            "backchannel_logout_session_required": True,
        },
        # 운영 .env 의 레거시 Gitea 항목과 동일한 형태(scopes 없음, trusted)
        "portal-gitea": {
            "secret": "gitea-secret", "trusted": True, "pkce_optional": True,
            "redirect_uris": ["https://ws.example.test/git/user/oauth2/portal/callback"],
        },
        "claude-mcp": {
            "secret": "mcp-secret", "scopes": ["mcp:read"],
            "redirect_uris": ["https://claude.ai/api/mcp/auth_callback"],
        },
    }
    monkeypatch.setattr(op.settings, "oauth_clients_json", json.dumps(clients))
    yield {"client": client, "redis": r, "rp": rp, "clients": clients,
           "monkeypatch": monkeypatch}
    await backchannel.drain()


async def _user(is_admin=False, groups=()):
    uid = str(uuid.uuid4())
    async with async_session() as db:
        db.add(User(id=uid, username="u" + uid[:8], email=f"{uid[:8]}@x.test",
                    display_name="테스터", is_admin=is_admin, is_active=True, token_version=0))
        for name in groups:
            gid = str(uuid.uuid4())
            db.add(Group(id=gid, name=f"{name}" if name.lower() == "admin" else f"{name}-{uid[:4]}"))
            db.add(GroupMember(group_id=gid, user_id=uid))
        await db.commit()
    return uid


async def _group_names(uid):
    async with async_session() as db:
        from sqlalchemy import select
        rows = await db.execute(
            select(Group.name).join(GroupMember, GroupMember.group_id == Group.id)
            .where(GroupMember.user_id == uid))
        return sorted(rows.scalars().all())


async def _login(uid):
    sid = await sess_mod.create_session(uid, "10.0.0.5", "", "pytest", 3600)
    return sid, sign_value({"user_id": uid, "tv": 0, "sid": sid})


def _pkce():
    v = secrets.token_urlsafe(48)
    c = base64.urlsafe_b64encode(hashlib.sha256(v.encode()).digest()).rstrip(b"=").decode()
    return v, c


async def _flow(env, uid, client_id, scope, redirect_uri, *, cookie=None, secret=None,
                pkce=True, resource=None, nonce="n-1"):
    c = env["client"]
    if cookie is None:
        _, cookie = await _login(uid)
    params = {"response_type": "code", "client_id": client_id, "redirect_uri": redirect_uri,
              "scope": scope, "state": "st", "nonce": nonce}
    verifier = None
    if pkce:
        verifier, challenge = _pkce()
        params.update(code_challenge=challenge, code_challenge_method="S256")
    if resource:
        params["resource"] = resource
    r = await c.get("/oauth/authorize", params=params, cookies={"ws_session": cookie})
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert "code" in q, r.headers["location"]
    form = {"grant_type": "authorization_code", "code": q["code"][0],
            "redirect_uri": redirect_uri, "client_id": client_id}
    if secret:
        form["client_secret"] = secret
    if verifier:
        form["code_verifier"] = verifier
    t = await c.post("/oauth/token", data=form)
    assert t.status_code == 200, t.text
    return t.json(), cookie


async def _verify(token, aud):
    async with async_session() as db:
        key = await jwks_mod.get_active_key(db)
    return jwt.decode(token, key.public_pem, algorithms=["RS256"], audience=aud, issuer=ISS)


# ── discovery ───────────────────────────────────────────────


async def test_discovery_advertises_groups_and_backchannel(env):
    for path in ("/.well-known/openid-configuration", "/oauth/.well-known/openid-configuration",
                 "/.well-known/oauth-authorization-server"):
        m = (await env["client"].get(path)).json()
        assert "groups" in m["scopes_supported"]
        assert {"groups", "sid", "sub", "email"} <= set(m["claims_supported"])
        assert m["backchannel_logout_supported"] is True
        assert m["backchannel_logout_session_supported"] is True
        # 기존 필드는 유지
        assert m["issuer"] == ISS
        assert m["id_token_signing_alg_values_supported"] == ["RS256"]
        assert m["jwks_uri"] == f"{ISS}/oauth/jwks.json"
        assert {"openid", "profile", "email", "mcp:read", "mcp:write"} <= set(m["scopes_supported"])
        assert m["registration_endpoint"] == f"{ISS}/oauth/register"


# ── groups ──────────────────────────────────────────────────


async def test_groups_scope_emits_real_group_names_id_token_and_userinfo(env):
    uid = await _user(is_admin=False, groups=["netops", "lab-users"])
    tok, _ = await _flow(env, uid, "netlab", "openid profile email groups", LAB_CB,
                         secret="lab-secret")
    claims = await _verify(tok["id_token"], "netlab")
    expected = await _group_names(uid)
    assert claims["groups"] == expected and len(expected) == 2
    ui = (await env["client"].get("/oauth/userinfo",
                                  headers={"authorization": f"Bearer {tok['access_token']}"})).json()
    assert ui["groups"] == expected and ui["sub"] == uid


async def test_admin_marker_kept_first_and_admin_named_group_not_leaked(env):
    admin = await _user(is_admin=True, groups=["ops"])
    tok, _ = await _flow(env, admin, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    g = (await _verify(tok["id_token"], "netlab"))["groups"]
    assert g[0] == "admin" and g[1:] == [n for n in await _group_names(admin)]

    # 비관리자가 "Admin" 이라는 이름의 그룹에 속해도 관리자 표식이 생성되면 안 된다.
    plain = await _user(is_admin=False, groups=["Admin"])
    tok, _ = await _flow(env, plain, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    assert (await _verify(tok["id_token"], "netlab"))["groups"] == []


async def test_without_groups_scope_legacy_value_unchanged(env):
    """Gitea 형 레거시(스코프 목록 없음) — groups 스코프 없이 기존 값 그대로."""
    cb = env["clients"]["portal-gitea"]["redirect_uris"][0]
    admin = await _user(is_admin=True, groups=["ops"])
    tok, _ = await _flow(env, admin, "portal-gitea", "openid email profile", cb,
                         secret="gitea-secret", pkce=False)   # pkce_optional 기존 클라이언트
    c = await _verify(tok["id_token"], "portal-gitea")
    assert c["groups"] == ["admin"]
    assert c["nonce"] == "n-1" and c["preferred_username"].startswith("u")
    assert "refresh_token" in tok      # trusted → 기존과 동일
    plain = await _user(groups=["ops"])
    tok, _ = await _flow(env, plain, "portal-gitea", "openid email profile", cb,
                         secret="gitea-secret")
    assert (await _verify(tok["id_token"], "portal-gitea"))["groups"] == []
    ui = (await env["client"].get("/oauth/userinfo",
                                  headers={"authorization": f"Bearer {tok['access_token']}"})).json()
    assert ui["groups"] == []


async def test_restricted_clients_cannot_request_groups(env):
    """claude-mcp(mcp:read 만)·desktop-app(openid profile email)은 groups 를 요청할 수 없다."""
    uid = await _user()
    _, cookie = await _login(uid)
    for cid, cb in (("claude-mcp", "https://claude.ai/api/mcp/auth_callback"),
                    ("desktop-app", "http://127.0.0.1:53111/callback")):
        _, ch = _pkce()
        r = await env["client"].get("/oauth/authorize", params={
            "response_type": "code", "client_id": cid, "redirect_uri": cb,
            "scope": "openid groups", "code_challenge": ch, "code_challenge_method": "S256"},
            cookies={"ws_session": cookie})
        assert r.status_code == 302
        assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_scope"]


async def test_desktop_app_regression(env):
    uid = await _user(groups=["ops"])
    tok, _ = await _flow(env, uid, "desktop-app", "openid profile email",
                         "http://127.0.0.1:53111/callback", pkce=True)
    c = await _verify(tok["id_token"], "desktop-app")
    assert c["groups"] == [] and "sid" in c
    assert tok["refresh_token"]
    # 백채널 RP 가 아니므로 추적하지 않음
    assert not env["redis"].sets.get("bclu:" + uid)


async def test_claude_mcp_regression(env):
    uid = await _user(is_admin=True)
    async with async_session() as db:
        await op._record_consent(db, uid, "claude-mcp", ["mcp:read"])
    res = op._mcp_resource("read")
    tok, _ = await _flow(env, uid, "claude-mcp", "mcp:read",
                         "https://claude.ai/api/mcp/auth_callback",
                         secret="mcp-secret", pkce=True, resource=res)
    assert tok["refresh_token"] and tok["scope"] == "mcp:read"
    async with async_session() as db:
        at = await op.verify_access_token(db, tok["access_token"], audience=res)
    assert at["aud"] == res and at["scope"] == "mcp:read"
    assert (await _verify(tok["id_token"], "claude-mcp"))["groups"] == ["admin"]


# ── back-channel logout ─────────────────────────────────────


async def _lab_login(env, uid):
    tok, cookie = await _flow(env, uid, "netlab", "openid groups", LAB_CB, secret="lab-secret")
    return (await _verify(tok["id_token"], "netlab")), cookie


async def test_id_token_sid_is_derived_not_raw(env):
    uid = await _user()
    sid, cookie = await _login(uid)
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret", cookie=cookie)
    c = await _verify(tok["id_token"], "netlab")
    assert c["sid"] == backchannel.oidc_sid(sid) and c["sid"] != sid
    assert f"netlab\t{sid}" in env["redis"].sets["bclu:" + uid]


async def test_logout_sends_conformant_logout_token(env):
    uid = await _user()
    idt, cookie = await _lab_login(env, uid)
    r = await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie})
    assert r.status_code == 200
    await backchannel.drain()
    rp = env["rp"]
    assert len(rp.calls) == 1
    req = rp.calls[0]
    assert str(req.url) == LAB_BCL and req.method == "POST"
    assert req.headers["content-type"].startswith("application/x-www-form-urlencoded")
    token = rp.tokens()[0]
    hdr = jwt.get_unverified_header(token)
    assert hdr["typ"] == "logout+jwt" and hdr["alg"] == "RS256" and hdr["kid"]
    # JWKS 문서에 포함된 키로 검증됨(RP 의 검증 방식과 동일)
    jwks = (await env["client"].get("/oauth/jwks.json")).json()
    jwk = next(k for k in jwks["keys"] if k["kid"] == hdr["kid"])
    pub = jwt.algorithms.RSAAlgorithm.from_jwk(json.dumps(jwk))
    c = jwt.decode(token, pub, algorithms=["RS256"], audience="netlab", issuer=ISS)
    assert c["events"] == {"http://schemas.openid.net/event/backchannel-logout": {}}
    assert c["sub"] == uid and c["sid"] == idt["sid"]
    assert c["jti"] and isinstance(c["iat"], int) and c["exp"] - c["iat"] <= 120
    assert "nonce" not in c
    # 추적 기록은 정리됨
    assert not env["redis"].sets.get("bclu:" + uid)


async def test_jti_unique_per_token(env):
    a = backchannel.build_claims("netlab", "u", "s")
    b = backchannel.build_claims("netlab", "u", "s")
    assert a["jti"] != b["jti"]


async def test_only_logged_out_session_is_notified(env):
    uid = await _user()
    idt1, cookie1 = await _lab_login(env, uid)
    idt2, cookie2 = await _lab_login(env, uid)
    assert idt1["sid"] != idt2["sid"]
    await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie1})
    await backchannel.drain()
    sids = [jwt.decode(t, options={"verify_signature": False})["sid"] for t in env["rp"].tokens()]
    assert sids == [idt1["sid"]]


async def test_user_wide_revoke_notifies_every_session(env):
    """비밀번호 변경·재설정·관리자 강제 로그아웃·정지·삭제가 호출하는 경로."""
    uid = await _user()
    idt1, _ = await _lab_login(env, uid)
    idt2, _ = await _lab_login(env, uid)
    await sess_mod.revoke_user_sessions(uid)
    await backchannel.drain()
    got = sorted(jwt.decode(t, options={"verify_signature": False})["sid"]
                 for t in env["rp"].tokens())
    assert got == sorted([idt1["sid"], idt2["sid"]])


async def test_admin_deactivate_revokes_sessions_and_notifies(env):
    from app.admin.router import deactivate_user_endpoint

    admin = await _user(is_admin=True)
    uid = await _user()
    idt, _ = await _lab_login(env, uid)

    class _Req:
        client = None
        headers = {}

    async with async_session() as db:
        admin_u = await db.get(User, admin)
        await deactivate_user_endpoint(uid, _Req(), admin_u, db)
        u = await db.get(User, uid)
        assert u.is_active is False and u.token_version == 1
    await backchannel.drain()
    assert [jwt.decode(t, options={"verify_signature": False})["sid"]
            for t in env["rp"].tokens()] == [idt["sid"]]
    assert not env["redis"].sets.get("usess:" + uid)


async def test_logout_all_notifies(env):
    uid = await _user()
    await _lab_login(env, uid)
    await sess_mod.revoke_all_sessions()
    await backchannel.drain()
    assert len(env["rp"].calls) == 1


async def test_delivery_failure_does_not_block_logout(env):
    uid = await _user()
    sid, cookie = await _login(uid)
    await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret", cookie=cookie)
    env["rp"].plan = ["err", "err", "err", "err"]
    r = await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie})
    assert r.status_code == 200
    assert "ws_session" in r.headers.get("set-cookie", "")       # 쿠키 삭제
    assert await sess_mod.get_session(sid) is None                # 세션은 이미 종료
    await backchannel.drain()
    assert len(env["rp"].calls) == 3                              # 1 + 재시도 2


async def test_retry_on_5xx_then_success_and_no_retry_on_4xx(env):
    uid = await _user()
    _, cookie = await _lab_login(env, uid)
    env["rp"].plan = [503, 200]
    await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie})
    await backchannel.drain()
    assert len(env["rp"].calls) == 2

    env["rp"].calls.clear()
    uid2 = await _user()
    _, cookie2 = await _lab_login(env, uid2)
    env["rp"].plan = [400]
    await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie2})
    await backchannel.drain()
    assert len(env["rp"].calls) == 1


async def test_timeout_is_short():
    assert backchannel.SEND_TIMEOUT.read <= 3 and backchannel.SEND_TIMEOUT.connect <= 2


async def test_redis_failure_falls_back_to_sub_only_but_respects_session_required(env):
    mp = env["monkeypatch"]
    clients = dict(env["clients"])
    clients["other-rp"] = {"secret": "x", "redirect_uris": ["https://o.test/cb"],
                           "backchannel_logout_uri": "https://o.test/bcl"}
    mp.setattr(op.settings, "oauth_clients_json", json.dumps(clients))
    broken = BrokenRedis()

    async def _get():
        return broken

    mp.setattr(backchannel, "get_redis", _get)
    await backchannel.on_user_revoked("user-x")
    await backchannel.drain()
    calls = env["rp"].calls
    assert [str(c.url) for c in calls] == ["https://o.test/bcl"]   # netlab(sid 필수)는 제외
    c = jwt.decode(env["rp"].tokens()[0], options={"verify_signature": False})
    assert c["sub"] == "user-x" and "sid" not in c


async def test_no_backchannel_clients_means_no_side_effects(env):
    mp = env["monkeypatch"]
    mp.setattr(op.settings, "oauth_clients_json", json.dumps({
        "portal-gitea": env["clients"]["portal-gitea"]}))
    uid = await _user()
    _, cookie = await _login(uid)
    cb = env["clients"]["portal-gitea"]["redirect_uris"][0]
    tok, _ = await _flow(env, uid, "portal-gitea", "openid", cb, secret="gitea-secret",
                         cookie=cookie)
    await env["client"].post("/api/auth/logout", cookies={"ws_session": cookie})
    await backchannel.drain()
    assert env["rp"].calls == []
    assert not any(k.startswith(("bclu:", "bcls:"))
                   for k in list(env["redis"].kv) + list(env["redis"].sets))


async def test_dcr_client_cannot_register_backchannel_uri(env):
    r = await env["client"].post("/oauth/register", json={
        "redirect_uris": ["https://evil.test/cb"],
        "backchannel_logout_uri": "http://169.254.169.254/latest"})
    assert r.status_code == 201
    assert r.json()["client_id"] not in backchannel.bcl_clients()
    assert "backchannel_logout_uri" not in r.json()


@pytest.mark.parametrize("uri,ok", [
    ("https://lab.example.com/auth/backchannel-logout", True),
    ("https://lab.test/bcl#frag", False),
    ("http://lab.example.com/bcl", False),
    ("http://192.168.10.160:8080/bcl", True),
    ("http://netlab-api:8000/bcl", True),
    ("ftp://x/y", False),
    ("", False),
    (None, False),
])
def test_logout_uri_validation(uri, ok):
    assert backchannel.valid_logout_uri(uri) is ok


async def test_old_authorization_code_without_session_id_still_works(env):
    """배포 직전에 Redis 에 저장된 코드(session_id 필드 없음)도 교환된다."""
    from dataclasses import asdict
    import time
    from app.auth.oauth_store import AuthorizationCode

    uid = await _user()
    d = asdict(AuthorizationCode(user_id=uid, client_id="netlab", redirect_uri=LAB_CB,
                                 scope="openid", code_challenge=None, nonce=None,
                                 expires_at=time.time() + 60))
    d.pop("session_id")
    await env["redis"].setex("oauth:code:legacy", 60, json.dumps(d))
    t = await env["client"].post("/oauth/token", data={
        "grant_type": "authorization_code", "code": "legacy", "redirect_uri": LAB_CB,
        "client_id": "netlab", "client_secret": "lab-secret"})
    assert t.status_code == 200
    assert "sid" not in await _verify(t.json()["id_token"], "netlab")


# ── SSO 표준화 1단계 ─────────────────────────────────────────


async def test_access_token_is_rfc9068(env):
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    at = tok["access_token"]
    assert jwt.get_unverified_header(at)["typ"] == "at+jwt"
    c = await _verify(at, f"{ISS}/api")
    assert c["jti"] and c["client_id"] == "netlab" and c["aud"] == f"{ISS}/api"
    # id_token 은 액세스 토큰이 아니다 — userinfo 가 거부한다
    r = await env["client"].get("/oauth/userinfo", headers={"authorization": f"Bearer {tok['id_token']}"})
    assert r.status_code == 401 and "Bearer" in r.headers.get("www-authenticate", "")
    # POST 도 허용한다
    r = await env["client"].post("/oauth/userinfo", headers={"authorization": f"Bearer {at}"})
    assert r.status_code == 200 and r.json()["sub"] == uid


async def test_pkce_required_and_method_explicit(env):
    uid = await _user()
    _, cookie = await _login(uid)
    base = {"response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB,
            "scope": "openid", "state": "st"}
    r = await env["client"].get("/oauth/authorize", params=base, cookies={"ws_session": cookie})
    q = parse_qs(urlparse(r.headers["location"]).query)
    assert q["error"] == ["invalid_request"] and q["state"] == ["st"]
    _, ch = _pkce()
    r = await env["client"].get("/oauth/authorize", params={**base, "code_challenge": ch},
                                cookies={"ws_session": cookie})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_request"]   # method 생략 = plain
    # pkce_optional 이어도 MCP 스코프는 예외 불가
    env["clients"]["portal-gitea"]["scopes"] = ["openid", "mcp:read"]
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(env["clients"]))
    cb = env["clients"]["portal-gitea"]["redirect_uris"][0]
    r = await env["client"].get("/oauth/authorize", params={**base, "client_id": "portal-gitea",
                                "redirect_uri": cb, "scope": "mcp:read"}, cookies={"ws_session": cookie})
    assert parse_qs(urlparse(r.headers["location"]).query)["error"] == ["invalid_request"]


async def test_discovery_standard_fields(env):
    m = (await env["client"].get("/.well-known/openid-configuration")).json()
    assert m["response_modes_supported"] == ["query"]
    assert m["request_uri_parameter_supported"] is False
    assert "none" in m["token_endpoint_auth_methods_supported"]
    assert m["code_challenge_methods_supported"] == ["S256"]


async def test_refresh_foreign_client_does_not_burn_token(env):
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    rt = tok["refresh_token"]
    bad = await env["client"].post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt,
                                                        "client_id": "portal-gitea", "client_secret": "gitea-secret"})
    assert bad.status_code == 400
    ok = await env["client"].post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt,
                                                       "client_id": "netlab", "client_secret": "lab-secret"})
    assert ok.status_code == 200, ok.text
    # 사용한 토큰 재사용 → 체인 폐기
    again = await env["client"].post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": rt,
                                                          "client_id": "netlab", "client_secret": "lab-secret"})
    assert again.status_code == 400 and "reuse" in again.text


async def test_client_auth_basic_urlencoded_and_double_rejected(env):
    uid = await _user()
    env["clients"]["netlab"]["secret"] = "a:b+c"
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(env["clients"]))
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="a:b+c")
    from urllib.parse import quote_plus
    basic = base64.b64encode(f"netlab:{quote_plus('a:b+c')}".encode()).decode()
    r = await env["client"].post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": tok["refresh_token"]},
                                 headers={"authorization": f"Basic {basic}"})
    assert r.status_code == 200, r.text
    r2 = await env["client"].post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": r.json()["refresh_token"],
                                                       "client_secret": "a:b+c"},
                                  headers={"authorization": f"Basic {basic}"})
    assert r2.status_code == 401


@pytest.mark.parametrize("prompt", ["consent", "consent select_account consent"])
async def test_consent_approval_consumes_only_forced_prompt(env, prompt):
    """prompt=consent 승인 뒤 되돌아가는 요청에서 consent 만 빠진다(동의 화면 무한 반복 방지)."""
    env["clients"]["netlab"]["trusted"] = False
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(env["clients"]))
    c = env["client"]
    _, cookie = await _login(await _user())
    cookies = {"ws_session": cookie}
    _, challenge = _pkce()
    params = {
        "response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB,
        "scope": "openid", "state": "consent + &=한글", "nonce": "n-1",
        "code_challenge": challenge, "code_challenge_method": "S256",
    }
    original = {**params, "prompt": prompt}
    first = await c.get("/oauth/authorize", params=original, cookies=cookies)
    assert first.status_code == 302 and urlparse(first.headers["location"]).path == "/consent"
    decision = await c.post("/oauth/consent/decide", cookies=cookies,
                            json={"rq": _q(first)["rq"][0], "approve": True})
    assert decision.status_code == 200
    back = decision.json()["redirect"]
    expected = {k: [v] for k, v in params.items()}
    if "select_account" in prompt:
        expected["prompt"] = ["select_account"]
    assert back.startswith("/oauth/authorize?") and parse_qs(urlparse(back).query) == expected
    approved = await c.get(back, cookies=cookies)
    assert approved.status_code == 302 and approved.headers["location"].startswith(LAB_CB + "?")
    assert _q(approved)["code"] and _q(approved)["state"] == [params["state"]]

    # 새 강제 요청, 다른 사용자, 승인 범위 밖의 요청은 다시 동의를 받아야 한다.
    _, other = await _login(await _user())
    for response in (
        await c.get("/oauth/authorize", params=original, cookies=cookies),
        await c.get(back, cookies={"ws_session": other}),
        await c.get("/oauth/authorize", params={**params, "scope": "openid email"}, cookies=cookies),
    ):
        assert response.status_code == 302 and urlparse(response.headers["location"]).path == "/consent"


async def test_consent_deny_returns_state_and_iss(env):
    uid = await _user()
    _, cookie = await _login(uid)
    v, ch = _pkce()
    r = await env["client"].get("/oauth/authorize", params={
        "response_type": "code", "client_id": "claude-mcp", "redirect_uri": "https://claude.ai/api/mcp/auth_callback",
        "scope": "mcp:read", "state": "deny-st", "code_challenge": ch, "code_challenge_method": "S256",
        "resource": op._mcp_resource("read")}, cookies={"ws_session": cookie})
    assert r.status_code == 302
    loc = r.headers["location"]
    rq = parse_qs(urlparse(loc).query).get("rq", [None])[0]
    assert rq, loc
    d = await env["client"].post("/oauth/consent/decide", json={"rq": rq, "approve": False}, cookies={"ws_session": cookie})
    q = parse_qs(urlparse(d.json()["redirect"]).query)
    assert q["error"] == ["access_denied"] and q["state"] == ["deny-st"] and q["iss"] == [ISS]


# ── SSO 표준화 2단계 ─────────────────────────────────────────


def _q(r):
    return parse_qs(urlparse(r.headers["location"]).query)


async def test_discovery_step2_fields(env):
    m = (await env["client"].get("/.well-known/openid-configuration")).json()
    assert m["end_session_endpoint"] == f"{ISS}/oauth/logout"
    assert m["introspection_endpoint"] == f"{ISS}/oauth/introspect"
    assert "login" in m["prompt_values_supported"]


async def test_id_token_standard_claims_and_scope_filter(env):
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid profile email", LAB_CB, secret="lab-secret")
    c = await _verify(tok["id_token"], "netlab")
    assert c["at_hash"] == op._at_hash(tok["access_token"])
    assert isinstance(c["auth_time"], int) and c["auth_time"] <= c["iat"]
    assert c["email_verified"] is False and c["email"] and c["preferred_username"]
    tok2, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    c2 = await _verify(tok2["id_token"], "netlab")
    assert "email" not in c2 and "preferred_username" not in c2
    ui = (await env["client"].get("/oauth/userinfo", headers={"authorization": f"Bearer {tok2['access_token']}"})).json()
    assert set(ui) <= {"sub", "groups"}


async def test_revoke_access_token_and_introspect(env):
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    at = tok["access_token"]
    c = env["client"]
    auth = {"client_id": "netlab", "client_secret": "lab-secret"}
    i = (await c.post("/oauth/introspect", data={**auth, "token": at})).json()
    assert i["active"] is True and i["client_id"] == "netlab" and i["sub"] == uid
    ir = (await c.post("/oauth/introspect", data={**auth, "token": tok["refresh_token"]})).json()
    assert ir["active"] is True and ir["token_type"] == "refresh_token"
    # 타 클라이언트의 토큰은 비활성으로 응답한다(비-trusted 클라이언트)
    other = (await c.post("/oauth/introspect", data={"client_id": "claude-mcp", "client_secret": "mcp-secret", "token": at})).json()
    assert other == {"active": False}
    assert (await c.post("/oauth/introspect", data={"token": at})).status_code == 401
    # 액세스 토큰 폐기 → userinfo·introspect 모두 거부
    assert (await c.post("/oauth/revoke", data={**auth, "token": at})).status_code == 200
    assert (await c.get("/oauth/userinfo", headers={"authorization": f"Bearer {at}"})).status_code == 401
    assert (await c.post("/oauth/introspect", data={**auth, "token": at})).json() == {"active": False}


async def test_code_reuse_revokes_issued_tokens(env):
    uid = await _user()
    _, cookie = await _login(uid)
    v, ch = _pkce()
    c = env["client"]
    r = await c.get("/oauth/authorize", params={"response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB,
                    "scope": "openid", "state": "s", "code_challenge": ch, "code_challenge_method": "S256"},
                    cookies={"ws_session": cookie})
    code = _q(r)["code"][0]
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": LAB_CB, "client_id": "netlab",
            "client_secret": "lab-secret", "code_verifier": v}
    t = (await c.post("/oauth/token", data=form)).json()
    again = await c.post("/oauth/token", data=form)
    assert again.status_code == 400
    assert (await c.get("/oauth/userinfo", headers={"authorization": f"Bearer {t['access_token']}"})).status_code == 401
    rr = await c.post("/oauth/token", data={"grant_type": "refresh_token", "refresh_token": t["refresh_token"],
                                            "client_id": "netlab", "client_secret": "lab-secret"})
    assert rr.status_code == 400


async def test_rp_initiated_logout(env):
    env["clients"]["netlab"]["post_logout_redirect_uris"] = ["https://lab.example.test/bye"]
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(env["clients"]))
    uid = await _user()
    tok, cookie = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    c = env["client"]
    # 미등록 주소 → 400
    bad = await c.get("/oauth/logout", params={"id_token_hint": tok["id_token"], "post_logout_redirect_uri": "https://evil.test/"},
                      cookies={"ws_session": cookie})
    assert bad.status_code == 400
    # hint 없이 GET → 확인 화면(세션 유지)
    page = await c.get("/oauth/logout", params={"client_id": "netlab"}, cookies={"ws_session": cookie})
    assert page.status_code == 200 and 'name="confirm"' in page.text
    sid = (await _login_sid(cookie))
    assert await sess_mod.get_session(sid) is not None
    # 유효한 hint + 등록 주소 → 바로 로그아웃, state 전달
    r = await c.get("/oauth/logout", params={"id_token_hint": tok["id_token"], "post_logout_redirect_uri": "https://lab.example.test/bye",
                    "state": "z"}, cookies={"ws_session": cookie})
    assert r.status_code == 302 and r.headers["location"] == "https://lab.example.test/bye?state=z"
    assert await sess_mod.get_session(sid) is None


async def _login_sid(cookie):
    from app.auth.deps import unsign_value
    return unsign_value(cookie)["sid"]


async def test_prompt_login_forces_reauth(env):
    uid = await _user()
    _, cookie = await _login(uid)
    v, ch = _pkce()
    params = {"response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB, "scope": "openid", "state": "s",
              "code_challenge": ch, "code_challenge_method": "S256", "prompt": "login"}
    r = await env["client"].get("/oauth/authorize", params=params, cookies={"ws_session": cookie})
    loc = r.headers["location"]
    assert loc.startswith("/login?force=1&redirect=")
    back = parse_qs(urlparse(loc).query)["redirect"][0]
    assert "prompt=login" not in back and "_la=" in back
    # 이전 세션 그대로 복귀하면 다시 로그인 화면으로
    r2 = await env["client"].get(back, cookies={"ws_session": cookie})
    assert r2.headers["location"].startswith("/login?force=1")
    # 새로 로그인(세션 created 가 _la 이후) → 코드 발급
    import time as _t
    la = int(parse_qs(urlparse(back).query)["_la"][0])
    sid = await sess_mod.create_session(uid, "10.0.0.5", "", "pytest", 3600)
    rec = json.loads(env["redis"].kv[sess_mod._SESS + sid]); rec["created"] = la + 1
    env["redis"].kv[sess_mod._SESS + sid] = json.dumps(rec)
    fresh = sign_value({"user_id": uid, "tv": 0, "sid": sid})
    r3 = await env["client"].get(back, cookies={"ws_session": fresh})
    assert "code" in _q(r3)


# ── SSO 표준화 3단계 ─────────────────────────────────────────


async def test_key_rotation_prepublish_promote_prune(env):
    from datetime import datetime, timedelta, timezone
    from sqlalchemy import select
    from app.db.models import OAuthSigningKey
    async with async_session() as db:
        active = await jwks_mod.get_active_key(db)
        t0 = datetime.now(timezone.utc)
        assert await jwks_mod.maintain(db, now=t0) == "none"
        t1 = (active.created_at if active.created_at.tzinfo else active.created_at.replace(tzinfo=timezone.utc)) + timedelta(days=89, hours=1)
        assert await jwks_mod.maintain(db, now=t1) == "prepublish"
        doc = await jwks_mod.jwks_document(db)
        assert len(doc["keys"]) >= 2   # 다음 키가 JWKS 에 먼저 게시된다
        old_kid = active.kid
        # 서명은 아직 기존 키로 수행한다
        assert (await jwks_mod.get_active_key(db)).kid == old_kid
        t2 = t1 + timedelta(days=1, hours=1)
        assert await jwks_mod.maintain(db, now=t2) == "promote"
        new = await jwks_mod.get_active_key(db)
        assert new.kid != old_kid
        kids = {k["kid"] for k in (await jwks_mod.jwks_document(db))["keys"]}
        assert old_kid in kids        # 폐기 키는 보존 기간 동안 유지된다
        await jwks_mod.maintain(db, now=t2 + timedelta(days=8))
        kids = {k["kid"] for k in (await jwks_mod.jwks_document(db))["keys"]}
        assert old_kid not in kids and new.kid in kids


async def test_resource_allowlist(env):
    uid = await _user()
    _, cookie = await _login(uid)
    v, ch = _pkce()
    r = await env["client"].get("/oauth/authorize", params={
        "response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB, "scope": "openid", "state": "s",
        "code_challenge": ch, "code_challenge_method": "S256", "resource": "https://evil.test/api"},
        cookies={"ws_session": cookie})
    assert _q(r)["error"] == ["invalid_target"]


def _rsa_jwk():
    from cryptography.hazmat.primitives.asymmetric import rsa
    k = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pub = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(k.public_key()))
    pub.update(kid="svc-1", alg="RS256", use="sig")
    return k, pub


async def test_client_credentials_with_private_key_jwt(env):
    import time as _t
    key, pub = _rsa_jwk()
    env["clients"]["svc-a"] = {"grant_types": ["client_credentials"], "scopes": ["reports:read"],
                               "jwks": {"keys": [pub]}, "redirect_uris": []}
    env["clients"]["netlab"]["grant_types"] = ["authorization_code", "refresh_token"]
    env["monkeypatch"].setattr(op.settings, "oauth_clients_json", json.dumps(env["clients"]))
    c = env["client"]

    def assertion(jti, aud=f"{ISS}/oauth/token", exp=300):
        now = int(_t.time())
        return jwt.encode({"iss": "svc-a", "sub": "svc-a", "aud": aud, "iat": now, "exp": now + exp, "jti": jti},
                          key, algorithm="RS256", headers={"kid": "svc-1"})

    form = {"grant_type": "client_credentials", "client_assertion_type": "urn:ietf:params:oauth:client-assertion-type:jwt-bearer"}
    r = await c.post("/oauth/token", data={**form, "client_assertion": assertion("j1")})
    assert r.status_code == 200, r.text
    tok = r.json()
    assert tok["scope"] == "reports:read" and "refresh_token" not in tok and "id_token" not in tok
    claims = await _verify(tok["access_token"], f"{ISS}/api")
    assert claims["sub"] == "svc-a" and claims["client_id"] == "svc-a"
    # 동일 jti 재사용·잘못된 aud·장기 assertion 은 거부한다
    assert (await c.post("/oauth/token", data={**form, "client_assertion": assertion("j1")})).status_code == 401
    assert (await c.post("/oauth/token", data={**form, "client_assertion": assertion("j2", aud="https://x.test")})).status_code == 401
    assert (await c.post("/oauth/token", data={**form, "client_assertion": assertion("j3", exp=3600)})).status_code == 401
    # 허용되지 않은 스코프·클라이언트
    assert (await c.post("/oauth/token", data={**form, "client_assertion": assertion("j4"), "scope": "mcp:read"})).status_code == 400
    nl = await c.post("/oauth/token", data={"grant_type": "client_credentials", "client_id": "netlab", "client_secret": "lab-secret"})
    assert nl.status_code == 400 and nl.json()["error"] == "unauthorized_client"
    # 사용자 토큰이 아니므로 userinfo 사용 불가
    assert (await c.get("/oauth/userinfo", headers={"authorization": f"Bearer {tok['access_token']}"})).status_code in (401, 403)


async def test_discovery_step3(env):
    m = (await env["client"].get("/.well-known/openid-configuration")).json()
    assert "client_credentials" in m["grant_types_supported"]
    assert "private_key_jwt" in m["token_endpoint_auth_methods_supported"]


# ── 데스크톱 링크 로그인 POST ────────────────────────────────


async def test_link_login_post_requires_header_and_is_one_time(env):
    uid = await _user()
    _, cookie = await _login(uid)
    c = env["client"]
    tok = (await c.post("/api/auth/link-token", cookies={"ws_session": cookie})).json()["token"]
    # 헤더 없는 POST(다른 사이트의 폼 모방)는 거부한다 — 토큰은 소비되지 않는다
    r = await c.post("/api/auth/link-login", data={"token": tok, "redirect": "/mail"})
    assert r.status_code == 403
    r = await c.post("/api/auth/link-login", data={"token": tok, "redirect": "/mail"},
                     headers={"x-jw-link-login": "1", "origin": "null"})
    assert r.status_code == 303 and r.headers["location"] == "/mail"
    assert "ws_session=" in r.headers.get("set-cookie", "") and r.headers["cache-control"] == "no-store"
    again = await c.post("/api/auth/link-login", data={"token": tok}, headers={"x-jw-link-login": "1"})
    assert again.status_code == 401
    # 열린 리다이렉트 방지 유지
    tok2 = (await c.post("/api/auth/link-token", cookies={"ws_session": cookie})).json()["token"]
    r = await c.post("/api/auth/link-login", data={"token": tok2, "redirect": "//evil.example"},
                     headers={"x-jw-link-login": "1"})
    assert r.headers["location"] == "/"


# ── 구형 GET 링크 로그인 출처 제한·세션 수명 정책·Bearer 로그아웃·인가 세션 판정 ──


async def test_link_login_get_blocks_cross_site_and_session_follows_policy(env):
    """구형 GET 링크 로그인은 배포된 데스크톱(0.5.6 이하) 호환을 위해 남기되, 다른 사이트에서 시작한 이동
    (Sec-Fetch-Site: cross-site·same-site)은 로그인 CSRF 경로라 거부한다. 세션은 관리자 세션 시간을 따른다."""
    from app.auth import deps as _deps
    from app.auth.deps import unsign_value
    from app.db.models import SystemSetting

    uid = await _user()
    _, cookie = await _login(uid)
    c = env["client"]
    tok = (await c.post("/api/auth/link-token", cookies={"ws_session": cookie})).json()["token"]
    for site in ("cross-site", "same-site"):
        r = await c.get("/api/auth/link-login", params={"token": tok, "redirect": "/mail"},
                        headers={"sec-fetch-site": site})
        assert r.status_code == 403
    assert f"link_token:{tok}" in env["redis"].kv              # 거부된 시도로 토큰이 소비되지 않는다
    # 데스크톱 앱 loadURL 이 시작한 이동(Sec-Fetch-Site: none)은 받는다
    r = await c.get("/api/auth/link-login", params={"token": tok, "redirect": "/mail"},
                    headers={"sec-fetch-site": "none"})
    assert r.status_code == 303 and r.headers["location"] == "/mail"
    assert "ws_session=" in r.headers.get("set-cookie", "")
    tok = (await c.post("/api/auth/link-token", cookies={"ws_session": cookie})).json()["token"]

    async with async_session() as db:
        await db.merge(SystemSetting(key="auth.session_hours", value="1"))
        await db.commit()
    _deps._session_cache.clear()
    try:
        r = await c.post("/api/auth/link-login", data={"token": tok, "redirect": "/mail"},
                         headers={"x-jw-link-login": "1"})
        assert r.status_code == 303
        sc = r.headers.get("set-cookie", "")
        assert "Max-Age=3600" in sc                              # 8시간 고정이 아니라 정책값(1시간)
        val = sc.split("ws_session=", 1)[1].split(";", 1)[0].strip('"')
        data = unsign_value(val)
        assert data["user_id"] == uid and data["sid"]                # 일반 로그인과 동일한 서명 형식
    finally:
        async with async_session() as db:
            row = await db.get(SystemSetting, "auth.session_hours")
            if row is not None:
                await db.delete(row)
                await db.commit()
        _deps._session_cache.clear()


async def test_logout_with_bearer_revokes_server_session(env):
    uid = await _user()
    sid, token = await _login(uid)
    assert sess_mod._SESS + sid in env["redis"].kv
    r = await env["client"].post("/api/auth/logout", headers={"authorization": f"Bearer {token}"})
    assert r.status_code == 200
    assert sess_mod._SESS + sid not in env["redis"].kv


async def test_authorize_applies_idle_logout_and_2fa_enrollment(env, monkeypatch):
    """/oauth/authorize 도 일반 API 와 동일하게 유휴 로그아웃과 2단계 등록 강제를 적용한다."""
    from app.auth import security_policy

    pol = {**security_policy.DEFAULTS}

    async def _pol(db=None):
        return pol

    monkeypatch.setattr(security_policy, "get_policy_cached", _pol)
    uid = await _user()
    sid, cookie = await _login(uid)
    _, ch = _pkce()
    params = {"response_type": "code", "client_id": "netlab", "redirect_uri": LAB_CB, "scope": "openid", "state": "s",
              "code_challenge": ch, "code_challenge_method": "S256"}

    async def _authorize(**kw):
        r = await env["client"].get("/oauth/authorize", params={**params, **kw}, cookies={"ws_session": cookie})
        return r.headers["location"]

    assert "code=" in await _authorize()
    pol["require_2fa"] = "all"
    loc = await _authorize()
    assert loc.startswith("/settings/security?enroll=1&next=")
    # 등록을 마치면 같은 인가 요청으로 복귀하도록 원래 주소를 싣는다
    assert parse_qs(urlparse(loc).query)["next"][0].startswith("/oauth/authorize?")
    assert "error=interaction_required" in await _authorize(prompt="none")
    pol.update(require_2fa="off", idle_timeout_minutes=15)
    rec = json.loads(env["redis"].kv[sess_mod._SESS + sid])
    rec["last_seen"] -= 3600
    env["redis"].kv[sess_mod._SESS + sid] = json.dumps(rec)
    assert (await _authorize()).startswith("/login?redirect=")
    assert sess_mod._SESS + sid not in env["redis"].kv
