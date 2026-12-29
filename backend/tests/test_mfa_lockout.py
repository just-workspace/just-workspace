"""2단계 인증·Duo·재인증의 잠김 방지 시험.

업데이트 후 기존 사용자의 로그인이 유지되는지, Duo 를 사용할 수 없을 때 정책대로 동작하는지, 서버 명령으로 구제할 수 있는지를
확인한다. 재인증을 우회하는 경로(OTP 앱의 신규 등록, 기본 수단의 해제, OAuth 토큰)도 함께 확인한다.
"""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlparse

import pyotp
import pytest

from tests.duo_fakes import (  # noqa: F401 — duo_env 는 fixture
    FakeAuthApi, FakeDuo, clear_settings, duo_env, enable_duo, make_user, set_settings, web,
)

PW = "Correct-Horse-9"


@pytest.fixture(autouse=True)
async def _clean(client):
    keys = ("auth.duo.", "auth.stepup.", "auth.require_2fa", "auth.ldap.")
    await clear_settings(keys)
    yield
    await clear_settings(keys)


def _reload():
    from app.auth import duo, security_policy, stepup

    duo._health_cache.clear()
    security_policy.invalidate_cache()
    stepup.invalidate_cache()


async def _set(**values):
    await set_settings({f"auth.{k}": v for k, v in values.items()})
    _reload()


async def _login(client, user, password=PW):
    client.cookies.clear()
    return await client.post("/api/auth/login", json={"username": user.username, "password": password}, headers=web())


async def _verify(client, token, code):
    return await client.post("/api/auth/2fa/verify", json={"temp_token": token, "code": code}, headers=web())


async def _update(user, **values):
    from app.db.models import User
    from app.db.session import async_session

    async with async_session() as s:
        row = await s.get(User, user.id)
        for k, v in values.items():
            setattr(row, k, v)
        await s.commit()


async def _row(user):
    from app.db.models import User
    from app.db.session import async_session

    async with async_session() as s:
        return await s.get(User, user.id)


async def _actions(user_id):
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import async_session

    async with async_session() as s:
        return (await s.execute(select(AuditLog.action).where(AuditLog.actor_id == user_id))).scalars().all()


# ── 업데이트 후의 기존 사용자 ─────────────────────────────


@pytest.fixture()
def no_duo_traffic(duo_env, monkeypatch):
    """Duo 를 켜지 않은 설치 — SDK 를 사용하면 실패한다."""
    from app.auth import duo, duo_admin

    def boom(*a):
        raise AssertionError("Duo 를 켜지 않았는데 SDK 를 호출했다")

    for mod, name in ((duo, "_client_factory"), (duo, "_auth_factory"), (duo_admin, "_admin_factory")):
        monkeypatch.setattr(mod, name, boom)
    return duo_env


async def test_existing_users_log_in_after_upgrade(client, no_duo_traffic, monkeypatch):
    from app.auth import ldap_client
    from app.auth.deps import sign_value

    # 비밀번호만 사용하는 사용자와 OTP 앱을 등록하지 않은 관리자
    for user in (await make_user(), await make_user(is_admin=True)):
        r = await _login(client, user)
        assert r.status_code == 200 and "requires_2fa" not in r.json() and "notice" not in r.json()
        assert (await client.get("/api/auth/me")).json()["totp_setup_required"] is False
    assert (await client.get("/api/admin/settings/security-policy")).status_code == 200

    # OTP 앱 사용자 — 로그인 응답의 기존 필드가 유지되고 OTP 앱 코드와 복구 코드가 모두 동작한다
    from app.auth import two_factor
    secret = pyotp.random_base32()
    otp_user = await make_user(totp_secret=secret)
    two_factor.set_codes(otp_user, ["abcd-efgh"])
    await _update(otp_user, totp_recovery_codes=otp_user.totp_recovery_codes)
    r = await _login(client, otp_user)
    assert r.json()["requires_2fa"] is True and r.json()["methods"] == ["totp", "recovery"]
    assert (await _verify(client, r.json()["temp_token"], pyotp.TOTP(secret).now())).status_code == 200
    r = await _login(client, otp_user)
    assert (await _verify(client, r.json()["temp_token"], "abcd-efgh")).status_code == 200
    # 이전 버전이 업데이트 직전에 발급한 임시 토큰(허용 수단의 기록이 없다)
    old = sign_value({"user_id": otp_user.id, "purpose": "2fa", "remember_me": False})
    assert (await _verify(client, old, pyotp.TOTP(secret).now())).status_code == 200

    # LDAP 사용자
    async def directory(db, username, password):
        return {"dn": "uid=kim,dc=x", "email": None, "name": "kim"} if password == "dir-pw" else None

    monkeypatch.setattr(ldap_client, "authenticate", directory)
    await _set(**{"ldap.enabled": "true"})
    ldap_user = await make_user(auth_source="ldap", external_id="uid=kim,dc=x")
    assert (await _login(client, ldap_user, "dir-pw")).status_code == 200
    assert (await _login(client, ldap_user)).status_code == 401


