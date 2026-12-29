"""Duo 관리 API 연동 시험 — 등록 상태, 두 종류의 잠금 해제, 계정 정지·삭제의 반영, 인증 로그 수집.

duo_client 는 대역(FakeAdmin)을 사용하고 SDK 호출 형태(get_authentication_log api_version=2 등)를 확인한다.
"""
from __future__ import annotations

import time

import pytest

from tests.duo_fakes import clear_settings, duo_env, enable_duo, make_user, set_settings, web  # noqa: F401

PW = "Correct-Horse-9"


class FakeAdmin:
    users: dict = {}
    calls: list = []
    authlogs: list = []
    fail: Exception | None = None

    def __init__(self, cfg):
        self.cfg = cfg

    def _chk(self):
        if FakeAdmin.fail:
            raise FakeAdmin.fail

    def get_info_summary(self):
        self._chk()
        return {"user_count": len(FakeAdmin.users)}

    def get_users_by_names(self, names):
        self._chk()
        FakeAdmin.calls.append(("get_users_by_names", list(names)))
        return (u for n, u in FakeAdmin.users.items() if n in names)

    def get_users_by_name(self, name):
        self._chk()
        return [FakeAdmin.users[name]] if name in FakeAdmin.users else []

    def update_user(self, user_id, **kw):
        FakeAdmin.calls.append(("update_user", user_id, kw))
        for u in FakeAdmin.users.values():
            if u["user_id"] == user_id and "status" in kw:
                u["status"] = kw["status"]

    def enroll_user(self, username, email, valid_secs=None):
        FakeAdmin.calls.append(("enroll_user", username, email, valid_secs))

    def delete_user(self, user_id):
        FakeAdmin.calls.append(("delete_user", user_id))

    def get_authentication_log(self, api_version=1, **kw):
        self._chk()
        FakeAdmin.calls.append(("get_authentication_log", api_version, kw))
        # 실제 SDK 가 요청 직전에 수행하는 정규화 — 정수 매개변수는 처리하지 못한다. mintime·maxtime 은 SDK 가 변환한다
        from duo_client.client import normalize_params
        normalize_params({k: v for k, v in kw.items() if k not in ("mintime", "maxtime")})
        return {"authlogs": FakeAdmin.authlogs, "metadata": {}}


@pytest.fixture()
async def admin_env(client, duo_env, monkeypatch):
    from app.auth import duo_admin

    FakeAdmin.users, FakeAdmin.calls, FakeAdmin.authlogs = {}, [], []
    FakeAdmin.fail = None
    monkeypatch.setattr(duo_admin, "_admin_factory", lambda cfg: FakeAdmin(cfg))
    await clear_settings(("auth.duo.", "auth.duo_admin.", "auth.stepup."))
    from app.mail.crypto import encrypt_password
    await enable_duo(failmode="open")
    await set_settings({"auth.duo_admin.ikey": "DIADMINXXXXXXXXXXXXX",
                        "auth.duo_admin.skey": encrypt_password("a" * 40)})
    yield duo_env
    await clear_settings(("auth.duo.", "auth.duo_admin.", "auth.stepup."))


async def _admin(client):
    a = await make_user(is_admin=True)
    await client.post("/api/auth/login", json={"username": a.username, "password": PW}, headers=web())
    return a


async def test_config_masks_and_test(client, admin_env):
    await _admin(client)
    r = await client.get("/api/admin/auth/duo-admin")
    assert r.json()["skey"] == "***" and "a" * 40 not in r.text
    assert r.json()["api_host"] == "api-test0000.duosecurity.com"   # Web SDK 의 호스트를 쓴다
    assert (await client.post("/api/admin/auth/duo-admin/test", headers=web())).json()["ok"] is True
    FakeAdmin.fail = RuntimeError("Received 401 Invalid signature")
    r = (await client.post("/api/admin/auth/duo-admin/test", headers=web())).json()
    assert r["ok"] is False and "401" in r["message"]


