"""Git(Gitea) 연동 — 계정 연결·정지 반영·모듈 권한·웹훅.

- 110: 사용자명이 같다는 이유만으로 Gitea 계정(특히 사이트 관리자)에 연결하지 않는다. 명시 연결·OIDC 자동 가입 계정만.
- 111: 정지·삭제는 연결된 Gitea 계정을 로그인 금지로 바꾸고 SSH 키를 지운다. 재활성화는 푼다. 고아 계정은 대조가 막는다.
- 112: Git 모듈 끄기·그룹 권한이 /api/git 에 적용된다.
- 114: 공개 채널 알림에 비공개 저장소 이벤트를 싣지 않는다.

Gitea HTTP 는 httpx MockTransport 로 모사한다(경로·쿼리·Sudo 헤더·본문을 본다).
"""

import asyncio
import hashlib
import hmac
import json
from types import SimpleNamespace

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.groups.models  # noqa: F401 — 그룹·모듈 권한 테이블을 metadata 에 올린다
from app.db.models import AuditLog, Base, SystemSetting, User
from app.git import account_sync, gitea, identity
from app.git import admin_router as git_admin
from app.git import router as git_router

UID_A = "11111111-1111-4111-8111-111111111111"   # 활성, OIDC 자동 가입 계정 alice-g
UID_B = "22222222-2222-4222-8222-222222222222"   # 활성, 명시 연결 → boss(관리자 계정)
UID_GONE = "33333333-3333-4333-8333-333333333333"  # 워크스페이스에서 지워진 사용자


class FakeGitea:
    def __init__(self):
        self.users = {
            "boss": {"login": "boss", "login_name": "", "source_id": 0, "is_admin": True, "prohibit_login": False},
            "alice-g": {"login": "alice-g", "login_name": UID_A, "source_id": 2, "is_admin": False, "prohibit_login": False},
            "gone1": {"login": "gone1", "login_name": UID_GONE, "source_id": 2, "is_admin": False, "prohibit_login": False},
            "localguy": {"login": "localguy", "login_name": "", "source_id": 0, "is_admin": False, "prohibit_login": False},
            "svc": {"login": "svc", "login_name": "", "source_id": 0, "is_admin": True, "prohibit_login": False},
        }
        self.keys = {"alice-g": [{"id": 5}], "gone1": [{"id": 7}, {"id": 8}]}
        self.calls = []

    def handler(self, req: httpx.Request) -> httpx.Response:
        path = req.url.path.replace("/api/v1", "")
        sudo = req.headers.get("Sudo")
        body = json.loads(req.content) if req.content else None
        self.calls.append((req.method, path, sudo, dict(req.url.params), body))
        if path == "/user" and sudo is None:
            return httpx.Response(200, json={"login": "svc"})  # 관리자 토큰 주인
        if path.startswith("/users/") and path.endswith("/keys") and req.method == "GET":
            login = path.split("/")[2]
            return httpx.Response(200, json=self.keys.get(login, []))
        if path.startswith("/admin/users/") and "/keys/" in path and req.method == "DELETE":
            login, kid = path.split("/")[3], int(path.split("/")[5])
            self.keys[login] = [k for k in self.keys.get(login, []) if k["id"] != kid]
            return httpx.Response(204)
        if path.startswith("/users/") and req.method == "GET":
            login = path.split("/")[2]
            u = self.users.get(login)
            return httpx.Response(200, json=u) if u else httpx.Response(404, json={})
        if path == "/admin/users" and req.method == "GET":
            q = dict(req.url.params)
            rows = list(self.users.values())
            if q.get("login_name"):
                rows = [u for u in rows if u["login_name"] == q["login_name"]]
            page, limit = int(q.get("page", 1)), int(q.get("limit", 50))
            return httpx.Response(200, json=rows[(page - 1) * limit: page * limit])
        if path == "/repos/search":
            return httpx.Response(200, json={"data": []}, headers={"x-total-count": "0"})
        if path.startswith("/admin/users/") and req.method == "PATCH":
            login = path.split("/")[3]
            assert "source_id" in body and "login_name" in body  # 판에 따라 필수 — 현재 값을 그대로 싣는다
            self.users[login]["prohibit_login"] = body["prohibit_login"]
            return httpx.Response(200, json=self.users[login])
        return httpx.Response(404, json={})


