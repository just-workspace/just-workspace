"""감사 1211 — 모듈 게이트(#58)와 모듈 제한 여부 분리(#65)의 재발 방지 테스트.

- 모듈을 비활성화하면 require_module 이 없는 라우터(채팅 등)도 403 이다.
- 그룹으로 제한한 모듈은 허용 그룹 외 사용자에게 403 이다(관리자는 허용).
- 게이트와 엔드포인트 인증이 같은 토큰으로 요청자를 식별한다(쿠키 해석 차이로 우회할 수 없다).
- 마지막 허용 그룹을 제외하거나 삭제해도 제한은 유지된다. 제한은 명시적으로만 해제된다.
"""
from __future__ import annotations

import pytest
from sqlalchemy import delete

from app.auth.deps import sign_value
from app.db.models import User
from app.db.session import async_session

H = {"Origin": "http://localhost:8000"}
_n = 0


async def make_user(is_admin: bool = False) -> User:
    global _n
    _n += 1
    async with async_session() as s:
        u = User(id=f"gate-{_n}", username=f"gate{_n}", display_name=f"사용자{_n}", email=f"gate{_n}@example.test",
                 is_active=True, is_admin=is_admin, token_version=0)
        s.add(u)
        await s.commit()
    return u


def _tok(user_id: str) -> str:
    return sign_value({"user_id": user_id, "tv": 0, "sid": "s-" + user_id})


async def _login(client, user):
    client.cookies.clear()
    client.cookies.set("ws_session", _tok(user.id))


@pytest.fixture()
async def clean(client):
    from app.db.models import SystemSetting
    from app.groups.models import Group, GroupMember, ModuleGrant
    from app.modules import gate

    async def _wipe():
        async with async_session() as s:
            await s.execute(delete(ModuleGrant))
            await s.execute(delete(GroupMember))
            await s.execute(delete(Group))
            await s.execute(delete(SystemSetting).where(SystemSetting.key.like("module.%")))
            await s.execute(delete(User).where(User.id.like("gate-%")))
            await s.commit()
        gate.invalidate()
        gate._last_recheck = 0.0
        from app.modules import registry
        registry._module_states.clear()

    await _wipe()
    yield
    await _wipe()


async def _set_enabled(module_id: str, enabled: bool):
    from app.modules.registry import set_module_enabled

    async with async_session() as s:
        assert await set_module_enabled(s, module_id, enabled)


def _module_403(r, module_id: str) -> bool:
    return r.status_code == 403 and (r.json() or {}).get("module") == module_id


@pytest.mark.asyncio
async def test_disabled_module_blocks_router_without_decorator(client, clean):
    u = await make_user()
    await _login(client, u)
    assert not _module_403(await client.get("/api/chat/channels"), "chat")
    await _set_enabled("chat", False)
    r = await client.get("/api/chat/channels")
    assert _module_403(r, "chat") and "비활성화" in r.json()["detail"]
    await _set_enabled("chat", True)
    assert not _module_403(await client.get("/api/chat/channels"), "chat")


@pytest.mark.asyncio
async def test_disabled_ai_keeps_admin_config_and_status_open(client, clean):
    admin = await make_user(is_admin=True)
    await _login(client, admin)
    await _set_enabled("ai", False)
    assert not _module_403(await client.get("/api/ai/status"), "ai")
    assert not _module_403(await client.get("/api/ai/config"), "ai")
    assert _module_403(await client.get("/api/ai/conversations"), "ai")


@pytest.mark.asyncio
async def test_group_restriction_enforced_for_api(client, clean):
    admin = await make_user(is_admin=True)
    member = await make_user()
    outsider = await make_user()
    await _login(client, admin)
    gid = (await client.post("/api/admin/groups", json={"name": "dev"}, headers=H)).json()["id"]
    assert (await client.post(f"/api/admin/groups/{gid}/members", json={"user_id": member.id},
                              headers=H)).status_code == 201
    r = await client.put(f"/api/admin/groups/{gid}/modules", json={"module_ids": ["chat"]}, headers=H)
    assert r.status_code == 200 and r.json()["admin_only_modules"] == []

    assert not _module_403(await client.get("/api/chat/channels"), "chat")   # 관리자 통과
    await _login(client, member)
    assert not _module_403(await client.get("/api/chat/channels"), "chat")
    await _login(client, outsider)
    r = await client.get("/api/chat/channels")
    assert _module_403(r, "chat") and "권한" in r.json()["detail"]


