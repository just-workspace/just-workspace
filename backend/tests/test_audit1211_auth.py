"""감사 1211 — 로그인·계정 결함 수정의 재발 방지 테스트.

- 비밀번호 재설정·변경·관리자 강제 로그아웃 시 앱 비밀번호·MCP 개인 토큰 폐기
- 감사 기록: 로그인 실패·성공, 계정 생성 경로, 본인 보안 설정 변경
- LDAP 디프로비저닝 대조
"""

import json

import pyotp
import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.admin import router as ar
from app.auth import ldap_client
from app.auth import router as auth_router
from app.auth import sessions as sess_mod
from app.auth.deps import sign_value
from app.db.models import SystemSetting, User
from tests.test_audit1211_ldap import (  # noqa: F401 (픽스처 재사용)
    NEW_PW, PW, _actions, _details, _give_creds, _live_creds, _mock_conn, _Req, db, factory, redis,
)


# ── 앱 비밀번호·MCP 개인 토큰 폐기 ──────────────────────────


@pytest.mark.asyncio
async def test_reset_password_revokes_app_credentials(db, redis):
    from app.auth.schemas import ResetPasswordRequest

    await _give_creds(db, "kim")
    kim = await db.get(User, "kim")
    kim.password_reset_token = auth_router._token_digest("reset-tok")
    kim.password_reset_sent_at = None
    await db.commit()
    await auth_router.reset_password.__wrapped__(
        _Req(), ResetPasswordRequest(token="reset-tok", new_password=NEW_PW), db)
    assert await _live_creds(db, "kim") == (0, 0)
    row = (await _actions(db, "auth.password.reset"))[0]
    assert row.actor_id == "kim" and _details(row)["app_passwords"] == 1 and _details(row)["mcp_tokens"] == 1


@pytest.mark.asyncio
async def test_change_password_revokes_by_default_with_opt_out(db, redis):
    from app.auth.schemas import ChangePasswordRequest

    await _give_creds(db, "kim")
    kim = await db.get(User, "kim")
    # 해제하면 남는다(정기 변경)
    resp = await auth_router.change_password.__wrapped__(
        _Req(), ChangePasswordRequest(current_password=PW, new_password=NEW_PW, revoke_app_passwords=False),
        user=kim, db=db)
    assert json.loads(resp.body)["app_passwords_revoked"] == 0
    assert await _live_creds(db, "kim") == (1, 1)
    # 기본은 폐기
    resp = await auth_router.change_password.__wrapped__(
        _Req(), ChangePasswordRequest(current_password=NEW_PW, new_password=PW + "-x"), user=kim, db=db)
    assert json.loads(resp.body)["app_passwords_revoked"] == 1
    assert await _live_creds(db, "kim") == (0, 0)
    assert len(await _actions(db, "auth.password.change")) == 2


@pytest.mark.asyncio
async def test_admin_force_logout_revokes_app_credentials(db, redis):
    await _give_creds(db, "kim")
    admin = await db.get(User, "admin")
    await ar.logout_user_sessions("kim", _Req(), admin=admin, db=db)
    assert await _live_creds(db, "kim") == (0, 0)
    row = (await _actions(db, "session.logout_user"))[0]
    assert _details(row)["app_passwords_revoked"] == 1


# ── 감사 기록 ───────────────────────────────────────────────


@pytest.mark.asyncio
async def test_login_failures_and_success_are_audited(db, redis):
    from app.auth.schemas import LoginRequest

    with pytest.raises(HTTPException) as e:
        await auth_router.login_post.__wrapped__(_Req(), LoginRequest(username="kim", password="wrong"), db)
    assert e.value.status_code == 401
    with pytest.raises(HTTPException) as e:
        await auth_router.login_post.__wrapped__(_Req(), LoginRequest(username="newbie", password=PW), db)
    assert e.value.status_code == 403
    fails = await _actions(db, "auth.login.fail")
    got = sorted((_details(r)["username"], _details(r)["reason"]) for r in fails)
    assert got == [("kim", "bad_credentials"), ("newbie", "inactive")]
    assert all("wrong" not in (r.details or "") for r in fails)    # 비밀번호는 남기지 않는다

    resp = await auth_router.login_post.__wrapped__(_Req(), LoginRequest(username="kim", password=PW), db)
    assert resp.status_code == 200
    ok = (await _actions(db, "auth.login"))[0]
    assert ok.actor_id == "kim" and _details(ok)["amr"] == ["pwd"]


