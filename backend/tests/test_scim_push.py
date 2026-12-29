"""SCIM 내보내기 프로비저닝(app/scim_push) — 가짜 SCIM 서버(httpx.MockTransport)로 확인한다.

- 생성·필터로 기존 원격 사용자 연결·변경 없으면 생략·수정·정지 시 비활성화·완전 삭제 선택
- 그룹 전송(구성원 원격 id)·409 연결·404 재생성·429 재시도·PUT 405 → PATCH 전환·리다이렉트 거부
- 토큰 암호화 저장·API 응답에 토큰 없음, SSRF 거부, 관리자 전용, 감사 기록
"""

import asyncio
import json
import os
import sys
import types
from datetime import datetime, timezone

if os.name == "nt" and "resource" not in sys.modules:  # files.indexer 가 유닉스 전용 resource 를 import
    sys.modules["resource"] = types.ModuleType("resource")

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.groups.models  # noqa: F401
import app.scim_push.models  # noqa: F401
from app.admin import router as admin_router
from app.db.models import AuditLog, Base, User
from app.groups.models import Group, GroupMember
from app.mail.crypto import decrypt_password, encrypt_password
from app.mcp.filetools import safe_fetch
from app.scim_push import client as scim_client
from app.scim_push import engine, guard
from app.scim_push import router as scim_router
from app.scim_push.models import ScimGroupMap, ScimTarget, ScimUserMap

pytestmark = pytest.mark.asyncio

BASE = "https://scim.example.test/scim/v2"
TOKEN = "tok-secret-value-123"