async def test_existing_sessions_survive_upgrade(client, no_duo_traffic):
    """이전 버전이 발급한 쿠키와 세션 레코드에는 인증 방식이 없다."""
    from app.auth.deps import sign_value

    u = await make_user()
    no_duo_traffic.kv["sess:old-sid"] = (json.dumps({"user_id": u.id, "ip": "", "created": 1, "last_seen": int(time.time()),
                                                     "ttl": 3600}), None)
    client.cookies.set("ws_session", sign_value({"user_id": u.id, "tv": 0, "sid": "old-sid"}))
    assert (await client.get("/api/auth/me")).status_code == 200
    st = (await client.get("/api/auth/stepup/status")).json()
    assert st["enabled"] is False and st["methods"] == ["password"]


async def test_unregistered_admin_under_required_policy_can_enroll(client, no_duo_traffic):
    """2단계 필수 정책의 미등록 관리자 — 로그인할 수 있고, 등록을 마치면 같은 세션으로 관리 화면을 사용한다."""
    admin = await make_user(is_admin=True)
    await _set(require_2fa="admins")
    assert (await _login(client, admin)).status_code == 200
    assert (await client.get("/api/admin/groups")).headers["x-totp-setup-required"] == "1"
    secret = (await client.post("/api/auth/2fa/setup", headers=web())).json()["secret"]
    r = await client.post("/api/auth/2fa/enable", json={"secret": secret, "code": pyotp.TOTP(secret).now()}, headers=web())
    assert r.status_code == 200
    assert (await client.get("/api/admin/groups")).status_code == 200


# ── Duo 를 사용할 수 없을 때 ──────────────────────────────


async def test_unreadable_secret_does_not_disable_second_factor(client, duo_env):
    """SECRET_KEY 가 변경되어 Client secret 을 복호화할 수 없으면 '꺼짐'이 아니라 '연결 실패'로 처리한다."""
    u, glass = await make_user(), await make_user(is_admin=True)
    await enable_duo(mode="required", client_secret="not-decryptable", break_glass=[glass.username])
    r = await _login(client, u)
    assert r.status_code == 503 and r.json()["code"] == "duo_unavailable"
    # 비상 계정은 로그인하여 설정을 수정할 수 있다. 읽을 수 없는 secret 을 둔 채로는 저장되지 않는다
    assert (await _login(client, glass)).json()["notice"] == "break_glass"
    r = await client.put("/api/admin/auth/duo", json={"mode": "optional"}, headers=web())
    assert r.status_code == 400 and "SECRET_KEY" in r.json()["detail"]
    assert (await client.put("/api/admin/auth/duo", json={"enabled": False}, headers=web())).status_code == 200
    assert (await _login(client, u)).status_code == 200