@pytest.mark.asyncio
async def test_last_grant_removal_keeps_restriction(client, clean):
    """감사 65 — 마지막 허용 그룹을 빼도 전원에게 열리지 않는다."""
    from app.groups import service as gs

    admin = await make_user(is_admin=True)
    user = await make_user()
    await _login(client, admin)
    gid = (await client.post("/api/admin/groups", json={"name": "dev2"}, headers=H)).json()["id"]
    await client.put(f"/api/admin/groups/{gid}/modules", json={"module_ids": ["git"]}, headers=H)
    # 칩을 끈다 → 허용 그룹 0, 제한 유지
    r = await client.put(f"/api/admin/groups/{gid}/modules", json={"module_ids": []}, headers=H)
    assert r.json()["admin_only_modules"] == ["git"]
    async with async_session() as s:
        assert await gs.user_can_access(s, user.id, "git") is False
        assert await gs.user_can_access(s, admin.id, "git", True) is True
    ov = (await client.get("/api/admin/groups/module-restrictions")).json()["modules"]
    assert {"module_id": "git", "restricted": True, "groups": []} in ov

    # 명시적으로 풀면 모두에게 열린다(감사 기록 포함)
    r = await client.put("/api/admin/groups/module-restrictions/git", json={"restricted": False}, headers=H)
    assert r.status_code == 200
    async with async_session() as s:
        assert await gs.user_can_access(s, user.id, "git") is True
        from sqlalchemy import select

        from app.db.models import AuditLog
        acts = (await s.execute(select(AuditLog.action).where(AuditLog.resource_id == "git"))).scalars().all()
        assert "module.restriction_set" in acts


@pytest.mark.asyncio
async def test_group_delete_keeps_restriction(client, clean):
    from app.groups import service as gs

    admin = await make_user(is_admin=True)
    user = await make_user()
    await _login(client, admin)
    gid = (await client.post("/api/admin/groups", json={"name": "dev3"}, headers=H)).json()["id"]
    await client.put(f"/api/admin/groups/{gid}/modules", json={"module_ids": ["board"]}, headers=H)
    assert (await client.delete(f"/api/admin/groups/{gid}", headers=H)).status_code == 204
    async with async_session() as s:
        assert await gs.user_can_access(s, user.id, "board") is False


@pytest.mark.asyncio
async def test_legacy_grants_without_flag_still_restrict(client, clean):
    """키가 없는 운영 데이터(예전 규칙) — 허용 그룹이 있으면 제한, 없으면 전체 허용."""
    from app.groups import service as gs
    from app.groups.models import Group, ModuleGrant

    user = await make_user()
    async with async_session() as s:
        g = Group(name="legacy")
        s.add(g)
        await s.flush()
        s.add(ModuleGrant(group_id=g.id, module_id="wiki"))
        await s.commit()
        assert await gs.user_can_access(s, user.id, "wiki") is False
        assert await gs.user_can_access(s, user.id, "tasks") is True
        mods = await gs.filter_modules(s, user.id, False, [{"id": "wiki"}, {"id": "tasks"}])
        assert [m["id"] for m in mods] == ["tasks"]


@pytest.mark.asyncio
async def test_dav_check_access_follows_module(client, clean):
    from app.modules import gate

    user = await make_user()
    await _set_enabled("calendar", False)
    async with async_session() as s:
        assert await gate.check_access(s, "calendar", user.id, "/calendars/x/") == gate.DENY_DISABLED
        assert await gate.check_access(s, "contacts", user.id, "/addressbooks/x/") is None


