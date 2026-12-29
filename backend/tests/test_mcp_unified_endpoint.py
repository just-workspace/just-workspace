"""통합 커넥터 주소(/api/mcp) — 토큰 스코프에 따른 도구 노출, 이전 주소의 호환, 인가 요청의 스코프 처리.

실제 OAuth 토큰·개인 토큰으로 HTTP 요청을 전송하여 확인한다(인증·도구 판정을 대체하지 않는다).
"""
from __future__ import annotations

import contextlib
import json
from urllib.parse import parse_qs, urlparse

import jwt
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager

from app.mcp import http_server, server as registry
from app.mcp.http_server import READ_ENDPOINT, UNIFIED_ENDPOINT, WRITE_ENDPOINT
from tests.duo_fakes import clear_settings, duo_env, make_user, set_settings  # noqa: F401 — duo_env 는 fixture
from tests.test_duo_mfa import _authorize, _login

HEADERS = {"Content-Type": "application/json", "Accept": "application/json, text/event-stream"}
RW = "mcp:read mcp:write"


@pytest.fixture(autouse=True)
async def _env(client, monkeypatch):
    """앱 DB 를 사용하는 도구 두 개(읽기·쓰기)를 등록한다. 모듈 제한은 다른 시험의 범위이므로 모듈 없는 도구로 둔다."""
    await clear_settings(("mcp.",))
    ran: list[str] = []

    def tool(name, scope):
        async def handler(**_kw):
            ran.append(name)
            return {"ok": True}
        monkeypatch.setitem(registry.WORKSPACE_TOOLS, name, registry.Tool(
            name=name, description=name, parameters={"type": "object", "properties": {}},
            handler=handler, requires_user=False, scope=scope))
        from app.mcp import access
        monkeypatch.setitem(access.TOOL_MODULE, name, None)

    tool("t_read", "mcp:read")
    tool("t_write", "mcp:write")
    yield ran
    await clear_settings(("mcp.",))


@contextlib.asynccontextmanager
async def _mcp(monkeypatch):
    """운영과 같은 등록 함수(mount_mcp_http)로 구성한 앱에 연결한다."""
    monkeypatch.setattr(http_server, "session_manager",
                        StreamableHTTPSessionManager(app=http_server.mcp_server, json_response=False, stateless=True))
    app = FastAPI()
    await http_server.mount_mcp_http(app)
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as ac:
            yield ac
    finally:
        await http_server.unmount_mcp_http(app)


async def _oauth(user, resource: str, scope: str) -> str:
    from app.auth.oauth_provider import _create_access_token
    from app.db.session import async_session

    async with async_session() as db:
        token = await _create_access_token(db, user.id, scope=scope, aud=resource, client_id="dcr_x")
        await db.commit()
    return token


async def _pat(user, scopes: list[str]) -> str:
    from app.db.session import async_session
    from app.mcp import pat_store

    async with async_session() as db:
        token, _row = await pat_store.create_personal_token(db, user_id=user.id, name="t", scopes=scopes)
        await db.commit()
    return token


async def _rpc(ac, path, token, method, params=None):
    r = await ac.post(path, headers={**HEADERS, "Authorization": f"Bearer {token}"},
                      json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params or {}})
    if r.status_code != 200:
        return r.status_code, r
    if r.headers["content-type"].startswith("application/json"):
        return 200, r.json()
    return 200, json.loads([ln[5:] for ln in r.text.splitlines() if ln.startswith("data:")][-1])


async def _tools(ac, path, token) -> set[str] | int:
    st, body = await _rpc(ac, path, token, "tools/list")
    return {t["name"] for t in body["result"]["tools"]} & {"t_read", "t_write"} if st == 200 else st


async def _call(ac, path, token, name) -> dict:
    st, body = await _rpc(ac, path, token, "tools/call", {"name": name, "arguments": {}})
    assert st == 200
    return json.loads(body["result"]["content"][0]["text"])


# ── 권한 범위 ───────────────────────────────────────────


async def test_read_token_cannot_see_or_call_write_tools(client, _env, monkeypatch):
    u = await make_user()
    async with _mcp(monkeypatch) as ac:
        for token in (await _oauth(u, UNIFIED_ENDPOINT.resource, "mcp:read"), await _pat(u, ["mcp:read"])):
            assert await _tools(ac, "/api/mcp", token) == {"t_read"}
            r = await _call(ac, "/api/mcp", token, "t_write")
            assert r["ok"] is False
            assert (await _call(ac, "/api/mcp", token, "t_read"))["ok"] is True
    assert "t_write" not in _env


async def test_write_token_gets_both_and_admin_switch_applies(client, _env, monkeypatch):
    u = await make_user()
    async with _mcp(monkeypatch) as ac:
        token = await _oauth(u, UNIFIED_ENDPOINT.resource, RW)
        assert await _tools(ac, "/api/mcp", token) == {"t_read", "t_write"}
        assert await _tools(ac, "/api/mcp", await _pat(u, RW.split())) == {"t_read", "t_write"}
        # 관리자가 커넥터 쓰기를 끄면 이미 발급된 쓰기 토큰도 읽기만 가능하다
        await set_settings({"mcp.write_enabled": "false"})
        assert await _tools(ac, "/api/mcp", token) == {"t_read"}
        assert (await _call(ac, "/api/mcp", token, "t_write"))["ok"] is False
    assert "t_write" not in _env


