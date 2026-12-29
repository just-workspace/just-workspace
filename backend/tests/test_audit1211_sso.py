"""세션 판정 내부 API(ws-sso 용)와 OAuth 제공자 — 동적 등록 상한, 리프레시 scope, 인트로스펙션, 폐기 서명 키."""

import json
import time
import uuid
from datetime import datetime, timedelta, timezone

import jwt
import pytest
from sqlalchemy import delete, select

from app.auth import jwks as jwks_mod
from app.auth import oauth_provider as op
from app.auth import security_policy
from app.auth import sessions as sess_mod
from app.auth.deps import sign_value
from app.db.models import OAuthConsent, OAuthDynamicClient, OAuthRefreshToken, OAuthSigningKey, User
from app.db.session import async_session
from tests.test_oidc_groups_backchannel import LAB_CB, _flow, _login, _user, env  # noqa: F401

CB = "https://claude.ai/api/mcp/auth_callback"
KEY = "k" * 32


# ── 세션 판정 내부 API ──


async def _check(client, cookie, key=KEY):
    return await client.post("/api/internal/sessions/check", json={"cookie": cookie}, headers={"X-Internal-Key": key})


async def test_session_check_follows_backend_rules(env, monkeypatch):  # noqa: F811
    from app.auth import internal_router

    pol = {**security_policy.DEFAULTS}

    async def _pol(db=None):
        return pol

    monkeypatch.setattr(security_policy, "get_policy_cached", _pol)
    monkeypatch.setattr(internal_router.settings, "internal_api_key", KEY)
    c = env["client"]
    uid = await _user()
    sid, cookie = await _login(uid)
    assert (await _check(c, cookie, "wrong")).status_code == 401
    assert (await _check(c, cookie)).json() == {"valid": True, "user_id": uid, "sid": sid, "mfa_setup_required": False, "mfa": False}
    # 2단계 등록 필수 대상이면서 미등록
    pol["require_2fa"] = "all"
    assert (await _check(c, cookie)).json()["mfa_setup_required"] is True
    pol["require_2fa"] = "off"
    # 목적 토큰·위조 값·이전 token_version
    for bad in (sign_value({"user_id": uid, "tv": 0, "sid": sid, "purpose": "2fa"}), "forged",
                sign_value({"user_id": uid, "tv": 7, "sid": sid})):
        assert (await _check(c, bad)).json() == {"valid": False}
    # 기기별 로그아웃
    await sess_mod.revoke_session(sid)
    assert (await _check(c, cookie)).json() == {"valid": False}
    # 유휴 로그아웃
    sid, cookie = await _login(uid)
    pol["idle_timeout_minutes"] = 15
    rec = json.loads(env["redis"].kv[sess_mod._SESS + sid])
    rec["last_seen"] -= 3600
    env["redis"].kv[sess_mod._SESS + sid] = json.dumps(rec)
    assert (await _check(c, cookie)).json() == {"valid": False}
    # 정지된 사용자
    pol["idle_timeout_minutes"] = 0
    _, cookie = await _login(uid)
    async with async_session() as s:
        (await s.get(User, uid)).is_active = False
        await s.commit()
    assert (await _check(c, cookie)).json() == {"valid": False}


# ── 동적 등록(DCR) 상한 ──


@pytest.fixture()
async def dcr():
    async def clear():
        async with async_session() as s:
            await s.execute(delete(OAuthDynamicClient))
            await s.commit()

    await clear()
    yield
    await clear()


async def _add_dcr(cid, *, age: timedelta, used: bool = False):
    now = datetime.now(timezone.utc)
    async with async_session() as s:
        s.add(OAuthDynamicClient(client_id=cid, client_secret_hash="x" * 64, redirect_uris=json.dumps([CB]),
                                 scopes='["mcp:read"]', created_at=now - age, last_used_at=now if used else None))
        await s.commit()


async def _dcr_ids():
    async with async_session() as s:
        return set((await s.execute(select(OAuthDynamicClient.client_id))).scalars().all())