def test_module_for_path_mapping():
    from app.modules.gate import module_for_path

    assert module_for_path("/api/chat/channels") == "chat"
    # /ws/chat 은 공용 실시간 채널이라 게이트 대상이 아니다(채팅 판정은 websocket.py 가 이벤트 단위로)
    assert module_for_path("/ws/chat") is None
    assert module_for_path("/ws/wiki/collab/abc") == "wiki"
    assert module_for_path("/api/meetings/channel-calls") == "chat"
    assert module_for_path("/api/meetings/livekit/webhook") is None
    assert module_for_path("/api/meetings/rooms") == "meetings"
    assert module_for_path("/api/wopi/files/x") == "files"
    assert module_for_path("/api/files/list") == "files"
    assert module_for_path("/api/filesx") is None
    assert module_for_path("/api/admin/groups") is None
    # 다른 화면이 공용으로 사용하는 채팅 경로 — 본인 상태·접속 상태·담당자 선택 목록
    for p in ("/api/chat/me/status", "/api/chat/presence", "/api/chat/users"):
        assert module_for_path(p) is None
    assert module_for_path("/api/chat/users/x/profile") == "chat"
    assert module_for_path("/api/search") is None


# ── WebSocket 경로(/ws/wiki/collab) — 수락 전 4403 으로 닫는다 ──

async def _ws_call(path: str, headers: list[tuple[bytes, bytes]] | None = None, query: bytes = b""):
    from app.modules.gate import ModuleGateMiddleware

    reached: list[str] = []
    sent: list[dict] = []

    async def inner(scope, receive, send):
        reached.append(scope["path"])

    async def receive():
        return {"type": "websocket.connect"}

    async def send(msg):
        sent.append(msg)

    scope = {"type": "websocket", "path": path, "headers": headers or [], "query_string": query}
    await ModuleGateMiddleware(inner)(scope, receive, send)
    return reached, sent


def _session_cookie(user_id: str) -> list[tuple[bytes, bytes]]:
    return [(b"cookie", ("ws_session=" + _tok(user_id)).encode())]


@pytest.mark.asyncio
async def test_websocket_gate_closes_before_accept(client, clean):
    user = await make_user()
    reached, sent = await _ws_call("/ws/wiki/collab/doc1", _session_cookie(user.id))
    assert reached == ["/ws/wiki/collab/doc1"] and sent == []
    await _set_enabled("wiki", False)
    reached, sent = await _ws_call("/ws/wiki/collab/doc1", _session_cookie(user.id))
    assert reached == [] and sent == [{"type": "websocket.close", "code": 4403, "reason": "module forbidden"}]


@pytest.mark.asyncio
async def test_websocket_gate_group_restriction_uses_query_and_protocol_token(client, clean):
    import base64

    from app.groups import service as gs
    from app.modules import gate

    outsider = await make_user()
    async with async_session() as s:
        await gs.set_restricted(s, "wiki", True)
        await s.commit()
    gate.invalidate()
    tok = _tok(outsider.id)
    reached, sent = await _ws_call("/ws/wiki/collab/d", query=b"token=" + tok.encode())
    assert reached == [] and sent and sent[0]["code"] == 4403
    enc = base64.urlsafe_b64encode(tok.encode()).decode().rstrip("=")
    proto = [(b"sec-websocket-protocol", f"jw.bearer, jw.token.{enc}".encode())]
    reached, sent = await _ws_call("/ws/wiki/collab/d", proto)
    assert reached == [] and sent and sent[0]["code"] == 4403
    # 신원 없는 연결은 그룹 판정을 건너뛴다(엔드포인트 인증이 거절한다)
    reached, _ = await _ws_call("/ws/wiki/collab/d")
    assert reached == ["/ws/wiki/collab/d"]


@pytest.mark.asyncio
async def test_ws_chat_not_gated_when_chat_disabled(client, clean):
    """채팅 모듈을 꺼도 공용 실시간 채널(/ws/chat) 연결은 막지 않는다 — 알림·승인 배지·AI 작업 이벤트 유지."""
    user = await make_user()
    await _set_enabled("chat", False)
    reached, sent = await _ws_call("/ws/chat", _session_cookie(user.id))
    assert reached == ["/ws/chat"] and sent == []


@pytest.mark.asyncio
async def test_meetings_off_keeps_chat_call_status_and_webhook(client, clean):
    u = await make_user()
    await _login(client, u)
    await _set_enabled("meetings", False)
    assert _module_403(await client.get("/api/meetings/rooms"), "meetings")
    r = await client.get("/api/meetings/channel-calls")
    assert not _module_403(r, "meetings") and not _module_403(r, "chat")
    r = await client.post("/api/meetings/livekit/webhook", content=b"{}", headers=H)
    assert not _module_403(r, "meetings")
    await _set_enabled("chat", False)
    assert _module_403(await client.get("/api/meetings/channel-calls"), "chat")