@pytest.mark.asyncio
async def test_open_registration_audited(db, monkeypatch):
    from app.auth.schemas import RegisterRequest

    async def _activate(db_, user, send_welcome=True):
        return True

    monkeypatch.setattr(ar, "activate_user", _activate)
    db.add(SystemSetting(key="auth.registration_mode", value="open"))
    await db.commit()
    await auth_router.register.__wrapped__(
        _Req(), RegisterRequest(username="minji", password=NEW_PW, display_name="민지", recovery_email="m@ex.com"), db)
    row = (await _actions(db, "user.create"))[0]
    assert _details(row)["source"] == "register_open" and _details(row)["username"] == "minji"


@pytest.mark.asyncio
async def test_two_factor_enable_disable_audited(db):
    from app.auth.schemas import TwoFactorDisableRequest, TwoFactorEnableRequest

    kim = await db.get(User, "kim")
    secret = pyotp.random_base32()
    await auth_router.enable_2fa(TwoFactorEnableRequest(secret=secret, code=pyotp.TOTP(secret).now()),
                                 request=_Req(), user=kim, db=db)
    await auth_router.disable_2fa.__wrapped__(
        _Req(), TwoFactorDisableRequest(code=pyotp.TOTP(secret).now()), user=kim, db=db)
    assert len(await _actions(db, "auth.2fa.enable")) == 1
    row = (await _actions(db, "auth.2fa.disable"))[0]
    assert row.actor_id == "kim" and _details(row)["verified_with"] == "totp"


@pytest.mark.asyncio
async def test_self_session_revoke_audited(db, redis):
    from app.auth import me_sessions as ms

    kim = await db.get(User, "kim")
    s1 = await sess_mod.create_session("kim", "", "", "pytest", 3600)
    s2 = await sess_mod.create_session("kim", "", "", "pytest", 3600)
    s3 = await sess_mod.create_session("kim", "", "", "pytest", 3600)
    cookie = sign_value({"user_id": "kim", "tv": 0, "sid": s1})
    await ms.revoke_my_session(ms.public_id(s2), _Req(), ws_session=cookie, user=kim, db=db)
    await ms.revoke_other_sessions(_Req(), ws_session=cookie, user=kim, db=db)
    assert len(await _actions(db, "session.revoke_self")) == 1
    assert _details((await _actions(db, "session.revoke_others_self"))[0])["revoked"] == 1
    assert sess_mod._SESS + s3 not in redis.kv


# ── LDAP 디프로비저닝 대조 ──────────────────────────────────


@pytest.fixture()
def ldap_dir(monkeypatch):
    from app.auth import ldap_sync

    state = {"states": {}, "error": False}

    async def _cfg(db_, *, reveal=False):
        return {"enabled": True, "host": "ldap.test", "base_dn": "DC=corp", "deprovision": True}

    async def _lookup(cfg, names):
        if state["error"]:
            raise ldap_client.LdapUnavailable("down")
        return {n: state["states"].get(n, "active") for n in names}

    monkeypatch.setattr(ldap_client, "get_config", _cfg)
    monkeypatch.setattr(ldap_sync, "lookup_states", _lookup)
    # 정지된 계정의 격리 브라우저 세션 회수(수동 비활성화와 같은 규칙) — 호출만 기록한다
    import app.rbi.service as rbi_service

    state["rbi"] = []

    async def _rbi(_db, **kw):
        state["rbi"].append(kw.get("user_id"))

    monkeypatch.setattr(rbi_service, "enforce_access_quietly", _rbi)
    return state