async def test_unresponsive_duo_is_bounded(client, duo_env, monkeypatch):
    """응답하지 않는 Duo 는 시간 제한 후 장애로 처리하고, 이후의 로그인은 캐시된 판정을 사용한다."""
    from app.auth import duo

    calls = []

    class Hanging(FakeDuo):
        def health_check(self):
            calls.append(1)
            time.sleep(0.5)

    monkeypatch.setattr(duo, "_client_factory", lambda cfg, redirect: Hanging(cfg, redirect))
    monkeypatch.setattr(duo, "HEALTH_TIMEOUT", 0.05)
    await enable_duo(mode="required")
    u = await make_user()
    for _ in range(3):
        assert (await _login(client, u)).status_code == 503
    assert len(calls) == 1


async def test_outage_by_account_kind(client, duo_env):
    """차단 정책의 장애 중 로그인 — OTP 앱 등록자·비상 계정은 가능하고 Duo 만 사용하는 계정은 거부된다."""
    secret = pyotp.random_base32()
    otp, only, glass = await make_user(totp_secret=secret), await make_user(), await make_user(totp_secret=secret)
    await enable_duo(mode="required", break_glass=[glass.username])
    FakeDuo.health_ok = False
    r = await _login(client, otp)
    assert r.json()["methods"] == ["totp"]
    assert (await _verify(client, r.json()["temp_token"], pyotp.TOTP(secret).now())).status_code == 200
    assert (await _login(client, only)).status_code == 503
    assert "auth.duo.failclosed" in await _actions(only.id)
    # OTP 앱을 등록한 비상 계정은 OTP 앱을 요구한다. 세션 기록은 2단계까지 마친 후에 남는다
    from app.auth import mfa
    r = await _login(client, glass)
    assert r.json()["methods"] == ["totp"] and await mfa.recent_break_glass() == []
    r = await _verify(client, r.json()["temp_token"], pyotp.TOTP(secret).now())
    assert r.json()["notice"] == "break_glass"
    assert [i["username"] for i in await mfa.recent_break_glass()] == [glass.username]


async def test_mail_and_ldap_do_not_bypass_duo(client, duo_env):
    """메일·LDAP 은 Duo 를 거칠 수 없으므로 웹이 Duo 를 요구하는 계정의 비밀번호를 받지 않는다."""
    from app.auth import protocol_guard, security_policy
    from app.db.session import async_session

    pol = dict(security_policy.DEFAULTS)
    plain, chosen, otp = await make_user(), await make_user(mfa_method="duo"), await make_user(totp_secret="A" * 16)

    async def allowed(*users):
        _reload()
        async with async_session() as db:
            return [await protocol_guard.account_password_permitted(db, pol, u) for u in users]

    assert await allowed(plain, chosen, otp) == [True, True, True]          # Duo 꺼짐
    await enable_duo(mode="optional")
    assert await allowed(plain, chosen, otp) == [True, False, True]         # otp 는 비밀번호+OTP 로 확인한다
    await enable_duo(mode="required", failmode="open")
    assert await allowed(plain, chosen, otp) == [False, False, False]
    FakeDuo.health_ok = False
    assert await allowed(plain, chosen, otp) == [False, False, True]


# ── 재인증 ────────────────────────────────────────────


async def _stepup(client, how, body):
    return await client.post(f"/api/auth/stepup/{how}", json=body, headers=web())


async def test_enrolling_otp_app_needs_stepup(client, duo_env):
    """세션만 탈취한 사람이 자신의 OTP 앱을 등록하여 재인증을 통과할 수 없어야 한다."""
    u = await make_user()
    await _set(**{"stepup.enabled": "true"})
    await _login(client, u)
    secret = pyotp.random_base32()
    enable = {"secret": secret, "code": pyotp.TOTP(secret).now()}
    for path, body in (("setup", {}), ("enable", enable)):
        r = await client.post(f"/api/auth/2fa/{path}", json=body, headers=web())
        assert r.status_code == 403 and r.headers["x-stepup-required"] == "1", path
    assert (await _stepup(client, "password", {"password": PW})).status_code == 200
    assert (await client.post("/api/auth/2fa/enable", json=enable, headers=web())).status_code == 200
    # 등록 후에는 비밀번호 재확인이 인정되지 않지만, 방금 확인한 OTP 앱 코드가 재인증으로 기록되어 있다
    assert (await client.post("/api/auth/me/app-passwords", json={"name": "phone", "scopes": ["mail"]},
                              headers=web())).status_code == 201
    assert (await _stepup(client, "password", {"password": PW})).status_code == 400