@pytest.mark.asyncio
async def test_denial_recheck_is_rate_limited(client, clean, monkeypatch):
    """꺼진 모듈을 반복 조회해도 상태 재조회는 RECHECK_MIN_INTERVAL 에 한 번이다."""
    from app.modules import gate

    u = await make_user()
    await _login(client, u)
    await _set_enabled("chat", False)
    calls = []
    real = gate._load

    async def _counting(db):
        calls.append(1)
        return await real(db)

    monkeypatch.setattr(gate, "_load", _counting)
    monkeypatch.setattr(gate, "_RECHECK_AGE", 0.0)
    monkeypatch.setattr(gate, "RECHECK_MIN_INTERVAL", 60.0)
    for _ in range(10):
        assert _module_403(await client.get("/api/chat/channels"), "chat")
    assert len(calls) <= 2


# ── /ws/chat 안의 채팅 판정 — 연결은 유지하고 채팅 이벤트·동작만 거른다 ──

class _FakeConn:
    def __init__(self):
        self.got: list[dict] = []

    def offer(self, data):
        self.got.append(data)

    def stop(self):
        pass


def test_chat_user_event_classification():
    from app.realtime.socket import is_chat_user_event

    for t in ("channel_update", "mention_count", "thread_update", "draft_update", "call_state", "call_ring"):
        assert is_chat_user_event({"type": t})
    for t in ("notification", "approvals.count", "ai.artifact_job", "presence", "plugin:x:y"):
        assert not is_chat_user_event({"type": t})


@pytest.mark.asyncio
async def test_ws_chat_filters_chat_events_for_denied_user(client, clean):
    from app.realtime.socket import ConnectionManager

    user = await make_user()
    m = ConnectionManager()
    conn = _FakeConn()
    m.active[user.id] = {object(): conn}
    m.user_channels[user.id] = {"ch1"}

    assert await m.recheck_chat(user.id) is True
    await _set_enabled("chat", False)
    assert await m.recheck_chat(user.id) is False
    assert user.id in m.chat_denied and m.user_channels[user.id] == set()

    await m.route_user_event(user.id, {"type": "mention_count", "channel_id": "ch1", "count": 1})
    await m.route_user_event(user.id, {"type": "channel_update"})
    await m.route_user_event(user.id, {"type": "notification", "notification": {"id": "n1"}})
    await m.route_user_event(user.id, {"type": "approvals.count", "count": 2})
    assert [d["type"] for d in conn.got] == ["notification", "approvals.count"]
    assert m.user_channels[user.id] == set()

    # 다시 켜면 채널 구독과 채팅 이벤트가 돌아온다
    await _set_enabled("chat", True)
    assert await m.recheck_chat(user.id) is True
    assert user.id not in m.chat_denied
    await m.route_user_event(user.id, {"type": "mention_count", "channel_id": "ch1", "count": 1})
    assert conn.got[-1]["type"] == "mention_count"


@pytest.mark.asyncio
async def test_ws_chat_group_restriction_denies_outsider(client, clean):
    from app.realtime.socket import chat_allowed
    from app.groups import service as gs
    from app.modules import gate

    admin = await make_user(is_admin=True)
    outsider = await make_user()
    async with async_session() as s:
        await gs.set_restricted(s, "chat", True)
        await s.commit()
    gate.invalidate()
    assert await chat_allowed(outsider.id) is False
    assert await chat_allowed(admin.id) is True


# ── 게이트와 엔드포인트 인증의 요청자 식별 일치 ──


async def _restrict(module_id: str):
    from app.groups import service as gs
    from app.modules import gate

    async with async_session() as s:
        await gs.set_restricted(s, module_id, True)
        await s.commit()
    gate.invalidate()