async def test_users_status_and_two_lock_kinds(client, admin_env):
    from app.auth import security_policy

    await _admin(client)
    u = await make_user()
    FakeAdmin.users[u.username] = {"user_id": "DU1", "username": u.username, "status": "locked out",
                                   "is_enrolled": True, "phones": [{}], "tokens": [], "webauthncredentials": []}
    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        await security_policy.record_2fa_failure(u.id)
    rows = (await client.get("/api/admin/auth/duo-admin/users")).json()["users"]
    row = next(x for x in rows if x["username"] == u.username)
    assert row["status"] == "locked out" and row["is_enrolled"] and row["devices"] == 1
    assert row["workspace_locked_seconds"] > 0 and row["in_scope"] is True
    other = next(x for x in rows if x["username"] != u.username)
    assert other["in_duo"] is False
    r = await client.post(f"/api/admin/auth/duo-admin/users/{u.id}/unlock", json={"kind": "workspace"}, headers=web())
    assert r.status_code == 200 and await security_policy.check_2fa_lock(u.id) == 0
    r = await client.post(f"/api/admin/auth/duo-admin/users/{u.id}/unlock", json={"kind": "duo"}, headers=web())
    assert r.status_code == 200
    assert ("update_user", "DU1", {"status": "active"}) in FakeAdmin.calls
    assert FakeAdmin.users[u.username]["status"] == "active"


async def test_collect_records_denied_and_fraud_once(client, admin_env, monkeypatch):
    from sqlalchemy import select

    from app.auth import duo_admin, mfa
    from app.db.models import AuditLog
    from app.db.session import async_session

    told = []
    monkeypatch.setattr(mfa, "notify_admins", lambda *a, **k: told.append(a[0]))
    now = time.time()
    FakeAdmin.authlogs = [
        {"result": "success", "timestamp": now - 300, "user": {"name": "a"}},
        {"result": "denied", "reason": "user_mistake", "factor": "duo_push", "timestamp": now - 290, "user": {"name": "b"},
         "access_device": {"ip": "203.0.113.5"}, "application": {"name": "Web SDK"}, "txid": "t1"},
        {"result": "fraud", "reason": "user_marked_fraud", "timestamp": now - 280, "user": {"name": "c"},
         "access_device": {"ip": "198.51.100.9"}},
    ]
    async with async_session() as db:
        st = await duo_admin.collect_once(db)
        cur = (await duo_admin.get_config(db))["log_cursor"]
    assert st["ok"] and (st["auth_total"], st["denied"], st["fraud"]) == (3, 1, 1) and cur > 0
    assert await duo_admin.read_status() == st
    call = next(c for c in FakeAdmin.calls if c[0] == "get_authentication_log")
    assert call[1] == 2 and call[2]["maxtime"] <= int(time.time() * 1000) - duo_admin.LOG_DELAY_MS
    # 같은 기록을 다시 받아도 감사 기록과 알림은 한 번만 남긴다
    await set_settings({"auth.duo_admin.log_cursor": "0"})
    async with async_session() as db:
        await duo_admin.collect_once(db)
        acts = (await db.execute(select(AuditLog.action).where(AuditLog.action.like("duo.auth.%")))).scalars().all()
    assert sorted(acts) == ["duo.auth.denied", "duo.auth.fraud"] and len(told) == 1
    assert duo_admin._log_ms({"timestamp": 1767323045, "isotimestamp": "2026-01-02T03:04:05.678901+00:00"}) == 1767323045678
    # 관리 API 장애는 상태에만 기록하고 커서를 이동하지 않는다
    FakeAdmin.fail = RuntimeError("Received 500")
    async with async_session() as db:
        before = (await duo_admin.get_config(db))["log_cursor"]
        st = await duo_admin.collect_once(db)
        assert st["ok"] is False and "500" in st["error"] and (await duo_admin.get_config(db))["log_cursor"] == before


@pytest.fixture()
async def deprov(admin_env):
    """계정 변경 → 대기열 → 처리까지 수행하는 함수."""
    from app.auth import duo_admin
    from app.db.session import async_session

    async def commit(change) -> dict:
        async with async_session() as db:
            await change(db)
            await db.commit()
        for t in list(duo_admin._pending):
            await t
        async with async_session() as db:
            return await duo_admin.process_deprovision(db)

    duo_admin.install()
    try:
        yield commit
    finally:
        duo_admin.uninstall()


def _duo_user(u, uid, status="active"):
    FakeAdmin.users[u.username] = {"user_id": uid, "username": u.username, "status": status}