async def test_clearing_duo_preference_needs_stepup(client, duo_env):
    """선택 정책에서 기본 수단을 해제하면 다음 로그인부터 2단계가 없어지므로 해제와 같은 확인을 요구한다."""
    from app.auth import sessions as sess_mod
    from app.auth.deps import sign_value

    await enable_duo(mode="optional")
    await _set(**{"stepup.enabled": "true"})
    u = await make_user(mfa_method="duo")
    sid = await sess_mod.create_session(u.id, "", "", "ua", 3600)
    client.cookies.set("ws_session", sign_value({"user_id": u.id, "tv": 0, "sid": sid}))
    r = await client.put("/api/auth/mfa/preference", json={"method": None}, headers=web())
    assert r.status_code == 403 and (await _row(u)).mfa_method == "duo"


async def test_required_mode_and_outage_in_stepup(client, duo_env):
    """재인증의 수단도 로그인과 같은 규칙을 따른다."""
    from app.auth import stepup
    from app.db.session import async_session

    otp, only = await make_user(totp_secret=pyotp.random_base32()), await make_user()

    async def methods(u):
        _reload()
        async with async_session() as db:
            return (await stepup.user_methods(db, u))["methods"]

    assert await methods(otp) == ["totp"] and await methods(only) == ["password"]
    await enable_duo(mode="required")
    assert await methods(otp) == ["duo"] and await methods(only) == ["duo"]
    await enable_duo(mode="optional")
    assert await methods(otp) == ["duo", "totp"]
    FakeDuo.health_ok = False
    await enable_duo(mode="required", failmode="closed")
    assert await methods(otp) == ["totp"] and await methods(only) == []
    await enable_duo(mode="required", failmode="open")
    assert await methods(only) == ["password"]
    await enable_duo(mode="required", break_glass=[only.username])
    assert await methods(only) == ["password"]


async def test_failopen_admin_can_turn_duo_off(client, duo_env):
    """통과 정책의 장애 중에 로그인한 관리자가 비밀번호 재확인으로 Duo 를 끌 수 있다."""
    admin = await make_user(is_admin=True)
    await enable_duo(mode="required", failmode="open")
    await _set(**{"stepup.enabled": "true"})
    FakeDuo.health_ok = False
    assert (await _login(client, admin)).json()["notice"] == "duo_failopen"
    off = {"enabled": False}
    assert (await client.put("/api/admin/auth/duo", json=off, headers=web())).headers["x-stepup-required"] == "1"
    assert (await _stepup(client, "password", {"password": PW})).status_code == 200
    # Duo 가 복구되면 비밀번호 재확인은 더 이상 인정되지 않는다
    FakeDuo.health_ok = True
    _reload()
    assert (await client.put("/api/admin/auth/duo", json=off, headers=web())).status_code == 403
    FakeDuo.health_ok = False
    _reload()
    assert (await client.put("/api/admin/auth/duo", json=off, headers=web())).status_code == 200


async def test_policy_change_needs_stepup_even_without_admin_scope(client, duo_env):
    admin = await make_user(is_admin=True)
    await _set(**{"stepup.enabled": "true", "stepup.admin": "false"})
    await _login(client, admin)
    assert (await client.get("/api/admin/groups")).status_code == 200
    r = await client.put("/api/admin/settings/security-policy", json={"stepup_enabled": False}, headers=web())
    assert r.status_code == 403 and r.headers["x-stepup-required"] == "1"
    assert (await _stepup(client, "password", {"password": PW})).status_code == 200
    r = await client.put("/api/admin/settings/security-policy", json={"stepup_enabled": False}, headers=web())
    assert r.status_code == 200 and r.json()["stepup_enabled"] is False
    r = await client.put("/api/admin/settings/security-policy", json={"stepup_window_minutes": 0}, headers=web())
    assert r.status_code == 400