@pytest.mark.asyncio
async def test_cookie_parsing_difference_does_not_bypass_group_limit(client, clean):
    """표준 라이브러리 SimpleCookie 는 잘못된 쌍에서 해석을 중단하지만 Starlette 는 계속한다.
    두 해석이 다르면 게이트는 익명으로 보고 엔드포인트는 인증에 성공한다."""
    u = await make_user()
    await _restrict("chat")
    client.cookies.clear()
    for prefix in ("", "a b=c; ", 'x={"k":1}; ', "bad\x01=1; "):
        r = await client.get("/api/chat/channels", headers={"cookie": prefix + "ws_session=" + _tok(u.id)})
        assert _module_403(r, "chat"), prefix


@pytest.mark.asyncio
async def test_websocket_identity_follows_endpoint_rules(client, clean):
    """다른 출처의 쿠키는 엔드포인트가 무시하고 토큰을 사용한다 — 게이트도 같은 토큰으로 판정한다."""
    outsider = await make_user()
    await _restrict("wiki")
    headers = [(b"cookie", b"ws_session=garbage"), (b"origin", b"https://other.example"), (b"host", b"ws.example")]
    reached, sent = await _ws_call("/ws/wiki/collab/d", headers, b"token=" + _tok(outsider.id).encode())
    assert reached == [] and sent[0]["code"] == 4403


@pytest.mark.asyncio
async def test_dav_collections_follow_module(client, clean):
    """휴대폰 동기화 경로 — 캘린더를 비활성화하면 일정 컬렉션이 403, 연락처는 그대로이다."""
    import base64

    from app.auth import me_security

    u = await make_user()
    real = me_security.verify_app_password

    async def ok(db, user, password, scope):
        return user.id == u.id

    me_security.verify_app_password = ok
    try:
        auth = {"Authorization": "Basic " + base64.b64encode(f"{u.username}:x".encode()).decode()}
        await _set_enabled("calendar", False)
        r = await client.request("PROPFIND", f"/dav/calendars/{u.username}/", headers=auth)
        assert r.status_code == 403
        r = await client.request("PROPFIND", f"/dav/addressbooks/{u.username}/", headers=auth)
        assert r.status_code == 207
        await _set_enabled("calendar", True)
        r = await client.request("PROPFIND", f"/dav/calendars/{u.username}/", headers=auth)
        assert r.status_code == 207
    finally:
        me_security.verify_app_password = real


@pytest.mark.asyncio
async def test_public_links_ignore_group_limit_but_not_disable(client, clean):
    """공개 링크는 익명으로 사용할 수 있으므로 로그인한 제한 대상 사용자에게도 동일하게 응답한다. 비활성화는 적용한다."""
    u = await make_user()
    await _restrict("files")
    await _login(client, u)
    assert _module_403(await client.get("/api/files/list"), "files")
    assert _module_403(await client.get("/api/files/shared-with-me"), "files")
    assert not _module_403(await client.get("/api/files/shared/no-such-token"), "files")
    await _set_enabled("files", False)
    assert _module_403(await client.get("/api/files/shared/no-such-token"), "files")


@pytest.mark.asyncio
async def test_module_list_identifies_bearer_clients(client, clean):
    """번들 앱은 쿠키 없이 Authorization 만 전송한다 — 허용된 그룹원과 관리자에게는 제한된 모듈도 표시한다(감사 93)."""
    from app.groups.models import Group, GroupMember, ModuleGrant

    member, other, admin = await make_user(), await make_user(), await make_user(is_admin=True)
    async with async_session() as s:
        s.add(Group(id="g-bearer", name="bearer"))
        await s.commit()
        s.add_all([GroupMember(group_id="g-bearer", user_id=member.id), ModuleGrant(group_id="g-bearer", module_id="chat")])
        await s.commit()

    async def listed(user) -> bool:
        client.cookies.clear()
        headers = {"Authorization": f"Bearer {_tok(user.id)}"} if user else {}
        r = await client.get("/api/platform/modules", headers=headers)
        return "chat" in {m["id"] for m in r.json()["modules"]}

    assert await listed(member) and await listed(admin)
    assert not await listed(other) and not await listed(None)
    await _login(client, member)                                   # 쿠키 로그인은 종전과 동일
    assert "chat" in {m["id"] for m in (await client.get("/api/platform/modules")).json()["modules"]}
