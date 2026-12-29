"""세션 판정(backend 내부 API)·2단계 등록 강제."""

from __future__ import annotations

import asyncio
import json
from urllib.parse import parse_qs, urlparse

import httpx
import pytest
from saml2 import BINDING_HTTP_REDIRECT

from conftest import IDP_ENTITY, SP_A, USER, make_cookie, sp_client


def _path(url: str) -> str:
    u = urlparse(url)
    return u.path + ("?" + u.query if u.query else "")


@pytest.fixture
def idp_metadata(client) -> str:
    return client.get("/sso/saml/metadata").text


@pytest.fixture
def verdict(monkeypatch):
    """backend 세션 판정 응답을 정한다. value=None 이면 판정 불가(fail-open)."""
    from app import identity

    state = {"value": None, "calls": []}

    async def _check(cookie):
        state["calls"].append(cookie)
        return state["value"]

    monkeypatch.setattr(identity, "check_backend_session", _check)
    return state


def _authn_path(md, entity_id=SP_A) -> str:
    sp = sp_client(entity_id, metadata_xml=md)
    _, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT)
    return _path(dict(info["headers"])["Location"])


def _login(client, md, cookie):
    return client.get(_authn_path(md), headers={"Cookie": f"ws_session={cookie}"})


# ── 115·8: backend 가 끊은 세션은 SAML 에서도 끊긴다 ─────────────


def test_revoked_session_is_not_accepted(client, idp_metadata, verdict):
    verdict["value"] = {"valid": False}
    r = _login(client, idp_metadata, make_cookie(age=60))
    assert r.status_code == 302 and r.headers["location"].startswith("/login?redirect=")
    assert "SAMLResponse" not in r.text
    assert verdict["calls"]                         # backend 판정을 실제로 물었다


def test_valid_session_issues_assertion(client, idp_metadata, verdict):
    verdict["value"] = {"valid": True, "user_id": USER.id, "sid": "sid-1", "mfa_setup_required": False}
    r = _login(client, idp_metadata, make_cookie(age=60))
    assert r.status_code == 200 and "SAMLResponse" in r.text


def test_verdict_for_other_user_is_rejected(client, idp_metadata, verdict):
    verdict["value"] = {"valid": True, "user_id": "someone-else", "mfa_setup_required": False}
    r = _login(client, idp_metadata, make_cookie(age=60))
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


def test_failopen_keeps_legacy_signature_cap(client, idp_metadata, verdict):
    # backend 판정을 못 받으면 서명·tv 만 보되 서명 상한은 예전 30일
    verdict["value"] = None
    r = _login(client, idp_metadata, make_cookie(age=86400 * 10))
    assert r.status_code == 200 and "SAMLResponse" in r.text
    r = _login(client, idp_metadata, make_cookie(age=86400 * 31))
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


def test_verified_session_may_be_older_than_30_days(client, idp_metadata, verdict):
    # backend 가 유효하다고 판정하면(로그인 기억 60일 등) 30일이 지나도 통한다
    verdict["value"] = {"valid": True, "user_id": USER.id, "mfa_setup_required": False}
    r = _login(client, idp_metadata, make_cookie(age=86400 * 45))
    assert r.status_code == 200 and "SAMLResponse" in r.text


def test_purpose_token_is_not_a_session(client, idp_metadata, verdict):
    verdict["value"] = {"valid": True, "user_id": USER.id, "mfa_setup_required": False}
    r = _login(client, idp_metadata, make_cookie(age=60, purpose="2fa"))
    assert r.status_code == 302 and r.headers["location"].startswith("/login")


# ── 116: 2단계 등록 강제 ───────────────────────────────


def test_mfa_setup_required_blocks_assertion(client, idp_metadata, verdict):
    verdict["value"] = {"valid": True, "user_id": USER.id, "mfa_setup_required": True}
    r = _login(client, idp_metadata, make_cookie(age=60))
    assert r.status_code == 302
    assert r.headers["location"].startswith("/settings/security?enroll=1&next=")
    assert "SAMLResponse" not in r.text
    # 등록을 마치면 같은 SAML 요청으로 돌아온다 — next 는 이어 가기 주소이고, 등록 뒤에는 어설션이 발급된다
    nxt = parse_qs(urlparse(r.headers["location"]).query)["next"][0]
    assert nxt.startswith("/sso/saml/continue?p=")
    verdict["value"] = {"valid": True, "user_id": USER.id, "mfa_setup_required": False}
    r2 = client.get(nxt, headers={"Cookie": f"ws_session={make_cookie(age=60)}"})
    assert r2.status_code == 200 and "SAMLResponse" in r2.text


class _Res:
    def __init__(self, v):
        self.v = v

    def scalar_one_or_none(self):
        return self.v


class _Db:
    def __init__(self, has_totp):
        self.has_totp = has_totp

    async def execute(self, *a, **kw):
        return _Res(self.has_totp)

    async def rollback(self):
        return None


@pytest.mark.parametrize("policy,has_totp,expected", [
    ("off", False, False),
    ("all", False, True),
    ("all", True, False),
    ("admins", False, True),          # USER 는 관리자
])
def test_local_mfa_setup_rule(monkeypatch, policy, has_totp, expected):
    from app import identity

    async def _setting(db, key):
        assert key == "auth.require_2fa"
        return policy

    monkeypatch.setattr(identity, "_get_system_setting", _setting)
    assert asyncio.run(identity.local_mfa_setup_required(_Db(has_totp), USER)) is expected


def test_enrollment_is_enforced_on_resume_too(client, idp_metadata, verdict):
    """로그인 후 재개(/continue) 경로에서도 등록 전에는 발급하지 않는다."""
    r = client.get(_authn_path(idp_metadata))                                        # 세션 없음 → 로그인
    p = parse_qs(urlparse(r.headers["location"]).query)["redirect"][0]
    verdict["value"] = {"valid": True, "user_id": USER.id, "mfa_setup_required": True}
    r = client.get(p, headers={"Cookie": f"ws_session={make_cookie()}"})
    assert r.status_code == 302 and r.headers["location"].startswith("/settings/security?enroll=1&next=")


# ── 내부 API 호출 형식 ─────────────────────────────────


def test_check_backend_session_calls_internal_api(monkeypatch):
    from app import identity
    from app.config import settings

    seen = {}

    def handler(request: httpx.Request):
        seen["url"] = str(request.url)
        seen["key"] = request.headers.get("X-Internal-Key")
        seen["body"] = json.loads(request.content)
        return httpx.Response(200, json={"valid": True, "user_id": USER.id})

    real = httpx.AsyncClient

    class _Client(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(handler)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Client)
    monkeypatch.setattr(settings, "internal_api_key", "k-test")
    out = asyncio.run(identity.check_backend_session("COOKIE"))
    assert out == {"valid": True, "user_id": USER.id}
    assert seen["url"].endswith("/api/internal/sessions/check")
    assert seen["key"] == "k-test" and seen["body"] == {"cookie": "COOKIE"}

    def broken(request):
        raise httpx.ConnectError("down", request=request)

    class _Down(real):
        def __init__(self, *a, **kw):
            kw["transport"] = httpx.MockTransport(broken)
            super().__init__(*a, **kw)

    monkeypatch.setattr(httpx, "AsyncClient", _Down)
    assert asyncio.run(identity.check_backend_session("COOKIE")) is None      # fail-open
    monkeypatch.setattr(settings, "internal_api_key", "")
    assert asyncio.run(identity.check_backend_session("COOKIE")) is None      # 키 없음 — 판정 불가
