"""Duo 2단계 인증·인증 방식(amr/acr)·재인증·LDAP 응답 대기 시간 시험.

Duo 는 대역(duo_fakes.FakeDuo)을 사용한다. 공식 SDK 와의 연동은 requests.post 만 교체한 실제 duo_universal.Client 로 확인한다.
"""
from __future__ import annotations

import json
import time
from urllib.parse import parse_qs, urlparse

import jwt
import pyotp
import pytest

from tests.duo_fakes import (  # noqa: F401 — duo_env 는 fixture
    API_HOST, CLIENT_ID, CLIENT_SECRET, FakeAuthApi, FakeDuo, clear_settings, duo_env, enable_duo, make_user,
    set_settings, web,
)

PW = "Correct-Horse-9"


@pytest.fixture(autouse=True)
async def _clean(client):
    await clear_settings()
    yield
    await clear_settings()


async def _login(client, user, **kw):
    return await client.post("/api/auth/login", json={"username": user.username, "password": PW, **kw}, headers=web())


def _sess(fr, client) -> dict:
    from app.auth.deps import unsign_value

    data = unsign_value(client.cookies.get("ws_session"))
    return json.loads(fr.kv["sess:" + data["sid"]][0])


# ── Duo 꺼짐: 기존 동작 그대로 ───────────────────────────


async def test_login_unchanged_without_duo(client, duo_env):
    u = await make_user()
    r = await _login(client, u)
    assert r.status_code == 200 and "requires_2fa" not in r.json()
    rec = _sess(duo_env, client)
    assert rec["amr"] == ["pwd"] and "mfa_at" not in rec

    t = await make_user(totp_secret=pyotp.random_base32())
    client.cookies.clear()
    r = await _login(client, t)
    assert r.json()["requires_2fa"] is True and r.json()["methods"] == ["totp"]
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": r.json()["temp_token"],
                                                        "code": pyotp.TOTP(t.totp_secret).now()}, headers=web())
    assert r.status_code == 200
    rec = _sess(duo_env, client)
    assert rec["amr"] == ["pwd", "otp", "mfa"] and rec["mfa_at"]


# ── Universal Prompt 로그인 ─────────────────────────────


async def test_duo_login_flow_one_time_state(client, duo_env):
    await enable_duo()
    u = await make_user(mfa_method="duo")
    r = await _login(client, u)
    body = r.json()
    assert body["methods"] == ["duo"] and body["default"] == "duo"
    r = await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"], "redirect": "/mail"},
                          headers=web())
    assert r.status_code == 200
    url = r.json()["auth_url"]
    assert url.startswith(f"https://{API_HOST}/")
    state = parse_qs(urlparse(url).query)["state"][0]
    assert FakeDuo.last_auth["username"] == u.username
    assert FakeDuo.last_auth["redirect"].endswith("/api/auth/duo/callback")
    nonce = FakeDuo.last_auth["nonce"]
    assert nonce and len(nonce) > 16

    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert r.status_code == 302 and r.headers["location"] == "/mail"
    assert FakeDuo.exchanges[-1] == ("good-code", u.username, nonce)
    rec = _sess(duo_env, client)
    assert rec["amr"] == ["pwd", "duo", "swk", "mfa"] and rec["mfa_at"]
    # 쿠키에도 amr 이 실린다(ws-sso 가 읽는다)
    from app.auth.deps import unsign_value
    assert "mfa" in unsign_value(client.cookies.get("ws_session"))["amr"]

    # 같은 state 재사용 불가(세션 쿠키만 지운다 — 흐름 묶음 쿠키까지 지우면 다른 브라우저로 판정된다)
    client.cookies.delete("ws_session")
    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert r.status_code == 302 and "duo_error=state" in r.headers["location"]


async def test_duo_denied_counts_failures(client, duo_env):
    from app.auth import security_policy

    await enable_duo()
    u = await make_user(mfa_method="duo")
    FakeDuo.result = "deny"
    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        body = (await _login(client, u)).json()
        url = (await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]},
                                 headers=web())).json()["auth_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
        r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
        assert "duo_error=denied" in r.headers["location"]
        assert "ws_session" not in client.cookies
    body = (await _login(client, u)).json()
    r = await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]}, headers=web())
    assert r.status_code == 429