@pytest.fixture()
def fake(monkeypatch):
    f = FakeGitea()
    client = httpx.AsyncClient(transport=httpx.MockTransport(f.handler), base_url="http://gitea/api/v1",
                               headers={"Authorization": "token admin"})
    monkeypatch.setattr(gitea, "_get_client", lambda: client)
    monkeypatch.setattr(account_sync, "gitea_configured", lambda: True)
    identity.invalidate()
    gitea.reset_scope_cache()
    return f


@pytest.fixture()
async def db(monkeypatch):
    eng = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    import app.db.session as db_session
    monkeypatch.setattr(db_session, "async_session", maker)
    async with maker() as s:
        s.add_all([
            User(id="root", username="root", email="root@x.test", password_hash="x", is_admin=True),
            User(id=UID_A, username="alice", email="a@x.test", password_hash="x"),
            User(id=UID_B, username="owner18", email="b@x.test", password_hash="x", gitea_login="boss"),
            # 사이트 관리자 Gitea 계정과 이름만 같은 워크스페이스 사용자
            User(id="u-imposter", username="boss", email="n@x.test", password_hash="x"),
        ])
        await s.commit()
        yield s
    await eng.dispose()


# ── 110: 연결 판정 ──

async def test_same_username_is_not_a_link(fake, db):
    imposter = await db.get(User, "u-imposter")
    assert await identity.resolve(imposter) is None
    # 이름으로 Sudo 를 걸어 보지도 않는다
    assert not any(c[2] for c in fake.calls)


async def test_explicit_and_oidc_links(fake, db):
    assert await identity.resolve(await db.get(User, UID_B)) == "boss"
    assert await identity.lookup(await db.get(User, UID_A)) == ("alice-g", "oidc")


async def test_prohibited_or_ambiguous_account_is_not_linked(fake, db):
    fake.users["alice-g"]["prohibit_login"] = True
    assert await identity.lookup(await db.get(User, UID_A)) == (None, None)
    fake.users["alice-g"]["prohibit_login"] = False
    fake.users["alice-2"] = dict(fake.users["alice-g"], login="alice-2")
    assert await identity.lookup(await db.get(User, UID_A)) == (None, None)


async def _git_req(app_user, db, method, url, **kw):
    from app.auth.deps import get_current_user
    from app.db.session import get_db

    app = FastAPI()
    app.include_router(git_router.router)
    app.dependency_overrides[get_current_user] = lambda: app_user

    async def _db():
        yield db
    app.dependency_overrides[get_db] = _db
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        return await c.request(method, url, **kw)


async def test_imposter_requests_never_carry_admin_sudo(fake, db):
    imposter = await db.get(User, "u-imposter")
    r = await _git_req(imposter, db, "POST", "/api/git/repos/boss/site/issues", json={"title": "x"})
    assert r.status_code == 403
    assert not any(c[2] == "boss" for c in fake.calls)


async def test_owner_with_explicit_link_acts_as_linked_account(fake, db):
    owner = await db.get(User, UID_B)
    await _git_req(owner, db, "GET", "/api/git/repos")
    searches = [c for c in fake.calls if c[1] == "/repos/search"]
    assert searches and all(c[2] == "boss" for c in searches)


# ── 112: 모듈 끄기·그룹 권한 ──

async def test_module_disabled_blocks_git_api(fake, db):
    db.add(SystemSetting(key="module.git.enabled", value="false"))
    await db.commit()
    for u in (await db.get(User, UID_A), await db.get(User, "root")):
        r = await _git_req(u, db, "GET", "/api/git/repos")
        assert r.status_code == 403
    assert not any(c[1] == "/repos/search" for c in fake.calls)