async def test_suspend_and_reactivate(deprov):
    from app.db.models import User

    await set_settings({"auth.duo_admin.deprovision_action": "disable"})
    u, w = await make_user(), await make_user()
    _duo_user(u, "DU-u")
    _duo_user(w, "DU-w", "disabled")           # Duo 관리자가 직접 비활성화한 사용자

    async def suspend(db):
        for x in (u, w):
            (await db.get(User, x.id)).is_active = False

    async def activate(db):
        for x in (u, w):
            (await db.get(User, x.id)).is_active = True

    assert (await deprov(suspend))["processed"] == 1 and FakeAdmin.users[u.username]["status"] == "disabled"
    assert (await deprov(activate))["processed"] == 1
    assert FakeAdmin.users[u.username]["status"] == "active"
    assert FakeAdmin.users[w.username]["status"] == "disabled"      # 이 서버가 비활성화하지 않았으므로 유지한다
    # 정지한 동안 Duo 가 잠근 사용자는 되돌리지 않는다
    await deprov(suspend)
    FakeAdmin.users[u.username]["status"] = "locked out"
    assert (await deprov(activate))["processed"] == 0


async def test_delete_action(deprov):
    """delete 는 계정 삭제에만 적용한다. 정지는 비활성화하고, 가입 신청의 거절은 Duo 사용자에 영향을 주지 않는다."""
    from app.db.models import User
    from app.db.session import async_session

    await set_settings({"auth.duo_admin.deprovision_action": "delete"})
    gone, paused = await make_user(), await make_user()
    async with async_session() as db:
        applicant = User(username="applicant-" + gone.username, email=None, is_active=False)
        db.add(applicant)
        await db.commit()
    for x, uid in ((gone, "DU-gone"), (paused, "DU-paused"), (applicant, "DU-applicant")):
        _duo_user(x, uid)

    async def change(db):
        await db.delete(await db.get(User, gone.id))
        await db.delete(await db.get(User, applicant.id))
        (await db.get(User, paused.id)).is_active = False

    assert (await deprov(change))["processed"] == 2
    assert [c for c in FakeAdmin.calls if c[0] == "delete_user"] == [("delete_user", "DU-gone")]
    assert FakeAdmin.users[paused.username]["status"] == "disabled"


async def test_deprovision_off_and_retry(client, admin_env):
    from app.auth import duo_admin
    from app.db.session import async_session

    item = {"user_id": "x", "username": "gone", "email": None, "why": "deleted"}
    await duo_admin.enqueue([item])
    assert not admin_env.lists.get(duo_admin.DEPROV_KEY)          # 꺼져 있으면 이름을 저장하지 않는다
    await set_settings({"auth.duo_admin.deprovision_action": "disable"})
    await duo_admin.enqueue([item])
    FakeAdmin.fail = RuntimeError("Received 500")
    async with async_session() as db:
        assert await duo_admin.process_deprovision(db) == {"processed": 0, "failed": 1}
    assert len(admin_env.lists[duo_admin.DEPROV_KEY]) == 1        # 다음 주기에 다시 시도한다


async def test_impact_and_break_glass_endpoints(client, admin_env):
    await _admin(client)
    await make_user()
    r = (await client.get("/api/admin/auth/duo/impact")).json()
    assert r["duo_only_users"] >= 1 and r["forced_totp_setup"] == 0
    assert (await client.get("/api/admin/auth/duo/break-glass")).json() == {"items": []}


async def test_enroll_mail(client, admin_env):
    await _admin(client)
    u = await make_user()
    r = await client.post(f"/api/admin/auth/duo-admin/users/{u.id}/enroll", headers=web())
    assert r.status_code == 200
    assert ("enroll_user", u.username, u.email, 7 * 86400) in FakeAdmin.calls
    r = (await client.post("/api/admin/auth/duo-admin/enroll-unregistered", headers=web())).json()
    assert r["sent"] >= 1
    # 등록 상태를 조회하지 못하면 전원이 미등록으로 보이므로 발송하지 않는다
    FakeAdmin.calls.clear()
    FakeAdmin.fail = RuntimeError("Received 500")
    assert (await client.post("/api/admin/auth/duo-admin/enroll-unregistered", headers=web())).status_code == 502
    assert not [c for c in FakeAdmin.calls if c[0] == "enroll_user"]