async def test_bad_code_and_cancel_rejected(client, duo_env):
    await enable_duo()
    u = await make_user(mfa_method="duo")
    for qs in ("duo_code=forged", "error=access_denied"):
        body = (await _login(client, u)).json()
        url = (await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]},
                                 headers=web())).json()["auth_url"]
        state = parse_qs(urlparse(url).query)["state"][0]
        r = await client.get(f"/api/auth/duo/callback?state={state}&{qs}")
        assert "duo_error=" in r.headers["location"] and "ws_session" not in client.cookies


async def test_required_mode_blocks_totp(client, duo_env):
    await enable_duo(mode="required")
    t = await make_user(totp_secret=pyotp.random_base32())
    body = (await _login(client, t)).json()
    assert body["methods"] == ["duo"]
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"],
                                                        "code": pyotp.TOTP(t.totp_secret).now()}, headers=web())
    assert r.status_code == 400


async def test_optional_mode_offers_both_and_policy(client, duo_env):
    from app.auth import security_policy

    await enable_duo()
    t = await make_user(totp_secret=pyotp.random_base32())
    assert (await _login(client, t)).json()["methods"] == ["totp", "duo"]
    plain = await make_user()
    r = await _login(client, plain)
    assert "requires_2fa" not in r.json()          # 선택 안 한 사용자는 2단계 없음
    client.cookies.clear()
    security_policy._cache["p"] = (time.monotonic(), {**security_policy.DEFAULTS, "require_2fa": "all"})
    assert (await _login(client, plain)).json()["methods"] == ["duo"]   # 정책 대상이면 Duo 제시


async def test_group_scope(client, duo_env):
    from app.db.session import async_session
    from app.groups.models import Group, GroupMember

    async with async_session() as s:
        g = Group(name="duo-pilot-" + str(time.time_ns()))
        s.add(g)
        await s.flush()
        gid = g.id
        await s.commit()
    await enable_duo(scope="groups", groups=[gid])
    inside = await make_user(mfa_method="duo")
    outside = await make_user(mfa_method="duo")
    async with async_session() as s:
        s.add(GroupMember(group_id=gid, user_id=inside.id))
        await s.commit()
    assert (await _login(client, inside)).json()["methods"] == ["duo"]
    assert "requires_2fa" not in (await _login(client, outside)).json()


async def test_failmode(client, duo_env):
    await enable_duo(mode="required", failmode="closed")
    u = await make_user()
    t = await make_user(totp_secret=pyotp.random_base32())
    FakeDuo.health_ok = False
    r = await _login(client, u)
    assert r.status_code == 503 and r.json()["code"] == "duo_unavailable"
    # OTP 앱이 있으면 OTP 앱으로 넘어간다
    assert (await _login(client, t)).json()["methods"] == ["totp"]
    from app.auth import duo
    duo._health_cache.clear()
    client.cookies.clear()
    await set_settings({"auth.duo.failmode": "open"})
    r = await _login(client, u)
    assert r.status_code == 200 and "requires_2fa" not in r.json()
    assert _sess(duo_env, client)["amr"] == ["pwd"]


async def test_break_glass_skips_duo(client, duo_env):
    u = await make_user()
    await enable_duo(mode="required", break_glass=[u.username])
    r = await _login(client, u)
    assert r.status_code == 200 and "requires_2fa" not in r.json()
    assert duo_env.notified == [u.username]
    from app.auth import mfa
    items = await mfa.recent_break_glass()
    assert items[0]["username"] == u.username and items[0]["active"] is True
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import async_session
    async with async_session() as s:
        acts = (await s.execute(select(AuditLog.action).where(AuditLog.actor_id == u.id))).scalars().all()
    assert "auth.duo.break_glass" in acts