async def test_group_grant_limits_non_admin(fake, db):
    from app.groups.models import Group, GroupMember, ModuleGrant

    db.add(Group(id="g-dev", name="dev"))
    await db.commit()
    db.add(ModuleGrant(group_id="g-dev", module_id="git"))
    await db.commit()
    r = await _git_req(await db.get(User, UID_A), db, "GET", "/api/git/repos")
    assert r.status_code == 403
    r = await _git_req(await db.get(User, "root"), db, "GET", "/api/git/repos")
    assert r.status_code == 200
    db.add(GroupMember(group_id="g-dev", user_id=UID_A))
    await db.commit()
    r = await _git_req(await db.get(User, UID_A), db, "GET", "/api/git/repos")
    assert r.status_code == 200


# ── 110: 관리자 명시 연결 ──

def _req():
    return Request({"type": "http", "method": "PUT", "path": "/", "query_string": b"", "headers": [],
                    "client": ("10.0.0.1", 1), "server": ("t", 80), "scheme": "http"})


async def test_admin_link_validation(fake, db, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "gitea_token", "tok")
    root = await db.get(User, "root")
    with pytest.raises(HTTPException) as e:
        await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login="nobody"), _req(), admin=root, db=db)
    assert e.value.status_code == 400
    # 이미 다른 사용자에 연결된 계정
    with pytest.raises(HTTPException) as e:
        await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login="boss"), _req(), admin=root, db=db)
    assert e.value.status_code == 409
    # 다른 사용자의 SSO 계정
    with pytest.raises(HTTPException) as e:
        await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login="alice-g"), _req(), admin=root, db=db)
    assert e.value.status_code == 409
    res = await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login="localguy"), _req(), admin=root, db=db)
    assert res["gitea_login"] == "localguy" and res["resolved"] == "localguy" and res["via"] == "explicit"
    assert "user.gitea_link" in [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]
    res = await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login=None), _req(), admin=root, db=db)
    assert res["gitea_login"] is None and res["resolved"] is None


def test_admin_link_routes_require_admin():
    from app.admin.router import require_admin
    for r in git_admin.router.routes:
        if r.path.startswith("/api/admin/"):
            assert require_admin in [d.call for d in r.dependant.dependencies], r.path


# ── 111: 정지·삭제·재활성화 반영 ──

async def test_suspend_blocks_linked_accounts_and_restore(fake, db):
    alice = await db.get(User, UID_A)
    alice.is_active = False
    await db.commit()
    res = await account_sync.apply_user(UID_A)
    assert res and res[0]["prohibited"] is True and res[0]["ssh_keys_deleted"] == 1
    assert fake.users["alice-g"]["prohibit_login"] is True and fake.keys["alice-g"] == []
    alice.is_active = True
    await db.commit()
    # 주기 대조처럼 restore 없이 부르면 풀지 않는다
    assert await account_sync.apply_user(UID_A) == []
    assert fake.users["alice-g"]["prohibit_login"] is True
    res = await account_sync.apply_user(UID_A, restore=True)
    assert res[0]["restored"] is True and fake.users["alice-g"]["prohibit_login"] is False
    acts = [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]
    assert "git.account_block" in acts and "git.account_restore" in acts


async def test_deleted_user_uses_captured_explicit_link(fake, db):
    res = await account_sync.apply_user("u-deleted", explicit_login="localguy")
    assert res[0]["prohibited"] is True and fake.users["localguy"]["prohibit_login"] is True


async def test_token_owner_is_never_prohibited(fake, db):
    res = await account_sync.apply_user("u-deleted", explicit_login="svc")
    assert res == [{"login": "svc", "skipped": "token_owner"}]
    assert fake.users["svc"]["prohibit_login"] is False