async def test_token_without_read_scope_is_rejected(client, monkeypatch):
    u = await make_user()
    async with _mcp(monkeypatch) as ac:
        for scope in ("openid", "mcp:write"):
            assert await _tools(ac, "/api/mcp", await _oauth(u, UNIFIED_ENDPOINT.resource, scope)) == 401
        assert await _tools(ac, "/api/mcp", "not-a-token") == 401


# ── 이전 주소(1.1.0 에서 등록한 커넥터) ─────────────────────


async def test_existing_read_and_write_connectors_keep_working(client, _env, monkeypatch):
    """/read·/write 로 발급된 토큰과 이전 주소가 그대로 동작한다. 끝 슬래시가 없는 주소가 실제 요청 형식이다."""
    u = await make_user()
    async with _mcp(monkeypatch) as ac:
        read = await _oauth(u, READ_ENDPOINT.resource, RW)
        write = await _oauth(u, WRITE_ENDPOINT.resource, RW)
        # 읽기 전용 주소는 쓰기 스코프가 있는 토큰에도 쓰기 도구를 노출하지 않는다
        assert await _tools(ac, "/api/mcp/read", read) == {"t_read"}
        assert (await _call(ac, "/api/mcp/read", read, "t_write"))["ok"] is False
        assert await _tools(ac, "/api/mcp/write", write) == {"t_read", "t_write"}
        assert await _tools(ac, "/api/mcp/write", await _oauth(u, WRITE_ENDPOINT.resource, "mcp:read")) == 401
        # 다른 주소용으로 발급한 토큰은 사용할 수 없다(aud)
        assert await _tools(ac, "/api/mcp", read) == 401
        assert await _tools(ac, "/api/mcp/write", read) == 401
        assert await _tools(ac, "/api/mcp/read", write) == 401
    assert "t_write" not in _env


async def test_exact_path_is_not_redirected(client, monkeypatch):
    async with _mcp(monkeypatch) as ac:
        for path in ("/api/mcp", "/api/mcp/", "/api/mcp/read", "/api/mcp/write"):
            r = await ac.post(path, headers=HEADERS, json={})
            assert r.status_code == 401, path
            assert "resource_metadata=" in r.headers["www-authenticate"]
        r = await ac.post("/api/mcp", headers=HEADERS, json={})
        assert 'scope="mcp:read mcp:write"' in r.headers["www-authenticate"]


# ── 메타데이터와 인가 요청 ─────────────────────────────────


async def test_metadata_for_every_resource(client):
    base = "/.well-known/oauth-protected-resource"
    for path, ep in ((base, UNIFIED_ENDPOINT), (f"{base}/api/mcp", UNIFIED_ENDPOINT),
                     (f"{base}/api/mcp/read", READ_ENDPOINT), (f"{base}/api/mcp/write", WRITE_ENDPOINT)):
        r = await client.get(path)
        assert r.status_code == 200 and r.json()["resource"] == ep.resource, path


async def _token_scope(client, monkeypatch, *, allowed, resource, scope, dynamic=False):
    """인가 → 토큰 교환을 수행하고 (오류 | 토큰의 스코프)를 반환한다."""
    from app.auth import oauth_provider as op

    cfg = {**op.static_client_cfg("rp1", {"secret": "s", "redirect_uris": ["https://rp.example.test/cb"],
                                          "trusted": True, "scopes": allowed}), "dynamic": dynamic}

    async def lookup(_db, _cid):
        return cfg
    monkeypatch.setattr(op, "_lookup_client", lookup)
    r, verifier = await _authorize(client, scope=scope, **({"resource": resource} if resource else {}))
    assert r.status_code == 302, r.text
    q = parse_qs(urlparse(r.headers["location"]).query)
    if "error" in q:
        return q["error"][0]
    if dynamic:
        return "code"
    r = await client.post("/oauth/token", data={
        "grant_type": "authorization_code", "code": q["code"][0], "redirect_uri": "https://rp.example.test/cb",
        "client_id": "rp1", "client_secret": "s", "code_verifier": verifier})
    assert r.status_code == 200, r.text
    claims = jwt.decode(r.json()["access_token"], options={"verify_signature": False})
    assert r.json()["scope"] == claims["scope"]
    return set(claims["scope"].split())


async def test_authorize_drops_only_disallowed_mcp_scopes(client, duo_env, monkeypatch):
    """읽기만 허용된 클라이언트가 통합 주소에서 두 스코프를 요청하면 읽기 토큰을 발급한다."""
    await _login(client, await make_user())
    go = lambda **kw: _token_scope(client, monkeypatch, **kw)  # noqa: E731
    uni, wr = UNIFIED_ENDPOINT.resource, WRITE_ENDPOINT.resource
    assert await go(allowed=["mcp:read"], resource=uni, scope=RW) == {"mcp:read"}
    assert await go(allowed=["mcp:read"], resource=None, scope=RW) == {"mcp:read"}
    assert await go(allowed=["mcp:read", "mcp:write"], resource=uni, scope=RW) == {"mcp:read", "mcp:write"}
    # 제외하면 사용할 수 없는 토큰이 되는 요청과 MCP 가 아닌 스코프는 이전과 같이 거부한다
    assert await go(allowed=["mcp:read"], resource=wr, scope=RW) == "invalid_scope"
    assert await go(allowed=["mcp:read"], resource=uni, scope="mcp:write") == "invalid_scope"
    assert await go(allowed=["mcp:read"], resource=uni, scope="mcp:read groups") == "invalid_scope"