async def test_duo_session_satisfies_2fa_requirement(client, duo_env):
    from app.auth import security_policy

    await enable_duo(mode="required")
    u = await make_user()
    security_policy._cache["p"] = (time.monotonic(), {**security_policy.DEFAULTS, "require_2fa": "all", "duo_on": True})
    body = (await _login(client, u)).json()
    url = (await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]},
                             headers=web())).json()["auth_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    me = await client.get("/api/auth/me")
    assert me.status_code == 200 and me.json()["totp_setup_required"] is False
    r = await client.get("/api/auth/users/search?q=x")
    assert r.status_code == 200
    # Duo 를 끄면 같은 세션이라도 OTP 앱 등록을 강제한다
    security_policy._cache["p"] = (time.monotonic(), {**security_policy.DEFAULTS, "require_2fa": "all", "duo_on": False})
    assert (await client.get("/api/auth/me")).json()["totp_setup_required"] is True


async def test_totp_failure_reports_remaining(client, duo_env):
    from app.auth import security_policy

    t = await make_user(totp_secret=pyotp.random_base32())
    body = (await _login(client, t)).json()
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"], "code": "000000"},
                          headers=web())
    assert r.status_code == 401 and r.json()["remaining_attempts"] == security_policy.TWO_FA_MAX_FAILS - 1


# ── 관리 설정 ──────────────────────────────────────────


async def _admin_client(client, duo_env):
    admin = await make_user(is_admin=True)
    await _login(client, admin)
    return admin


async def test_admin_config_masks_secret_and_validates(client, duo_env):
    admin = await _admin_client(client, duo_env)
    r = await client.put("/api/admin/auth/duo", json={"client_id": "short"}, headers=web())
    assert r.status_code == 400
    r = await client.put("/api/admin/auth/duo", json={
        "client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "api_host": "https://" + API_HOST + "/",
        "failmode": "open", "enabled": True,
    }, headers=web())
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["client_secret"] == "***" and body["api_host"] == API_HOST
    assert CLIENT_SECRET not in r.text
    assert body["redirect_uri"].endswith("/api/auth/duo/callback")
    # failmode=closed 로 켜려면 비상 계정이 필요하다
    r = await client.put("/api/admin/auth/duo", json={"failmode": "closed"}, headers=web())
    assert r.status_code == 400
    r = await client.put("/api/admin/auth/duo", json={"failmode": "closed", "break_glass": ["nobody-x"]}, headers=web())
    assert r.status_code == 400
    r = await client.put("/api/admin/auth/duo", json={"failmode": "closed", "break_glass": [admin.username]},
                         headers=web())
    assert r.status_code == 200
    # 감사 로그에 비밀값이 남지 않는다
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import async_session
    async with async_session() as s:
        rows = (await s.execute(select(AuditLog.details).where(AuditLog.action == "settings.duo.update"))).scalars().all()
    assert rows and all(CLIENT_SECRET not in (d or "") for d in rows)
    r = await client.post("/api/admin/auth/duo/test", headers=web())
    assert r.json()["ok"] is True
    FakeDuo.health_ok = False
    r = await client.post("/api/admin/auth/duo/test", headers=web())
    assert r.json()["ok"] is False and CLIENT_SECRET not in r.text


async def test_non_admin_cannot_read_config(client, duo_env):
    u = await make_user()
    await _login(client, u)
    assert (await client.get("/api/admin/auth/duo")).status_code == 403


async def test_preference(client, duo_env):
    u = await make_user()
    await _login(client, u)
    assert (await client.put("/api/auth/mfa/preference", json={"method": "duo"}, headers=web())).status_code == 400
    await enable_duo()
    r = await client.get("/api/auth/mfa/methods")
    assert r.json()["duo"] is True and r.json()["totp"] is False
    assert (await client.put("/api/auth/mfa/preference", json={"method": "duo"}, headers=web())).status_code == 200
    assert (await client.put("/api/auth/mfa/preference", json={"method": "totp"}, headers=web())).status_code == 400


# ── 공식 SDK 연동(실제 duo_universal.Client, HTTP 만 가짜) ──