async def test_sync_can_be_turned_off(fake, db):
    db.add(SystemSetting(key="git.account_sync", value="off"))
    await db.commit()
    assert await account_sync.apply_user("u-deleted", explicit_login="localguy") == []
    assert (await account_sync.sweep_once())["checked"] == 0
    assert fake.users["localguy"]["prohibit_login"] is False


async def test_sweep_blocks_orphans_and_inactive_only(fake, db):
    st = await account_sync.sweep_once()
    # 삭제된 사용자의 OIDC 계정(gone1)만 막힌다 — 활성 사용자·연결 없는 로컬 계정·토큰 주인은 그대로
    assert st["blocked"] == 1
    assert fake.users["gone1"]["prohibit_login"] is True and fake.keys["gone1"] == []
    for login in ("boss", "alice-g", "localguy", "svc"):
        assert fake.users[login]["prohibit_login"] is False, login
    owner = await db.get(User, UID_B)
    owner.is_active = False
    await db.commit()
    st = await account_sync.sweep_once()
    assert st["blocked"] == 1 and fake.users["boss"]["prohibit_login"] is True


async def test_failure_is_queued_and_audited(fake, db, monkeypatch):
    store: dict = {}

    class R:
        async def hget(self, k, f):
            return store.get(f)

        async def hset(self, k, f, v):
            store[f] = v

        async def hdel(self, k, f):
            store.pop(f, None)

        async def hgetall(self, k):
            return dict(store)

    async def _redis():
        return R()
    monkeypatch.setattr(account_sync, "_redis", _redis)

    async def boom(*a, **kw):
        raise httpx.ConnectError("down")
    real = gitea.admin_find_by_login_name
    monkeypatch.setattr(gitea, "admin_find_by_login_name", boom)
    alice = await db.get(User, UID_A)
    alice.is_active = False
    await db.commit()
    await account_sync._handle_change(UID_A, None, False)
    assert UID_A in store and json.loads(store[UID_A])["attempts"] == 1
    assert "git.account_sync_failed" in [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]
    monkeypatch.setattr(gitea, "admin_find_by_login_name", real)
    # 지수 간격 대기 중이면 건너뛴다 — 간격이 지난 것으로 맞춘다
    item = json.loads(store[UID_A])
    item["next_at"] = 0
    store[UID_A] = json.dumps(item)
    assert await account_sync.process_pending() == 1
    assert store == {} and fake.users["alice-g"]["prohibit_login"] is True


async def test_hooks_capture_deactivation_and_delete(db, monkeypatch):
    seen = []

    async def fake_handle(uid, explicit, restore):
        seen.append((uid, explicit, restore))
    monkeypatch.setattr(account_sync, "_handle_change", fake_handle)
    account_sync.install()
    try:
        u = await db.get(User, UID_B)
        u.display_name = "무관한 변경"
        await db.commit()
        await asyncio.sleep(0)
        assert seen == []
        u.is_active = False
        await db.commit()
        await asyncio.sleep(0)
        assert seen == [(UID_B, "boss", False)]
        u.is_active = True
        await db.commit()
        await asyncio.sleep(0)
        assert seen[-1] == (UID_B, "boss", True)
        await db.delete(u)
        await db.commit()
        await asyncio.sleep(0)
        assert seen[-1] == (UID_B, "boss", False)
    finally:
        account_sync.uninstall()


# ── 114: 웹훅 비공개 저장소 ──