async def _ldap_users(db, n):
    for i in range(n):
        db.add(User(id=f"lu{i}", username=f"lu{i}", email=f"lu{i}@x", auth_source="ldap", is_active=True,
                    email_verified=True))
    db.add(User(id="ladm", username="ladm", email="ladm@x", auth_source="ldap", is_active=True, is_admin=True,
                email_verified=True))
    await db.commit()


@pytest.mark.asyncio
async def test_ldap_sync_suspends_missing_and_disabled(db, redis, ldap_dir):
    from app.auth import ldap_sync

    await _ldap_users(db, 10)
    await _give_creds(db, "lu0")
    ldap_dir["states"] = {"lu0": "missing", "lu1": "disabled", "ladm": "missing"}

    preview = await ldap_sync.reconcile(db, dry_run=True)
    assert preview["status"] == "ok" and len(preview["suspended"]) == 2
    assert (await db.get(User, "lu0")).is_active is True               # 미리보기는 바꾸지 않는다

    res = await ldap_sync.reconcile(db)
    assert sorted(x["username"] for x in res["suspended"]) == ["lu0", "lu1"]
    assert res["admin_skipped"] == ["ladm"]
    for uid in ("lu0", "lu1"):
        u = await db.get(User, uid)
        assert u.is_active is False and u.token_version == 1
    assert (await db.get(User, "ladm")).is_active is True
    assert await _live_creds(db, "lu0") == (0, 0)
    rows = await _actions(db, "user.deactivate")
    assert {_details(r)["source"] for r in rows} == {"ldap_sync"} and len(rows) == 2
    assert sorted(ldap_dir["rbi"]) == ["lu0", "lu1"]


@pytest.mark.asyncio
async def test_ldap_sync_safety_guards(db, redis, ldap_dir):
    from app.auth import ldap_sync

    await _ldap_users(db, 10)
    # 디렉터리 장애 — 아무도 정지하지 않는다
    ldap_dir["error"] = True
    res = await ldap_sync.reconcile(db)
    assert res["status"] == "error"
    ldap_dir["error"] = False
    # 상한 초과(필터를 잘못 바꾼 경우) — 중단하고 기록만
    ldap_dir["states"] = {f"lu{i}": "missing" for i in range(10)}
    res = await ldap_sync.reconcile(db)
    assert res["status"] == "aborted"
    for i in range(10):
        assert (await db.get(User, f"lu{i}")).is_active
    assert len(await _actions(db, "auth.ldap.sync_aborted")) == 1
    # 관리자가 확인 후 강제 실행
    res = await ldap_sync.reconcile(db, force=True)
    assert len(res["suspended"]) == 10


def test_ldap_entry_state():
    from app.auth.ldap_sync import _entry_state

    assert _entry_state({"useraccountcontrol": 512}) == "active"
    assert _entry_state({"useraccountcontrol": [514]}) == "disabled"
    assert _entry_state({"nsaccountlock": ["TRUE"]}) == "disabled"
    assert _entry_state({}) == "active"


# ── 감사 1211 검토 지적 보완 ────────────────────────────────


def test_ldap_entry_state_ppolicy_permanent_lock_only():
    from app.auth.ldap_sync import _entry_state

    assert _entry_state({"pwdaccountlockedtime": ["000001010000Z"]}) == "disabled"
    assert _entry_state({"pwdaccountlockedtime": [b"000001010000Z"]}) == "disabled"
    # 연속 실패에 의한 일시 잠금은 정지 사유가 아니다(남이 일부러 틀려 정지시키는 경로 차단)
    assert _entry_state({"pwdaccountlockedtime": ["20261211010203Z"]}) == "active"