def test_real_sdk_exchange_validates_token(monkeypatch):
    import asyncio

    from app.auth import duo

    cfg = {"client_id": CLIENT_ID, "client_secret": CLIENT_SECRET, "api_host": API_HOST}
    client = duo._default_client_factory(cfg, "https://ws.example.test/api/auth/duo/callback")
    state = client.generate_state()
    url = client.create_auth_url("alice", state, "n" * 32)
    assert url.startswith(f"https://{API_HOST}/oauth/v1/authorize?") and "nonce=" in url

    class Resp:
        status_code = 200

        def __init__(self, token):
            self._t = token
            self.content = json.dumps({"id_token": token}).encode()

        def json(self):
            return {"id_token": self._t}

    def fake_post(url, **kw):
        now = int(time.time())
        tok = jwt.encode({"aud": CLIENT_ID, "iss": f"https://{API_HOST}/oauth/v1/token", "iat": now, "exp": now + 300,
                          "preferred_username": "alice", "nonce": "n" * 32,
                          "auth_result": {"result": "allow"}, "auth_context": {"factor": "phone_call"}},
                         CLIENT_SECRET, algorithm="HS512")
        return Resp(tok)

    import duo_universal.client as duc
    monkeypatch.setattr(duc.requests, "post", fake_post)
    monkeypatch.setattr(duo, "_client_factory", duo._default_client_factory)
    full = cfg
    token = asyncio.run(duo.finish(full, {"duo_user": "alice", "nonce": "n" * 32}, "code"))
    assert duo.token_factor(token) == "phone_call"
    # nonce 가 다르면 SDK 가 거부한다
    with pytest.raises(duo.DuoError):
        asyncio.run(duo.finish(full, {"duo_user": "alice", "nonce": "x" * 32}, "code"))
    with pytest.raises(duo.DuoError):
        asyncio.run(duo.finish(full, {"duo_user": "mallory", "nonce": "n" * 32}, "code"))


def test_factor_amr_mapping():
    from app.auth import mfa

    assert mfa.duo_factor_amr("duo_push") == ["swk"]
    assert mfa.duo_factor_amr("phone_call") == ["tel"]
    assert mfa.duo_factor_amr("sms_passcode") == ["sms"]
    assert mfa.duo_factor_amr("webauthn_security_key") == ["hwk"]
    assert mfa.duo_factor_amr("passcode") == ["otp"]
    assert mfa.duo_factor_amr("remembered_device") == []
    assert mfa.acr_satisfied([mfa.ACR_MFA], ["pwd"]) == (False, None)
    assert mfa.acr_satisfied([mfa.ACR_MFA], ["pwd", "mfa"]) == (True, mfa.ACR_MFA)
    assert mfa.acr_satisfied(["urn:unknown"], ["pwd"]) == (True, mfa.ACR_1FA)


# ── step-up ────────────────────────────────────────────


async def _stepup_audit(user_id: str) -> list[dict]:
    """이 사용자의 auth.stepup 감사 details(기록 순)."""
    from sqlalchemy import select

    from app.db.models import AuditLog
    from app.db.session import async_session
    async with async_session() as s:
        rows = (await s.execute(select(AuditLog).where(AuditLog.actor_id == user_id, AuditLog.action == "auth.stepup")
                                .order_by(AuditLog.created_at))).scalars().all()
    return [json.loads(r.details or "{}") for r in rows]


async def test_stepup_disabled_by_default(client, duo_env):
    await _admin_client(client, duo_env)
    assert (await client.get("/api/admin/settings/security-policy")).status_code == 200


async def test_stepup_admin_and_password_change(client, duo_env):
    secret = pyotp.random_base32()
    admin = await make_user(is_admin=True)
    from app.db.session import async_session
    from app.db.models import User
    async with async_session() as s:
        (await s.get(User, admin.id)).totp_secret = secret
        await s.commit()
    body = (await _login(client, admin)).json()
    await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"],
                                                    "code": pyotp.TOTP(secret).now()}, headers=web())
    await set_settings({"auth.stepup.enabled": "true", "auth.stepup.window_minutes": "10"})
    from app.auth import stepup
    stepup._cache.clear()
    # 로그인 때 2단계를 했으므로 아직 신선하다
    assert (await client.get("/api/admin/settings/security-policy")).status_code == 200
    # 오래된 것으로 만든다
    from app.auth.deps import unsign_value
    sid = unsign_value(client.cookies.get("ws_session"))["sid"]
    rec = json.loads(duo_env.kv["sess:" + sid][0])
    rec["mfa_at"] = int(time.time()) - 3600
    duo_env.kv["sess:" + sid] = (json.dumps(rec), None)
    r = await client.get("/api/admin/settings/security-policy")
    assert r.status_code == 403 and r.headers.get("x-stepup-required") == "1"
    r = await client.post("/api/auth/change-password",
                          json={"current_password": PW, "new_password": "Another-Horse-77x"}, headers=web())
    assert r.status_code == 403
    st = (await client.get("/api/auth/stepup/status")).json()
    assert st["enabled"] and not st["fresh"] and "totp" in st["methods"]
    assert (await client.post("/api/auth/stepup/totp", json={"code": "000000"}, headers=web())).status_code == 401
    r = await client.post("/api/auth/stepup/totp", json={"code": pyotp.TOTP(secret).now()}, headers=web())
    assert r.status_code == 200
    assert (await client.get("/api/admin/settings/security-policy")).status_code == 200
    rec = json.loads(duo_env.kv["sess:" + sid][0])
    assert rec["mfa_at"] > time.time() - 5
    # 복구 코드로 재인증하면 감사 기록에도 복구 코드로 남는다
    from app.auth import two_factor
    async with async_session() as s:
        two_factor.set_codes(await s.get(User, admin.id), ["abcd-efgh"])
        await s.commit()
    r = await client.post("/api/auth/stepup/totp", json={"code": "abcd-efgh"}, headers=web())
    assert r.status_code == 200
    assert [d["method"] for d in await _stepup_audit(admin.id)] == ["totp", "recovery"]