async def test_webhook_skips_non_public_repositories(monkeypatch):
    from app.chat import webhook

    monkeypatch.setattr(webhook.settings, "gitea_webhook_secret", "s3cret")
    wrote = []

    class NoDb:
        async def __aenter__(self):
            wrote.append(True)
            raise AssertionError("비공개 저장소 이벤트는 DB 에 쓰지 않는다")

        async def __aexit__(self, *a):
            return False
    monkeypatch.setattr(webhook, "async_session", lambda: NoDb())
    app = FastAPI()
    app.include_router(webhook.router)
    for repo in (
        {"full_name": "corp/secret", "private": True, "owner": {"visibility": "public"}},
        {"full_name": "corp/int", "private": False, "internal": True, "owner": {"visibility": "public"}},
        {"full_name": "hidden/x", "private": False, "owner": {"visibility": "private"}},
        None,
    ):
        payload = {"ref": "refs/heads/main", "commits": [{"id": "abc", "message": "비밀 커밋"}], "pusher": {"login": "a"}}
        if repo is not None:
            payload["repository"] = repo
        body = json.dumps(payload).encode()
        sig = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
            r = await c.post("/api/webhooks/gitea", content=body,
                             headers={"X-Gitea-Signature": sig, "X-Gitea-Event": "push", "Content-Type": "application/json"})
        assert r.status_code == 200 and r.json().get("skipped") == "non-public repository"
    assert wrote == []
    assert webhook._is_public_event({"repository": {"full_name": "o/pub", "private": False, "owner": {"visibility": "public"}}})


# ── 재검토: 관리 토큰 범위 부족 ──

SCOPE_MSG = "token does not have at least one of required scope(s), required=[read:user]"


def _scope_limited(fake):
    """저장소용으로 발급한 토큰처럼 write:repository·write:issue 만 있는 토큰 — 사용자·관리 API 는 403."""
    inner = fake.handler

    def handler(req):
        path = req.url.path.replace("/api/v1", "")
        if path == "/user" or path.startswith("/users/") or path.startswith("/admin/"):
            fake.calls.append((req.method, path, req.headers.get("Sudo"), dict(req.url.params), None))
            return httpx.Response(403, json={"message": SCOPE_MSG})
        return inner(req)
    return handler


@pytest.fixture()
def limited(fake, monkeypatch):
    client = httpx.AsyncClient(transport=httpx.MockTransport(_scope_limited(fake)), base_url="http://gitea/api/v1",
                               headers={"Authorization": "token admin"})
    monkeypatch.setattr(gitea, "_get_client", lambda: client)
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "gitea_token", "tok")
    gitea.reset_scope_cache()
    return fake


async def test_scope_missing_falls_back_to_anonymous_not_502(limited, db):
    owner = await db.get(User, UID_B)
    assert await identity.lookup(owner) == (None, None)
    identity.invalidate()
    r = await _git_req(owner, db, "GET", "/api/git/repos")
    assert r.status_code == 200
    # 공개 읽기 전용으로 동작 — Sudo 없이 공개 저장소만
    searches = [c for c in limited.calls if c[1] == "/repos/search"]
    assert searches and all(c[2] is None for c in searches)


async def test_scope_probe_and_admin_warning(limited, db, monkeypatch):
    assert await gitea.missing_admin_scopes(force=True) == ["read:user", "read:admin", "write:admin"]
    root = await db.get(User, "root")
    st = await git_admin.get_gitea_link(UID_B, admin=root, db=db)
    assert st["token_scopes_missing"] and "read:admin" in st["scope_warning"]
    assert st["error"] is None and st["resolved"] is None
    with pytest.raises(HTTPException) as e:
        await git_admin.set_gitea_link("u-imposter", git_admin.GiteaLinkBody(login="localguy"), _req(), admin=root, db=db)
    assert e.value.status_code == 503 and "GITEA_TOKEN" in e.value.detail
    res = await git_admin.get_token_scopes(force=True, admin=root)
    assert res["missing"] == ["read:user", "read:admin", "write:admin"] and res["warning"]


async def test_scope_probe_full_token(fake, db, monkeypatch):
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "gitea_token", "tok")
    assert await gitea.missing_admin_scopes(force=True) == []
    # write:admin 점검은 존재하지 않는 계정의 키 0 삭제 — 실제 계정에 닿지 않는다
    probes = [c for c in fake.calls if c[0] == "DELETE"]
    assert probes and all(gitea._SCOPE_PROBE_LOGIN in c[1] for c in probes)
    for login in ("alice-g", "gone1"):
        assert fake.keys[login], login