def test_ldap_lookup_requests_lock_operational_attrs_by_schema(monkeypatch):
    """nsAccountLock·pwdAccountLockedTime 은 운영 속성이라 "*" 로 돌아오지 않는다 — 스키마에 있으면 이름으로 요청한다.
    스키마에 없는 이름(AD)을 요청하면 ldap3 가 검색 전에 오류를 내므로 넣지 않는다."""
    from ldap3 import OFFLINE_AD_2012_R2, OFFLINE_DS389_1_3_3, OFFLINE_SLAPD_2_4

    from app.auth import ldap_sync

    cfg = {"base_dn": "dc=corp", "user_filter": "(uid={username})"}

    # 389DS
    conn, req = _mock_conn(OFFLINE_DS389_1_3_3, {
        "uid=bob,ou=p,dc=corp": {"uid": "bob", "objectClass": ["person", "inetOrgPerson"], "sn": "b",
                                 "nsAccountLock": "TRUE"},
        "uid=carol,ou=p,dc=corp": {"uid": "carol", "objectClass": ["person", "inetOrgPerson"], "sn": "c"},
    })
    monkeypatch.setattr(ldap_sync, "_connect", lambda _cfg: conn)
    assert ldap_sync._lookup_sync(cfg, ["bob", "carol", "dave"]) == {
        "bob": "disabled", "carol": "active", "dave": "missing"}
    assert all("nsAccountLock" in r and "*" in r for r in req)

    # Active Directory — 잠금 운영 속성을 요청하지 않아도 userAccountControl 로 판정
    conn, req = _mock_conn(OFFLINE_AD_2012_R2, {
        "cn=eve,dc=corp": {"sAMAccountName": "eve", "objectClass": ["top", "person", "user"], "sn": "e",
                           "userAccountControl": 514},
    })
    monkeypatch.setattr(ldap_sync, "_connect", lambda _cfg: conn)
    ad_cfg = {"base_dn": "dc=corp", "user_filter": "(sAMAccountName={username})"}
    assert ldap_sync._lookup_sync(ad_cfg, ["eve"]) == {"eve": "disabled"}
    assert req and all(r == ["*"] for r in req)

    # OpenLDAP(ppolicy 스키마)
    conn, req = _mock_conn(OFFLINE_SLAPD_2_4, {
        "uid=fay,ou=p,dc=corp": {"uid": "fay", "objectClass": ["person", "inetOrgPerson"], "sn": "f"},
    })
    monkeypatch.setattr(ldap_sync, "_connect", lambda _cfg: conn)
    assert ldap_sync._lookup_sync(cfg, ["fay"]) == {"fay": "active"}
    assert all("pwdAccountLockedTime" in r for r in req)


@pytest.mark.asyncio
async def test_ldap_sync_small_install_all_missing_aborts(db, redis, ldap_dir):
    """상한의 최소값(5명) 이하 소규모 설치에서 필터·기준 DN 오류로 전원이 "없음"이면 중단한다."""
    from app.auth import ldap_sync

    await _ldap_users(db, 3)
    ldap_dir["states"] = {"lu0": "missing", "lu1": "missing", "lu2": "missing", "ladm": "missing"}
    preview = await ldap_sync.reconcile(db, dry_run=True)
    assert preview["status"] == "aborted" and preview["reason"] == "all_missing"
    assert await _actions(db, "auth.ldap.sync_aborted") == []        # 미리보기는 감사 기록을 남기지 않는다
    res = await ldap_sync.reconcile(db)
    assert res["status"] == "aborted" and res["reason"] == "all_missing"
    for i in range(3):
        assert (await db.get(User, f"lu{i}")).is_active
    assert len(await _actions(db, "auth.ldap.sync_aborted")) == 1
    # 일부만 없으면 소규모 설치도 정상 처리
    ldap_dir["states"] = {"lu0": "missing"}
    res = await ldap_sync.reconcile(db)
    assert res["status"] == "ok" and [x["username"] for x in res["suspended"]] == ["lu0"]