async def test_oauth_token_cannot_replace_stepup(client, duo_env, monkeypatch):
    """데스크톱 앱의 OAuth 토큰에는 재인증을 기록할 세션이 없다. 통과시키면 탈취한 세션으로 토큰을 받아 재인증을 우회할 수 있다."""
    from app.auth import deps

    admin = await make_user(is_admin=True)

    async def first_party(db, token):
        return (await _row(admin), {}) if token == "app-token" else None

    monkeypatch.setattr(deps, "_first_party_oauth", first_party)
    auth = {"Authorization": "Bearer app-token"}
    client.cookies.clear()
    assert (await client.get("/api/admin/groups", headers=auth)).status_code == 200
    await _set(**{"stepup.enabled": "true"})
    r = await client.get("/api/admin/groups", headers=auth)
    assert r.status_code == 403 and r.headers["x-stepup-required"] == "session"


async def test_ldap_stepup_and_directory_outage(client, duo_env, monkeypatch):
    from app.auth import ldap_client, security_policy
    from app.auth import sessions as sess_mod
    from app.auth.deps import sign_value

    state = {"down": False}

    async def strict(db, username, password):
        if state["down"]:
            raise ldap_client.LdapUnavailable("down")
        return {"dn": "x"} if password == "dir-pw" else None

    monkeypatch.setattr(ldap_client, "authenticate_strict", strict)
    await _set(**{"ldap.enabled": "true"})
    u = await make_user(auth_source="ldap", external_id="uid=x")
    sid = await sess_mod.create_session(u.id, "", "", "ua", 3600)
    client.cookies.set("ws_session", sign_value({"user_id": u.id, "tv": 0, "sid": sid}))
    assert (await _stepup(client, "password", {"password": PW})).status_code == 401          # 이전 로컬 비밀번호는 사용할 수 없다
    assert await security_policy.remaining_2fa_attempts(u.id) == security_policy.TWO_FA_MAX_FAILS - 1
    state["down"] = True
    assert (await _stepup(client, "password", {"password": "dir-pw"})).status_code == 503
    assert await security_policy.remaining_2fa_attempts(u.id) == security_policy.TWO_FA_MAX_FAILS - 1      # 장애는 집계하지 않는다
    state["down"] = False
    assert (await _stepup(client, "password", {"password": "dir-pw"})).status_code == 200


async def test_lock_blocks_only_protected_actions(client, duo_env):
    from app.auth import security_policy

    admin = await make_user(is_admin=True)
    await _login(client, admin)
    await _set(**{"stepup.enabled": "true"})
    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        assert (await _stepup(client, "password", {"password": "wrong"})).status_code == 401
    assert (await _stepup(client, "password", {"password": PW})).status_code == 429
    assert (await client.get("/api/admin/groups")).headers["x-stepup-required"] == "locked"
    assert (await client.get("/api/auth/me")).status_code == 200


async def test_push_timeout_is_not_a_failure(client, duo_env):
    from app.auth import security_policy
    from app.auth import sessions as sess_mod
    from app.auth.deps import sign_value
    from app.mail.crypto import encrypt_password

    await enable_duo(auth_api_ikey="DIAUTHAPIXXXXXXXXXXX", auth_api_skey=encrypt_password("k" * 40))
    u = await make_user(mfa_method="duo")
    sid = await sess_mod.create_session(u.id, "", "", "ua", 3600)
    client.cookies.set("ws_session", sign_value({"user_id": u.id, "tv": 0, "sid": sid}))
    for status, state, left in (("timeout", "timeout", 5), ("deny", "denied", 4)):
        txid = (await _stepup(client, "duo/push", {})).json()["txid"]
        FakeAuthApi.status = {"waiting": False, "success": False, "status": status}
        assert (await client.get(f"/api/auth/stepup/duo/push/{txid}")).json()["state"] == state
        assert await security_policy.remaining_2fa_attempts(u.id) == left