# ── 재검토: 대기열 지수 간격·포기, 지워진 명시 연결, 표식 있는 계정만 풀기 ──

def _fake_redis(store: dict, failed: dict):
    class R:
        async def hget(self, k, f):
            return (failed if k == account_sync.FAILED_KEY else store).get(f)

        async def hset(self, k, f, v):
            (failed if k == account_sync.FAILED_KEY else store)[f] = v

        async def hdel(self, k, f):
            (failed if k == account_sync.FAILED_KEY else store).pop(f, None)

        async def hgetall(self, k):
            return dict(failed if k == account_sync.FAILED_KEY else store)

    async def _redis():
        return R()
    return _redis


async def test_pending_backoff_and_give_up(fake, db, monkeypatch):
    store: dict = {}
    failed: dict = {}
    monkeypatch.setattr(account_sync, "_redis", _fake_redis(store, failed))
    calls = []

    async def boom(*a, **kw):
        calls.append(1)
        raise httpx.ConnectError("down")
    monkeypatch.setattr(gitea, "admin_find_by_login_name", boom)
    alice = await db.get(User, UID_A)
    alice.is_active = False
    await db.commit()
    await account_sync._handle_change(UID_A, None, False)
    item = json.loads(store[UID_A])
    assert item["attempts"] == 1 and item["next_at"] > 0
    # 간격 전에는 다시 시도하지 않는다
    n = len(calls)
    assert await account_sync.process_pending() == 0 and len(calls) == n
    assert account_sync.backoff_seconds(1) == 60 and account_sync.backoff_seconds(30) == account_sync.BACKOFF_MAX
    # 상한에 닿으면 포기 목록으로 옮기고 감사 기록
    item["attempts"] = account_sync.MAX_ATTEMPTS - 1
    item["next_at"] = 0
    store[UID_A] = json.dumps(item)
    await account_sync.process_pending()
    assert UID_A not in store and UID_A in failed
    acts = [a.action for a in (await db.execute(select(AuditLog))).scalars().all()]
    assert "git.account_sync_gave_up" in acts


async def test_deleted_explicit_link_is_caught_by_sweep(fake, db, monkeypatch):
    """명시 연결(OIDC 아님) 사용자를 지울 때 훅·대기열이 모두 실패해도 주기 대조가 막는다."""
    async def lost(uid, explicit, restore):
        return None  # 훅 반영이 사라진 상황
    monkeypatch.setattr(account_sync, "_handle_change", lost)
    db.add(User(id="u-local", username="local", email="l@x.test", password_hash="x", gitea_login="localguy"))
    await db.commit()
    account_sync.install()
    try:
        await db.delete(await db.get(User, "u-local"))
        await db.commit()
        await asyncio.sleep(0)
    finally:
        account_sync.uninstall()
    tombs = (await db.execute(select(AuditLog).where(AuditLog.action == account_sync.TOMBSTONE_ACTION))).scalars().all()
    assert len(tombs) == 1 and json.loads(tombs[0].details)["gitea_login"] == "localguy"
    st = await account_sync.sweep_once()
    assert fake.users["localguy"]["prohibit_login"] is True and st["blocked"] >= 1


async def test_restore_only_unblocks_accounts_blocked_by_sync(fake, db):
    # Gitea 관리자가 직접 막은 계정 — 사용자 승인(비활성→활성)으로 풀리지 않는다
    db.add(User(id="u-local", username="local", email="l@x.test", password_hash="x", gitea_login="localguy"))
    await db.commit()
    fake.users["localguy"]["prohibit_login"] = True
    res = await account_sync.apply_user("u-local", restore=True)
    assert res[0]["restored"] is False and fake.users["localguy"]["prohibit_login"] is True
    # 이 모듈이 막은 계정은 표식이 남고, 재활성화 때 풀린다
    alice = await db.get(User, UID_A)
    alice.is_active = False
    await db.commit()
    await account_sync.apply_user(UID_A)
    assert await db.get(SystemSetting, account_sync.MARK_PREFIX + "alice-g") is not None
    alice.is_active = True
    await db.commit()
    res = await account_sync.apply_user(UID_A, restore=True)
    assert res[0]["restored"] is True and fake.users["alice-g"]["prohibit_login"] is False
    db.expire_all()
    assert await db.get(SystemSetting, account_sync.MARK_PREFIX + "alice-g") is None