async def test_dcr_cap_evicts_unused_clients(client, dcr, monkeypatch):
    monkeypatch.setattr(op.settings, "oauth_dynamic_clients_max", 3)
    await _add_dcr("dcr_old_unused", age=timedelta(days=3))
    await _add_dcr("dcr_recent_unused", age=timedelta(minutes=30))
    await _add_dcr("dcr_in_use", age=timedelta(days=60), used=True)
    body = {"redirect_uris": [CB], "client_name": "Claude"}
    r = await client.post("/oauth/register", json=body)          # 보관 기한이 지난 미사용분 정리
    assert r.status_code == 201, r.text
    first = r.json()["client_id"]
    assert "dcr_old_unused" not in await _dcr_ids()
    r = await client.post("/oauth/register", json=body)          # 최소 유지 시간이 지난 미사용분 대체
    assert r.status_code == 201, r.text
    ids = await _dcr_ids()
    assert "dcr_recent_unused" not in ids and {"dcr_in_use", first} <= ids
    r = await client.post("/oauth/register", json=body)          # 직전 등록분·사용 중인 항목은 삭제하지 않는다
    assert r.status_code == 400 and "limit" in r.text
    assert "dcr_in_use" in await _dcr_ids()


async def test_dcr_purge_keeps_used_clients_and_live_grants(client, dcr):
    from app.auth.oauth_store import issue_refresh_token

    await _add_dcr("dcr_a", age=timedelta(days=2))
    await _add_dcr("dcr_b", age=timedelta(hours=1))
    await _add_dcr("dcr_c", age=timedelta(days=90), used=True)
    uid = await _user()
    async with async_session() as s:
        assert await op.purge_unused_dynamic_clients(s, timedelta(hours=24)) == 1
        await issue_refresh_token(s, user_id=uid, client_id="dcr_c", scope="mcp:read", resource=None)
        s.add(OAuthConsent(user_id=uid, client_id="dcr_c", scopes="mcp:read"))
        await s.commit()
    assert await _dcr_ids() == {"dcr_b", "dcr_c"}

    from app import cli
    assert {r["client_id"] for r in await cli.oauth_dynamic_clients()} == {"dcr_b", "dcr_c"}
    assert await cli.delete_oauth_dynamic_client("dcr_c") is True
    assert await cli.delete_oauth_dynamic_client("dcr_c") is False
    async with async_session() as s:
        live = (await s.execute(select(OAuthRefreshToken).where(
            OAuthRefreshToken.client_id == "dcr_c", OAuthRefreshToken.revoked_at.is_(None)))).scalars().all()
        consents = (await s.execute(select(OAuthConsent).where(OAuthConsent.client_id == "dcr_c"))).scalars().all()
    assert live == [] and consents == []


# ── 리프레시 invalid_scope ──


async def test_refresh_invalid_scope_does_not_consume_token(env):  # noqa: F811
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    base = {"grant_type": "refresh_token", "refresh_token": tok["refresh_token"],
            "client_id": "netlab", "client_secret": "lab-secret"}
    bad = await env["client"].post("/oauth/token", data={**base, "scope": "openid groups"})
    assert bad.status_code == 400 and "invalid_scope" in bad.text
    ok = await env["client"].post("/oauth/token", data=base)
    assert ok.status_code == 200, ok.text                         # 재사용으로 판정되지 않는다
    again = await env["client"].post("/oauth/token", data=base)
    assert again.status_code == 400 and "invalid_grant" in again.text   # 정상 소비된 토큰의 재사용은 계속 거부


# ── 공개 클라이언트의 인트로스펙션 ──