async def test_stepup_password_fallback_and_duo_push(client, duo_env):
    u = await make_user()
    await _login(client, u)
    await set_settings({"auth.stepup.enabled": "true"})
    from app.auth import stepup
    stepup._cache.clear()
    r = await client.post("/api/auth/me/app-passwords", json={"name": "phone", "scopes": ["mail"]}, headers=web())
    assert r.status_code == 403
    st = (await client.get("/api/auth/stepup/status")).json()
    assert st["methods"] == ["password"]
    assert (await client.post("/api/auth/stepup/password", json={"password": "wrong"}, headers=web())).status_code == 401
    assert (await client.post("/api/auth/stepup/password", json={"password": PW}, headers=web())).status_code == 200
    r = await client.post("/api/auth/me/app-passwords", json={"name": "phone", "scopes": ["mail"]}, headers=web())
    assert r.status_code == 201

    # Duo push(Auth API) — 다른 사용자
    await enable_duo(auth_api_ikey="DIAUTHAPIXXXXXXXXXXX")
    from app.mail.crypto import encrypt_password
    await set_settings({"auth.duo.auth_api_skey": encrypt_password("k" * 40)})
    v = await make_user(mfa_method="duo")
    client.cookies.clear()
    body = (await _login(client, v)).json()
    url = (await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]},
                             headers=web())).json()["auth_url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    st = (await client.get("/api/auth/stepup/status")).json()
    assert st["fresh"] and st["methods"][:2] == ["duo", "duo_push"]
    txid = (await client.post("/api/auth/stepup/duo/push", headers=web())).json()["txid"]
    assert FakeAuthApi.calls[-1]["factor"] == "push" and FakeAuthApi.calls[-1]["async_txn"] is True
    FakeAuthApi.status = {"waiting": True, "success": False, "status": "pushed"}
    assert (await client.get(f"/api/auth/stepup/duo/push/{txid}")).json()["state"] == "waiting"
    FakeAuthApi.status = {"waiting": False, "success": True, "status": "allow"}
    assert (await client.get(f"/api/auth/stepup/duo/push/{txid}")).json()["state"] == "allow"
    # 남의 txid·끝난 txid 는 받지 않는다
    assert (await client.get(f"/api/auth/stepup/duo/push/{txid}")).status_code == 400

    # 푸시가 도착하지 않을 때 — Duo Mobile 패스코드. 틀리면 2단계 실패로 집계한다
    r = await client.post("/api/auth/stepup/duo/passcode", json={"code": "000000"}, headers=web())
    assert r.status_code == 401
    assert FakeAuthApi.calls[-1]["factor"] == "passcode" and FakeAuthApi.calls[-1]["passcode"] == "000000"
    assert (await client.get("/api/auth/stepup/status")).json()["remaining_attempts"] == 4
    assert (await client.post("/api/auth/stepup/duo/passcode", json={"code": "12"}, headers=web())).status_code == 401
    r = await client.post("/api/auth/stepup/duo/passcode", json={"code": "123 456"}, headers=web())
    assert r.status_code == 200
    assert (await client.get("/api/auth/stepup/status")).json()["remaining_attempts"] == 5
    assert [d["method"] for d in await _stepup_audit(u.id)] == ["password"]
    assert [d["method"] for d in await _stepup_audit(v.id)] == ["duo_push", "duo_passcode"]


async def test_stepup_duo_redirect(client, duo_env):
    await enable_duo()
    u = await make_user(mfa_method="duo")
    body = (await _login(client, u)).json()
    url = (await client.post("/api/auth/2fa/duo/start", json={"temp_token": body["temp_token"]},
                             headers=web())).json()["auth_url"]
    await client.get(f"/api/auth/duo/callback?state={parse_qs(urlparse(url).query)['state'][0]}&duo_code=good-code")
    r = await client.post("/api/auth/stepup/duo/start", json={"return_to": "/admin/security"}, headers=web())
    state = parse_qs(urlparse(r.json()["auth_url"]).query)["state"][0]
    before = client.cookies.get("ws_session")
    r = await client.get(f"/api/auth/duo/callback?state={state}&duo_code=good-code")
    assert r.status_code == 302 and r.headers["location"] == "/admin/security"
    from app.auth.deps import unsign_value
    after = unsign_value(client.cookies.get("ws_session"))
    assert unsign_value(before)["sid"] == after["sid"]          # 같은 sid 로 다시 서명
    assert "mfa" in after["amr"] and after["mt"]
    d = (await _stepup_audit(u.id))[-1]
    assert d["method"] == "duo" and "factor" in d


# ── OIDC amr·acr·acr_values ─────────────────────────────


async def _oidc_setup(monkeypatch):
    from app.auth import oauth_provider

    clients = {"rp1": {"secret": "rp-secret", "redirect_uris": ["https://rp.example.test/cb"],
                       "trusted": True, "scopes": ["openid", "profile", "email"]}}
    monkeypatch.setattr(oauth_provider, "_get_clients", lambda: clients)


async def _authorize(client, **params):
    import base64
    import hashlib

    verifier = "v" * 50
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    q = {"response_type": "code", "client_id": "rp1", "redirect_uri": "https://rp.example.test/cb",
         "scope": "openid", "state": "st", "nonce": "nn", "code_challenge": challenge,
         "code_challenge_method": "S256", **params}
    r = await client.get("/oauth/authorize", params=q)
    return r, verifier


async def test_oidc_tokens_carry_amr_acr(client, duo_env, monkeypatch):
    await _oidc_setup(monkeypatch)
    secret = pyotp.random_base32()
    u = await make_user(totp_secret=secret)
    body = (await _login(client, u)).json()
    await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"],
                                                    "code": pyotp.TOTP(secret).now()}, headers=web())
    r, verifier = await _authorize(client, acr_values="urn:just-workspace:acr:mfa")
    assert r.status_code == 302, r.text
    code = parse_qs(urlparse(r.headers["location"]).query)["code"][0]
    r = await client.post("/oauth/token", data={"grant_type": "authorization_code", "code": code,
                                                "redirect_uri": "https://rp.example.test/cb", "client_id": "rp1",
                                                "client_secret": "rp-secret", "code_verifier": verifier})
    assert r.status_code == 200, r.text
    idt = jwt.decode(r.json()["id_token"], options={"verify_signature": False})
    assert idt["amr"] == ["pwd", "otp", "mfa"] and idt["acr"] == "urn:just-workspace:acr:mfa" and idt["auth_time"]
    at = jwt.decode(r.json()["access_token"], options={"verify_signature": False})
    assert at["amr"] == idt["amr"] and at["acr"] == idt["acr"]
    meta = (await client.get("/.well-known/openid-configuration")).json()
    assert "urn:just-workspace:acr:mfa" in meta["acr_values_supported"]
    assert "amr" in meta["claims_supported"]