async def test_hook_restore_when_old_value_unknown(db, monkeypatch):
    """is_active 이전 값이 만료돼 이력이 비어도 활성화는 복구 시도로 넘긴다(실제 해제는 표식 있는 계정만)."""
    seen = []

    async def fake_handle(uid, explicit, restore):
        seen.append((uid, explicit, restore))
    monkeypatch.setattr(account_sync, "_handle_change", fake_handle)
    account_sync.install()
    try:
        u = await db.get(User, UID_B)
        u.is_active = False
        await db.commit()
        await asyncio.sleep(0)
        db.expire(u, ["is_active"])
        u.is_active = True
        await db.commit()
        await asyncio.sleep(0)
        assert seen[-1] == (UID_B, "boss", True)
    finally:
        account_sync.uninstall()


# ── 배포판: 다른 OIDC 제공자의 계정·서버 명령 ──

async def test_sweep_ignores_accounts_of_other_identity_providers(fake, db):
    """sub 가 UUID 인 다른 OIDC 제공자(원본 3)의 계정을 삭제된 워크스페이스 사용자로 오인하지 않는다."""
    fake.users["partner"] = {"login": "partner", "login_name": "44444444-4444-4444-8444-444444444444",
                             "source_id": 3, "is_admin": False, "prohibit_login": False}
    st = await account_sync.sweep_once()
    assert st["blocked"] == 1 and fake.users["gone1"]["prohibit_login"] is True
    assert fake.users["partner"]["prohibit_login"] is False


async def test_sweep_does_nothing_when_no_source_matches_the_workspace(fake, db):
    """워크스페이스 사용자와 일치하는 계정이 하나도 없으면(다른 DB 를 가리키는 경우 등) 원본을 판정하지 않는다."""
    del fake.users["alice-g"]
    assert (await account_sync.sweep_once())["blocked"] == 0
    assert fake.users["gone1"]["prohibit_login"] is False


async def test_cli_lists_and_links_accounts(fake, db, monkeypatch):
    from app import cli
    from app.config import get_settings

    monkeypatch.setattr(get_settings(), "gitea_token", "tok")
    rows = {r["username"]: r for r in await cli.gitea_links()}
    assert (rows["alice"]["login"], rows["alice"]["via"]) == ("alice-g", "oidc")
    assert (rows["owner18"]["login"], rows["owner18"]["via"]) == ("boss", "explicit")
    # 사이트 관리자와 이름만 같은 사용자 — 연결되지 않고, 확인 대상으로 표시된다
    assert rows["boss"]["login"] is None and rows["boss"]["same_name"] == "boss" and rows["boss"]["same_name_admin"]
    with pytest.raises(cli.LinkRefused):
        await cli.link_gitea("boss", "boss")             # 이미 다른 사용자에 연결된 계정
    with pytest.raises(cli.LinkRefused):
        await cli.link_gitea("nobody", "localguy")
    assert await cli.link_gitea("boss", "LocalGuy".lower()) == (None, "localguy")
    db.expire_all()
    assert (await db.get(User, "u-imposter")).gitea_login == "localguy"
    acts = [json.loads(a.details) for a in (await db.execute(
        select(AuditLog).where(AuditLog.action == "user.gitea_link"))).scalars().all()]
    assert acts == [{"username": "boss", "from": None, "to": "localguy", "source": "cli"}]
    assert await cli.link_gitea("boss", None) == ("localguy", None)