async def test_password_change_keeps_second_factor(client, duo_env):
    secret = pyotp.random_base32()
    u = await make_user(totp_secret=secret)
    await _set(**{"stepup.enabled": "true"})
    r = await _login(client, u)
    await _verify(client, r.json()["temp_token"], pyotp.TOTP(secret).now())
    r = await client.post("/api/auth/change-password",
                          json={"current_password": PW, "new_password": "Another-Horse-77x"}, headers=web())
    assert r.status_code == 200, r.text
    assert (await client.get("/api/auth/stepup/status")).json()["fresh"] is True


async def test_duo_callback_rejects_stale_and_foreign_flows(client, duo_env):
    """진행 중에 비밀번호 변경·강제 로그아웃이 있었거나 시작한 브라우저가 아니면 세션을 발급하지 않는다."""
    await enable_duo(mode="required")
    u = await make_user()

    async def begin():
        token = (await _login(client, u)).json()["temp_token"]
        r = await client.post("/api/auth/2fa/duo/start", json={"temp_token": token, "redirect": "//evil.example"}, headers=web())
        return parse_qs(urlparse(r.json()["auth_url"]).query)["state"][0]

    state = await begin()
    await _update(u, token_version=1)
    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert "duo_error=session" in r.headers["location"] and "ws_session" not in client.cookies
    state = await begin()
    client.cookies.clear()                                  # 다른 브라우저
    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert "duo_error=browser" in r.headers["location"] and "ws_session" not in client.cookies
    state = await begin()
    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert r.headers["location"] == "/" and "ws_session" in client.cookies      # 외부 주소로 이동하지 않는다


# ── 관리자·서버 명령의 구제 ───────────────────────────────


async def test_admin_reset(client, duo_env):
    from app.auth import security_policy

    admin, u = await make_user(is_admin=True), await make_user(totp_secret=pyotp.random_base32(), mfa_method="totp")
    await _login(client, admin)
    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        await security_policy.record_2fa_failure(u.id)
    assert (await client.post(f"/api/admin/users/{u.id}/reset-2fa", headers=web())).status_code == 200
    row = await _row(u)
    assert (row.totp_secret, row.totp_recovery_codes, row.mfa_method) == (None, None, None)
    assert await security_policy.check_2fa_lock(u.id) == 0
    assert "requires_2fa" not in (await _login(client, u)).json()
    await _login(client, admin)
    assert (await client.post(f"/api/admin/users/{u.id}/reset-2fa", headers=web())).status_code == 400


async def test_cli_rescue(client, duo_env, capsys):
    """Duo 장애로 관리자 전원이 로그인할 수 없는 경우 — 서버 명령으로 Duo·재인증·잠금을 해제한다."""
    from app import cli
    from app.auth import security_policy

    admin = await make_user(is_admin=True, totp_secret=pyotp.random_base32(), mfa_method="totp")
    other = await make_user(is_admin=True)
    await enable_duo(mode="required", break_glass=["nobody"])
    await _set(**{"stepup.enabled": "true"})
    FakeDuo.health_ok = False
    assert (await _login(client, other)).status_code == 503
    shown = "\n".join(await cli.auth_rescue())
    assert "Duo: 켜짐" in shown and "비상 계정: 없음" in shown and "재인증: 켜짐" in shown
    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        await security_policy.record_2fa_failure(admin.id)
    shown = "\n".join(await cli.auth_rescue(duo_off=True, stepup_off=True, unlock=admin.username))
    assert "Duo: 꺼짐" in shown and "재인증: 꺼짐" in shown and await security_policy.check_2fa_lock(admin.id) == 0
    _reload()
    assert (await _login(client, other)).status_code == 200
    # OTP 앱과 비밀번호를 모두 분실한 관리자
    password = await cli.reset_admin(admin.username, disable_2fa=True)
    r = await _login(client, admin, password)
    assert r.status_code == 200 and "requires_2fa" not in r.json()
    assert (await client.get("/api/admin/groups")).status_code == 200
    with pytest.raises(cli.ResetRefused):
        await cli.auth_rescue(unlock="no-such-user")
    assert cli.build_parser().parse_args(["auth-rescue", "--duo-off"]).duo_off is True