# ── 가짜 SCIM 서버 ─────────────────────────────────────────
class FakeScim:
    def __init__(self):
        self.users: dict[str, dict] = {}
        self.groups: dict[str, dict] = {}
        self.calls: list[tuple[str, str]] = []
        self.seq = 0
        self.put_status: int | None = None       # PUT 에 강제로 돌려줄 상태(405 등)
        self.post_conflict_once = False          # 다음 POST /Users 를 409 로(사용자는 이미 있음)
        self.filter_hides = False                # 필터 조회가 아무것도 못 찾게(409 경로 시험용)
        self.fail_429 = 0                        # 앞의 n 번 요청을 429 로
        self.redirect = False
        self.bodies: list[tuple[str, str, dict | None]] = []

    def _id(self):
        self.seq += 1
        return f"r{self.seq}"

    def handler(self, request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/scim/v2")
        m = request.method
        self.calls.append((m, path))
        body = json.loads(request.content) if request.content else None
        self.bodies.append((m, path, body))
        assert request.headers["authorization"] == f"Bearer {TOKEN}"
        assert request.headers["accept"] == "application/scim+json"
        if body is not None:
            assert request.headers["content-type"] == "application/scim+json"
        # 고정 IP 로 접속하되 Host 는 원래 이름
        assert request.headers["host"] == "scim.example.test"
        if self.redirect:
            return httpx.Response(302, headers={"location": "https://evil.example/"})
        if self.fail_429:
            self.fail_429 -= 1
            return httpx.Response(429, headers={"retry-after": "1"})
        ct = {"content-type": "application/scim+json"}

        if path == "/ServiceProviderConfig":
            return httpx.Response(200, json={"patch": {"supported": True}, "filter": {"supported": True}}, headers=ct)

        for coll, store, attr in (("/Users", self.users, "userName"), ("/Groups", self.groups, "displayName")):
            if path == coll and m == "GET":
                flt = request.url.params.get("filter")
                res = list(store.values())
                if flt:
                    want = json.loads(flt.split(" eq ", 1)[1])
                    res = [] if self.filter_hides else [r for r in res if r[attr] == want]
                return httpx.Response(200, json={"totalResults": len(res), "Resources": res}, headers=ct)
            if path == coll and m == "POST":
                if coll == "/Users" and self.post_conflict_once:
                    self.post_conflict_once = False
                    self.filter_hides = False
                    return httpx.Response(409, json={"detail": "uniqueness", "status": "409"}, headers=ct)
                rid = self._id()
                store[rid] = {**body, "id": rid}
                return httpx.Response(201, json=store[rid], headers=ct)
            if path.startswith(coll + "/"):
                rid = path.split("/")[-1]
                if rid not in store:
                    return httpx.Response(404, json={"detail": "not found"}, headers=ct)
                if m == "PUT":
                    if self.put_status:
                        return httpx.Response(self.put_status, headers=ct)
                    store[rid] = {**body, "id": rid}
                    return httpx.Response(200, json=store[rid], headers=ct)
                if m == "PATCH":
                    for op in body["Operations"]:
                        if op.get("path"):
                            store[rid][op["path"]] = op["value"]
                        else:
                            store[rid].update(op["value"])
                    return httpx.Response(200, json=store[rid], headers=ct)
                if m == "DELETE":
                    del store[rid]
                    return httpx.Response(204)
        return httpx.Response(400, json={"detail": "unexpected"}, headers=ct)


@pytest.fixture()
def fake(monkeypatch):
    f = FakeScim()
    monkeypatch.setattr(scim_client, "_default_transport", lambda: httpx.MockTransport(f.handler))

    async def no_sleep(_s):
        return None
    monkeypatch.setattr(scim_client, "_sleep", no_sleep)
    monkeypatch.setattr(guard, "allow_internal", lambda: False)

    async def lookup(host, port):
        table = {"scim.example.test": ["93.184.216.34"], "private.example.test": ["10.1.2.3"]}
        if host not in table:
            raise OSError("no such host")
        return table[host]
    monkeypatch.setattr(safe_fetch, "_lookup", lookup)
    return f


@pytest.fixture()
async def db():
    eng = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add_all([
            User(id="root", username="root", email="root@x.test", password_hash="x", is_admin=True),
            User(id="u-alice", username="alice", display_name="Alice Kim", email="alice@x.test", password_hash="x"),
            User(id="u-bob", username="bob", email="bob@x.test", password_hash="x"),
            User(id="u-pend", username="pending", email="p@x.test", password_hash="x", is_active=False),
        ])
        await s.commit()
        yield s
    await eng.dispose()


async def _target(db, **kw) -> ScimTarget:
    t = ScimTarget(name="IdP", base_url=BASE, token_enc=encrypt_password(TOKEN), enabled=True, **kw)
    db.add(t)
    await db.commit()
    return t


async def _map(db, t, uid) -> ScimUserMap | None:
    return (await db.execute(select(ScimUserMap).where(ScimUserMap.target_id == t.id, ScimUserMap.user_id == uid))).scalar_one_or_none()


def _req():
    return Request({"type": "http", "method": "POST", "path": "/", "query_string": b"", "headers": [],
                    "client": ("10.0.0.1", 1), "server": ("t", 80), "scheme": "http"})


# ── 동기화 ─────────────────────────────────────────────
async def test_create_users_and_wire_format(db, fake):
    t = await _target(db)
    res = await engine.sync_target(db, t)
    assert res["status"] == "ok", res
    assert res["counts"]["created"] == 3  # root·alice·bob (승인 대기는 제외)
    names = sorted(u["userName"] for u in fake.users.values())
    assert names == ["alice", "bob", "root"]
    alice = next(u for u in fake.users.values() if u["userName"] == "alice")
    assert alice["schemas"] == ["urn:ietf:params:scim:schemas:core:2.0:User"]
    assert alice["externalId"] == "u-alice"
    assert alice["displayName"] == "Alice Kim" and alice["name"] == {"formatted": "Alice Kim"}
    assert alice["emails"] == [{"value": "alice@x.test", "primary": True, "type": "work"}]
    assert alice["active"] is True
    # 만들기 전에 필터로 먼저 찾는다
    assert fake.calls[0] == ("GET", "/Users")
    m = await _map(db, t, "u-alice")
    assert m.remote_id == alice["id"] and m.last_hash and m.remote_active and not m.adopted


async def test_adopt_existing_by_filter(db, fake):
    fake.users["ext1"] = {"id": "ext1", "userName": "alice", "active": True}
    t = await _target(db)
    res = await engine.sync_target(db, t)
    assert res["counts"]["adopted"] == 1 and res["counts"]["created"] == 2
    assert sum(1 for u in fake.users.values() if u["userName"] == "alice") == 1  # 중복 생성 없음
    assert fake.users["ext1"]["externalId"] == "u-alice"  # PUT 으로 내용 맞춤
    m = await _map(db, t, "u-alice")
    assert m.remote_id == "ext1" and m.adopted


async def test_unchanged_skip_then_update(db, fake):
    t = await _target(db)
    await engine.sync_target(db, t)
    fake.calls.clear()
    res = await engine.sync_target(db, t)
    assert res["counts"]["skipped"] == 3 and fake.calls == []  # 원격 요청 없음

    alice = await db.get(User, "u-alice")
    alice.display_name = "Alice Park"
    await db.commit()
    res = await engine.sync_target(db, t)
    assert res["counts"]["updated"] == 1 and res["counts"]["skipped"] == 2
    m = await _map(db, t, "u-alice")
    assert fake.calls == [("PUT", f"/Users/{m.remote_id}")]
    assert fake.users[m.remote_id]["displayName"] == "Alice Park"


async def test_deactivate_on_suspend_and_reactivate(db, fake):
    t = await _target(db)
    await engine.sync_target(db, t)
    bob = await db.get(User, "u-bob")
    bob.is_active = False
    await db.commit()
    fake.calls.clear()
    res = await engine.sync_target(db, t)
    m = await _map(db, t, "u-bob")
    assert res["counts"]["deactivated"] == 1
    assert fake.calls == [("PATCH", f"/Users/{m.remote_id}")]
    assert fake.users[m.remote_id]["active"] is False
    assert m.remote_active is False
    # 다시 돌려도 보내지 않는다
    fake.calls.clear()
    await engine.sync_target(db, t)
    assert fake.calls == []
    # 다시 활성화하면 PUT(active=true)
    bob.is_active = True
    await db.commit()
    await engine.sync_target(db, t)
    assert fake.users[m.remote_id]["active"] is True


async def test_deleted_user_hard_delete_option(db, fake):
    t = await _target(db, deactivate_on_remove=False)
    await engine.sync_target(db, t)
    rid = (await _map(db, t, "u-bob")).remote_id
    await db.delete(await db.get(User, "u-bob"))
    await db.commit()
    res = await engine.sync_target(db, t)
    assert res["counts"]["deleted"] == 1
    assert rid not in fake.users
    assert await _map(db, t, "u-bob") is None


async def test_group_push_with_members(db, fake):
    db.add_all([Group(id="g1", name="eng"), Group(id="g2", name="ops")])
    db.add_all([GroupMember(group_id="g1", user_id="u-alice"), GroupMember(group_id="g1", user_id="u-pend"),
                GroupMember(group_id="g2", user_id="u-bob")])
    await db.commit()
    t = await _target(db, scope="groups", group_ids=json.dumps(["g1"]), push_groups=True)
    res = await engine.sync_target(db, t)
    assert res["status"] == "ok", res
    # 범위 = g1 의 활성 구성원(alice)만
    assert [u["userName"] for u in fake.users.values()] == ["alice"]
    assert len(fake.groups) == 1
    g = next(iter(fake.groups.values()))
    alice_rid = (await _map(db, t, "u-alice")).remote_id
    assert g["displayName"] == "eng" and g["externalId"] == "g1"
    assert g["members"] == [{"value": alice_rid}]

    # 구성원 추가 → PATCH members replace
    db.add(GroupMember(group_id="g1", user_id="u-bob"))
    await db.commit()
    fake.calls.clear()
    await engine.sync_target(db, t)
    bob_rid = (await _map(db, t, "u-bob")).remote_id
    assert ("PATCH", f"/Groups/{g['id']}") in fake.calls
    assert sorted(x["value"] for x in fake.groups[g["id"]]["members"]) == sorted([alice_rid, bob_rid])

    # 그룹 밀기를 끄면 이쪽에서 만든 원격 그룹은 지운다
    t.push_groups = False
    await db.commit()
    res = await engine.sync_target(db, t)
    assert res["counts"]["groups_deleted"] == 1 and fake.groups == {}
    assert (await db.execute(select(ScimGroupMap))).scalars().all() == []


async def test_conflict_409_adopts(db, fake):
    fake.users["ext9"] = {"id": "ext9", "userName": "alice"}
    fake.filter_hides = True       # 첫 필터 조회는 못 찾고
    fake.post_conflict_once = True  # POST 는 409, 이후 필터는 찾는다
    t = await _target(db)
    res = await engine.sync_target(db, t)
    assert res["counts"]["adopted"] == 1 and res["counts"]["created"] == 2, res
    m = await _map(db, t, "u-alice")
    assert m.remote_id == "ext9" and m.adopted and m.last_error is None


async def test_404_on_update_recreates(db, fake):
    t = await _target(db)
    await engine.sync_target(db, t)
    old = (await _map(db, t, "u-alice")).remote_id
    del fake.users[old]  # 원격에서 지워짐
    alice = await db.get(User, "u-alice")
    alice.email = "alice2@x.test"
    await db.commit()
    res = await engine.sync_target(db, t)
    assert res["status"] == "ok", res
    m = await _map(db, t, "u-alice")
    assert m.remote_id != old and m.remote_id in fake.users
    assert fake.users[m.remote_id]["emails"][0]["value"] == "alice2@x.test"


async def test_429_retry_and_put_405_patch_fallback(db, fake):
    t = await _target(db)
    fake.fail_429 = 2
    res = await engine.sync_target(db, t)
    assert res["status"] == "ok" and res["counts"]["created"] == 3
    fake.put_status = 405
    alice = await db.get(User, "u-alice")
    alice.display_name = "A. Kim"
    await db.commit()
    fake.calls.clear()
    await engine.sync_target(db, t)
    rid = (await _map(db, t, "u-alice")).remote_id
    assert fake.calls == [("PUT", f"/Users/{rid}"), ("PATCH", f"/Users/{rid}")]
    assert fake.users[rid]["displayName"] == "A. Kim"


async def test_persistent_5xx_records_error(db, fake):
    t = await _target(db)
    fake.fail_429 = 100
    res = await engine.sync_target(db, t)
    assert res["status"] == "partial" and res["counts"]["failed"] == 3
    assert (await _map(db, t, "u-alice")).last_error
    assert len(json.loads(t.recent_errors)) == 3
    assert TOKEN not in t.recent_errors


async def test_redirect_not_followed(db, fake):
    t = await _target(db)
    fake.redirect = True
    res = await engine.sync_target(db, t)
    assert res["status"] == "partial"
    assert all(c[1] != "/" for c in fake.calls)  # 다른 호스트로 가지 않았다
    assert "리다이렉트" in (t.last_error or "")


async def test_check_connection(db, fake):
    t = await _target(db)
    res = await engine.check_connection(t)
    assert res["ok"] and [s["step"] for s in res["steps"]] == ["service_provider_config", "users"]
    assert fake.calls[0] == ("GET", "/ServiceProviderConfig")


# ── SSRF ─────────────────────────────────────────────
@pytest.mark.parametrize("url", [
    "http://scim.example.test/scim",     # https 아님
    "https://10.0.0.5/scim",             # 사설
    "https://127.0.0.1/scim",            # 루프백
    "https://169.254.169.254/latest",    # 메타데이터
    "https://[::1]/scim",
    "https://backend/scim",              # 점 없는 내부 이름
    "https://idp.internal/scim",
    "https://private.example.test/scim",  # 사설로 풀리는 이름
    "https://user:pw@scim.example.test/scim",
    "http://localhost:8080/scim",        # 내부 허용 꺼짐
    "ftp://scim.example.test/",
])
async def test_ssrf_rejected(fake, url):
    with pytest.raises(guard.TargetUrlError):
        await guard.check_target(url)


async def test_ssrf_allowed_public_and_internal_flag(fake, monkeypatch):
    norm, pin = await guard.check_target(BASE + "/")
    assert norm == BASE and pin == "93.184.216.34"
    monkeypatch.setattr(guard, "allow_internal", lambda: True)
    norm, pin = await guard.check_target("http://localhost:8080/scim/v2")
    assert norm == "http://localhost:8080/scim/v2" and pin is None
    with pytest.raises(guard.TargetUrlError):  # 내부 허용이어도 원격 http 는 안 된다
        await guard.check_target("http://scim.example.test/scim")


async def test_sync_rejects_target_that_now_resolves_private(db, fake):
    t = await _target(db)
    t.base_url = "https://private.example.test/scim/v2"
    await db.commit()
    res = await engine.sync_target(db, t)
    assert res["status"] == "error" and fake.calls == []


# ── 관리 API ─────────────────────────────────────────────
async def test_api_token_encrypted_and_never_returned(db, fake):
    root = await db.get(User, "root")
    out = await scim_router.create_target(
        scim_router.TargetIn(name="IdP", base_url=BASE + "/", token=TOKEN), _req(), admin=root, db=db)
    assert out["has_token"] is True and "token" not in out and "token_enc" not in out
    assert TOKEN not in json.dumps(out)
    assert out["base_url"] == BASE
    t = await db.get(ScimTarget, out["id"])
    assert t.token_enc and TOKEN not in t.token_enc and decrypt_password(t.token_enc) == TOKEN

    lst = await scim_router.list_targets(admin=root, db=db)
    assert TOKEN not in json.dumps(lst) and lst["targets"][0]["has_token"]
    det = await scim_router.get_target(out["id"], admin=root, db=db)
    assert TOKEN not in json.dumps(det)

    # 토큰을 안 보내면 유지, 보내면 교체, clear_token 이면 삭제
    await scim_router.update_target(out["id"], scim_router.TargetPatch(name="IdP2"), _req(), admin=root, db=db)
    assert decrypt_password((await db.get(ScimTarget, out["id"])).token_enc) == TOKEN
    upd = await scim_router.update_target(out["id"], scim_router.TargetPatch(clear_token=True), _req(), admin=root, db=db)
    assert upd["has_token"] is False

    actions = [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]
    assert "scim.target_create" in actions and "scim.target_update" in actions
    assert TOKEN not in json.dumps([a.details for a in (await db.execute(select(AuditLog))).scalars().all()])

    await scim_router.delete_target(out["id"], _req(), admin=root, db=db)
    assert await db.get(ScimTarget, out["id"]) is None
    assert "scim.target_delete" in [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]


async def test_api_rejects_ssrf_and_bad_scope(db, fake):
    root = await db.get(User, "root")
    with pytest.raises(HTTPException) as e:
        await scim_router.create_target(scim_router.TargetIn(name="x", base_url="https://10.0.0.1/scim", token="t"),
                                        _req(), admin=root, db=db)
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        await scim_router.create_target(scim_router.TargetIn(name="x", base_url=BASE, scope="groups", group_ids=[]),
                                        _req(), admin=root, db=db)
    assert e.value.status_code == 400
    with pytest.raises(HTTPException) as e:
        await scim_router.create_target(scim_router.TargetIn(name="x", base_url=BASE, scope="groups", group_ids=["nope"]),
                                        _req(), admin=root, db=db)
    assert e.value.status_code == 400


async def test_api_manual_sync_queues_and_audits(db, fake, monkeypatch):
    queued = []

    async def fake_request(tid=None):
        queued.append(tid)

    async def not_running():
        return False
    monkeypatch.setattr(engine, "request_sync", fake_request)
    monkeypatch.setattr(engine, "is_running", not_running)
    root = await db.get(User, "root")
    t = await _target(db)
    res = await scim_router.sync_target_now(t.id, _req(), admin=root, db=db)
    assert res["queued"] and queued == [t.id]
    assert "scim.sync_manual" in [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]


async def test_admin_only(db):
    alice = await db.get(User, "u-alice")
    with pytest.raises(HTTPException) as e:
        await admin_router.require_admin(user=alice)
    assert e.value.status_code == 403
    # 모든 경로가 require_admin 에 걸려 있다
    for route in scim_router.router.routes:
        deps = [d.call for d in route.dependant.dependencies]
        assert admin_router.require_admin in deps, route.path


async def test_api_admin_only_over_http(fake):
    """실제 앱 경로 — 로그인 없이 부르면 401/403."""
    from app.db.session import engine as app_engine
    from app.main import app
    async with app_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as ac:
        r = await ac.get("/api/admin/scim/targets")
        assert r.status_code in (401, 403)


# ── 변경 훅 ─────────────────────────────────────────────
async def test_hooks_mark_relevant_changes_only(db, monkeypatch):
    from app.scim_push import hooks
    marks = []

    async def fake_request(tid=None):
        marks.append(tid)
    monkeypatch.setattr(engine, "request_sync", fake_request)
    hooks.install()
    try:
        alice = await db.get(User, "u-alice")
        alice.last_login_at = datetime.now(timezone.utc)
        await db.commit()
        await asyncio.sleep(0)
        assert marks == []  # 무관한 열은 표시하지 않는다

        alice.display_name = "Changed"
        await db.commit()
        await asyncio.sleep(0)
        assert marks == [None]

        db.add(Group(id="gh", name="hook"))
        await db.commit()
        db.add(GroupMember(group_id="gh", user_id="u-bob"))
        await db.commit()
        await asyncio.sleep(0)
        assert len(marks) == 3

        await db.execute(update(User).where(User.id == "u-bob").values(is_active=False))
        await db.commit()
        await asyncio.sleep(0)
        assert len(marks) == 4
    finally:
        hooks.uninstall()


# ── 감사 1211 #125·#126: 기본 주소 변경 ─────────────────────
async def test_base_url_change_resets_maps_and_requires_token(db, fake, monkeypatch):
    root = await db.get(User, "root")
    t = await _target(db)
    await engine.sync_target(db, t)
    assert await _map(db, t, "u-alice") is not None

    async def lookup(host, port):
        return {"scim.example.test": ["93.184.216.34"], "new.example.test": ["93.184.216.35"]}[host]
    monkeypatch.setattr(safe_fetch, "_lookup", lookup)

    # 호스트를 변경하면서 토큰을 지정하지 않으면 거부한다 — 저장된 토큰을 새 주소로 전송하지 않는다
    with pytest.raises(HTTPException) as e:
        await scim_router.update_target(t.id, scim_router.TargetPatch(base_url="https://new.example.test/scim/v2"),
                                        _req(), admin=root, db=db)
    assert e.value.status_code == 400
    await db.refresh(t)
    assert t.base_url == BASE and await _map(db, t, "u-alice") is not None

    # 같은 호스트의 경로 변경은 토큰 없이 가능하나 대응표는 비운다(전체 재대조)
    out = await scim_router.update_target(t.id, scim_router.TargetPatch(base_url="https://scim.example.test/tenant2/v2"),
                                          _req(), admin=root, db=db)
    assert out["base_url"].endswith("/tenant2/v2") and out["has_token"] and out["maps_reset"]["users"] >= 1
    assert await _map(db, t, "u-alice") is None
    det = [a.details for a in (await db.execute(select(AuditLog).where(AuditLog.action == "scim.target_update"))).scalars().all()]
    assert any("maps_reset" in (d if isinstance(d, dict) else json.loads(d or "{}")) for d in det)

    # 새 호스트 + 새 토큰은 허용
    out = await scim_router.update_target(
        t.id, scim_router.TargetPatch(base_url="https://new.example.test/scim/v2", token="tok-new"), _req(), admin=root, db=db)
    assert out["base_url"] == "https://new.example.test/scim/v2"
    assert decrypt_password((await db.get(ScimTarget, t.id)).token_enc) == "tok-new"


async def test_base_url_change_waits_for_running_sync(db, fake, monkeypatch):
    """진행 중인 동기화가 이전 서버의 식별자를 다시 기록하지 않도록 완료 후 변경하게 한다."""
    root = await db.get(User, "root")
    t = await _target(db)

    held, released = [True], []

    async def try_acquire(name, ttl):
        assert name == engine.RUN_LOCK
        return not held[0]

    async def release(name):
        released.append(name)

    async def running():
        return held[0]
    monkeypatch.setattr(scim_router, "try_acquire", try_acquire)
    monkeypatch.setattr(scim_router, "release", release)
    monkeypatch.setattr(engine, "is_running", running)
    move = scim_router.TargetPatch(base_url="https://scim.example.test/t2/v2")
    with pytest.raises(HTTPException) as e:
        await scim_router.update_target(t.id, move, _req(), admin=root, db=db)
    assert e.value.status_code == 409 and released == []
    out = await scim_router.update_target(t.id, scim_router.TargetPatch(name="새 이름"), _req(), admin=root, db=db)
    assert out["name"] == "새 이름"
    # 변경하는 동안에는 같은 잠금을 보유하여 새 동기화가 시작되지 않게 하고, 완료하면 해제한다
    held[0] = False
    out = await scim_router.update_target(t.id, move, _req(), admin=root, db=db)
    assert out["base_url"] == "https://scim.example.test/t2/v2" and released == [engine.RUN_LOCK]