async def test_public_client_cannot_introspect_foreign_tokens(env):  # noqa: F811
    uid = await _user()
    tok, _ = await _flow(env, uid, "netlab", "openid", LAB_CB, secret="lab-secret")
    c = env["client"]
    for t in (tok["access_token"], tok["refresh_token"]):
        r = await c.post("/oauth/introspect", data={"client_id": "desktop-app", "token": t})
        assert r.status_code == 200 and r.json() == {"active": False}
    mine, _ = await _flow(env, uid, "desktop-app", "openid profile email", "http://127.0.0.1:53111/callback")
    r = await c.post("/oauth/introspect", data={"client_id": "desktop-app", "token": mine["access_token"]})
    assert r.json()["active"] is True
    # 비밀값으로 인증한 trusted 정적 클라이언트는 리소스 서버로서 모든 토큰을 조회한다
    r = await c.post("/oauth/introspect", data={"client_id": "netlab", "client_secret": "lab-secret",
                                                "token": mine["access_token"]})
    assert r.json()["active"] is True


# ── 폐기 서명 키 ──


async def _retired_key(retired_ago: timedelta):
    """폐기 키 하나를 둔다(시험 SQLite 는 purpose 가 유일하므로 기존 폐기 키를 먼저 삭제한다)."""
    kid, priv, pub = jwks_mod._generate()
    now = datetime.now(timezone.utc)
    async with async_session() as s:
        await s.execute(delete(OAuthSigningKey).where(OAuthSigningKey.purpose == jwks_mod.RETIRED_PURPOSE))
        s.add(OAuthSigningKey(kid=kid, purpose=jwks_mod.RETIRED_PURPOSE, algorithm="RS256", private_pem=priv,
                              public_pem=pub, created_at=now - timedelta(days=30), retired_at=now - retired_ago))
        await s.commit()
    return kid, priv


def _forge(kid, priv):
    now = int(time.time())
    return jwt.encode({"iss": op.settings.app_url, "sub": "someone", "client_id": "desktop-app",
                       "type": "workspace_oauth", "iat": now, "exp": now + 600, "jti": uuid.uuid4().hex},
                      priv, algorithm="RS256", headers={"kid": kid, "typ": "at+jwt"})


async def _accepted(token, **kw) -> bool:
    async with async_session() as s:
        try:
            await op.verify_access_token(s, token, options={"verify_aud": False}, **kw)
            return True
        except jwt.PyJWTError:
            return False


async def test_retired_key_rejected_after_token_lifetime(client):
    kid, priv = await _retired_key(timedelta(minutes=10))
    assert await _accepted(_forge(kid, priv))                     # 교체 직전에 발급한 정상 토큰
    kid, priv = await _retired_key(timedelta(hours=3))
    assert not await _accepted(_forge(kid, priv))
    # 로그아웃 id_token_hint 와 같이 권한을 부여하지 않는 식별 용도는 JWKS 보존 기간 동안 허용한다
    assert await _accepted(_forge(kid, priv), allow_retired=True)
    keys = (await client.get("/oauth/jwks.json")).json()["keys"]
    assert kid in {k["kid"] for k in keys}                        # JWKS 게시는 유지(RP 캐시 대비)


async def test_revoke_all_drops_every_previous_key(env):  # noqa: F811
    from app import cli

    async with async_session() as s:
        active = await jwks_mod.get_active_key(s)
    tok = _forge(active.kid, active.private_pem)
    assert await _accepted(tok)
    new_kid = await cli.revoke_oidc_keys()
    assert new_kid != active.kid and not await _accepted(tok)
    keys = (await env["client"].get("/oauth/jwks.json")).json()["keys"]
    assert [k["kid"] for k in keys] == [new_kid]


async def test_other_worker_follows_key_change_immediately(env):  # noqa: F811
    """다른 워커가 키를 교체하면(세대 번호 증가) 캐시 유효 시간 이내라도 다음 서명에서 새 키를 사용한다."""
    async with async_session() as s:
        old = await jwks_mod.get_active_key(s)
        stale = dict(jwks_mod._cache)
        new = await jwks_mod.revoke_all_now(s)
    jwks_mod._cache.update(stale)                                 # 교체를 수행하지 않은 워커의 캐시 상태
    async with async_session() as s:
        got = await jwks_mod.get_active_key(s)
    assert got.kid == new.kid != old.kid