async def test_oidc_acr_values_stepup_or_unmet(client, duo_env, monkeypatch):
    await _oidc_setup(monkeypatch)
    plain = await make_user()
    await _login(client, plain)
    r, _ = await _authorize(client, acr_values="urn:just-workspace:acr:mfa")
    # 2단계 방식이 없는 계정 — 충족 불가
    assert r.status_code == 302 and "error=unmet_authentication_requirements" in r.headers["location"]
    r, _ = await _authorize(client, acr_values="urn:just-workspace:acr:mfa", prompt="none")
    assert "error=interaction_required" in r.headers["location"]
    # 1단계 요청은 그대로 통과(acr = 1fa)
    r, _ = await _authorize(client, acr_values="urn:just-workspace:acr:1fa")
    assert "code=" in r.headers["location"]
    # OTP 앱이 있는 사용자가 비밀번호만으로 된 세션(옛 세션 등)이면 step-up 으로 보낸다
    t = await make_user(totp_secret=pyotp.random_base32())
    client.cookies.clear()
    from app.auth import sessions as sess_mod
    from app.auth.deps import sign_value
    sid = await sess_mod.create_session(t.id, "1.2.3.4", "", "ua", 3600)
    client.cookies.set("ws_session", sign_value({"user_id": t.id, "tv": 0, "sid": sid}))
    r, _ = await _authorize(client, acr_values="urn:just-workspace:acr:mfa")
    assert r.status_code == 302 and r.headers["location"].startswith("/login?stepup=1&redirect=")


# ── LDAP 시간 제한 ─────────────────────────────────────


async def test_ldap_timeout_setting(client, duo_env):
    from app.auth import ldap_client

    await _admin_client(client, duo_env)
    assert (await client.put("/api/admin/auth/ldap", json={"timeout": 121}, headers=web())).status_code == 400
    r = await client.put("/api/admin/auth/ldap", json={"timeout": 60}, headers=web())
    assert r.status_code == 200 and r.json()["timeout"] == 60
    assert ldap_client.clamp_timeout("999") == 120 and ldap_client.clamp_timeout("x") == 10

    seen = {}

    class FakeServer:
        def __init__(self, host, **kw):
            seen["server"] = kw

    class FakeConn:
        def __init__(self, server, **kw):
            seen.setdefault("conns", []).append(kw)
            self.entries = []

        def search(self, *a, **kw):
            return True

        def unbind(self):
            pass

    import ldap3
    import sys
    monkey = pytest.MonkeyPatch()
    monkey.setattr(ldap3, "Server", FakeServer)
    monkey.setattr(ldap3, "Connection", FakeConn)
    try:
        cfg = {"host": "h", "port": 636, "use_ssl": True, "bind_dn": "cn=svc", "bind_password": "p",
               "base_dn": "dc=x", "user_filter": "(uid={username})", "attr_email": "mail", "attr_name": "cn",
               "timeout": 90}
        ldap_client._authenticate_sync(cfg, "alice", "pw")
    finally:
        monkey.undo()
    assert seen["server"]["connect_timeout"] == 10
    assert seen["conns"][0]["receive_timeout"] == 90
    assert "ldap3" in sys.modules


async def test_recovery_codes_under_required_and_failclosed(client, duo_env):
    from app.auth import duo, two_factor
    from app.db.models import User
    from app.db.session import async_session

    await enable_duo(mode="required", failmode="closed")
    secret = pyotp.random_base32()
    u = await make_user(totp_secret=secret)
    async with async_session() as s:
        row = await s.get(User, u.id)
        codes = two_factor.issue_new_codes(row)
        await s.commit()
    body = (await _login(client, u)).json()
    assert body["methods"] == ["duo", "recovery"]
    # OTP 앱 코드는 받지 않는다(복구 코드로만 대신)
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"],
                                                        "code": pyotp.TOTP(secret).now()}, headers=web())
    assert r.status_code == 401
    r = await client.post("/api/auth/2fa/verify", json={"temp_token": body["temp_token"], "code": codes[0]},
                          headers=web())
    assert r.status_code == 200
    # Duo 장애 + 차단: OTP 앱이 있으면 OTP 앱, 복구 코드도 제시
    client.cookies.clear()
    FakeDuo.health_ok = False
    duo._health_cache.clear()
    assert (await _login(client, u)).json()["methods"] == ["totp", "recovery"]


async def test_failopen_notice(client, duo_env):
    await enable_duo(mode="required", failmode="open")
    u = await make_user()
    FakeDuo.health_ok = False
    r = await _login(client, u)
    assert r.status_code == 200 and r.json()["notice"] == "duo_failopen"
    assert "ws_session" in client.cookies
