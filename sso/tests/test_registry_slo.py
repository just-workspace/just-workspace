"""관리 화면의 SP 등록부, 인증 등급, 단일 로그아웃."""

from __future__ import annotations

import base64
import html
import json
import re
import types
from urllib.parse import parse_qs, unquote, urlparse

import pytest
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.saml import NAMEID_FORMAT_PERSISTENT, AuthnContextClassRef, NameID, Subject
from saml2.samlp import STATUS_PARTIAL_LOGOUT, STATUS_SUCCESS, RequestedAuthnContext
from saml2.xmldsig import SIG_RSA_SHA256

from conftest import IDP_BASE, IDP_ENTITY, SP_A, SP_B, USER, make_cookie, sp_client

NEW = "https://sp-new.example.test/metadata"
REFEDS = "https://refeds.org/profile/mfa"
PPT = "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"
KERBEROS = "urn:oasis:names:tc:SAML:2.0:ac:classes:Kerberos"
MFA = {"amr": ["pwd", "otp", "mfa"]}


def _row(entity_id=NEW, *, enabled=True, allowed_groups=(), **config) -> dict:
    base = entity_id.rsplit("/", 1)[0]
    return {"entity_id": entity_id, "name": "새 서비스", "enabled": enabled, "allowed_groups": json.dumps(list(allowed_groups)),
            "config": json.dumps({"acs_url": f"{base}/acs", **config})}


@pytest.fixture
def md(client) -> str:
    return client.get("/sso/saml/metadata").text


def _path(url: str) -> str:
    u = urlparse(url)
    return u.path + ("?" + u.query if u.query else "")


def _cookie(**extra) -> dict:
    return {"Cookie": f"ws_session={make_cookie(age=60, **extra)}"}


def _start(client, md, entity=NEW, headers=None, rac=None, extra="", **kw):
    sp = sp_client(entity, metadata_xml=md)
    if rac:
        kw["requested_authn_context"] = RequestedAuthnContext(
            authn_context_class_ref=[AuthnContextClassRef(text=r) for r in rac[1:]], comparison=rac[0])
    reqid, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT, **kw)
    return sp, reqid, client.get(_path(dict(info["headers"])["Location"]) + extra, headers=headers or _cookie())


def _fields(resp) -> dict:
    assert resp.status_code == 200, resp.text
    return {html.unescape(m[1]): html.unescape(m[2]) for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', resp.text)}


def _assertion(sp, reqid, resp):
    out = sp.parse_authn_request_response(_fields(resp)["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    return out.ava, out.assertion.authn_statement[0].authn_context.authn_context_class_ref.text


# ── 등록부 ─────────────────────────────────────────────


def test_env_sps_are_unchanged_without_a_registry(client, md):
    """1.1.0 에서 등록한 SP — 등록부가 비어 있으면 2단계 세션과 인증 등급의 요구를 포함하여 이전과 같다."""
    for headers, rac in ((_cookie(), None), (_cookie(**MFA), None), (_cookie(), ("exact", REFEDS)), (_cookie(**MFA), ("exact", REFEDS)),
                         (_cookie(), ("minimum", KERBEROS))):
        sp, reqid, r = _start(client, md, SP_A, headers, rac)
        ava, ctx = _assertion(sp, reqid, r)
        assert ctx == PPT and set(ava) == {"uid", "mail", "displayName", "groups"} and ava["groups"] == ["admin", "staff", "운영팀"]


def test_registered_sp_is_picked_up_without_a_restart(client, md, registry):
    assert _start(client, md)[2].status_code == 400
    registry["rows"] = [_row(name_id_format="emailaddress",
                             attribute_map={"Email": "email", "DisplayName": "display_name", "FirstName": "first_name", "team": "groups"})]
    sp, reqid, r = _start(client, md)
    ava, ctx = _assertion(sp, reqid, r)
    # 이름이 같은(대소문자 무시) 기본 속성은 매핑한 속성으로 대체한다
    assert ava == {"uid": ["alice"], "mail": [USER.email], "Email": [USER.email], "DisplayName": [USER.display_name],
                   "FirstName": ["Alice"], "team": ["admin", "staff", "운영팀"], "groups": ["admin", "staff", "운영팀"]}
    assert ctx == PPT
    # .env 의 SP 도 계속 동작한다
    assert _start(client, md, SP_A)[2].status_code == 200


def test_registry_row_overrides_and_hides_the_env_entry(client, md, registry):
    registry["rows"] = [_row(SP_B, name_id_format="unspecified")]
    assert "SAMLResponse" in _start(client, md, SP_B)[2].text
    registry["rows"] = [_row(SP_B, enabled=False)]
    assert _start(client, md, SP_B)[2].status_code == 400


def test_broken_row_or_unreadable_registry_does_not_stop_other_sps(client, md, registry):
    registry["rows"] = [{**_row(), "config": "{"}, _row("https://sp-c.example.test/metadata", attribute_map={"x": "password_hash"}), _row(SP_B)]
    assert _start(client, md)[2].status_code == 400
    assert _start(client, md, SP_A)[2].status_code == 200 and _start(client, md, SP_B)[2].status_code == 200
    registry["rows"] = None                          # DB 장애 — 직전의 등록부를 유지한다
    assert _start(client, md, SP_B)[2].status_code == 200


def test_row_that_breaks_the_idp_is_excluded_alone(client, md, registry, monkeypatch):
    """검사를 통과했으나 IdP 를 생성할 수 없는 항목 — 재기동 직후에도 나머지 SP 는 로그인할 수 있고, 이후의 변경도 반영한다."""
    from app import saml_router

    bad, real = "https://broken.example.test/metadata", saml_router._build

    def build(sps):
        if bad in sps:
            raise RuntimeError("metadata")
        return real(sps)

    monkeypatch.setattr(saml_router, "_build", build)
    registry["rows"] = [_row(bad), _row(), _row(SP_B, enabled=False)]
    saml_router._state["checked"] = 0.0
    assert _start(client, md)[2].status_code == 200 and _start(client, md, SP_A)[2].status_code == 200
    assert _start(client, md, bad)[2].status_code == 400 and _start(client, md, SP_B)[2].status_code == 400


def test_allowed_groups(client, md, registry, monkeypatch):
    import dataclasses

    import conftest
    from app import identity

    async def plain_user(db, user_id):
        return dataclasses.replace(USER, is_admin=False), conftest.TOKEN_VERSION

    monkeypatch.setattr(identity, "get_user_by_id", plain_user)
    registry["rows"] = [_row(allowed_groups=["g1", "admin"])]
    r = _start(client, md)[2]
    assert r.status_code == 403 and "SAMLResponse" not in r.text
    registry["groups"] = {"g1"}
    assert "SAMLResponse" in _start(client, md)[2].text
    # "admin" 은 관리자 표식이며 이름이 admin 인 그룹이 아니다(그룹은 id 로 비교한다)
    registry["groups"], registry["rows"] = {"g2"}, [_row(allowed_groups=["admin"])]
    assert _start(client, md)[2].status_code == 403


# ── 인증 등급 ──────────────────────────────────────────


def test_requested_mfa_goes_through_step_up_then_no_authn_context(client, md, registry):
    registry["rows"] = [_row()]
    sp, reqid, r = _start(client, md, rac=("exact", REFEDS))
    assert r.status_code == 302 and r.headers["location"].startswith("/login?stepup=1&redirect=")
    resume = unquote(r.headers["location"].split("redirect=")[1])
    # 재인증했으나 여전히 1단계인 세션
    xml = base64.b64decode(_fields(client.get(resume, headers=_cookie()))["SAMLResponse"]).decode()
    assert "status:NoAuthnContext" in xml and "status:Requester" in xml and f'InResponseTo="{reqid}"' in xml
    assert "SignatureValue" in xml and "Assertion" not in xml
    ava, ctx = _assertion(sp, reqid, client.get(resume, headers=_cookie(**MFA)))
    assert ctx == REFEDS


def test_mfa_grade_setting_and_sp_value(client, md, registry):
    registry["rows"] = [_row(mfa_authn_context="https://sp.example.test/mfa")]
    assert _assertion(*_start(client, md, headers=_cookie(**MFA)))[1] == "https://sp.example.test/mfa"
    assert _assertion(*_start(client, md, headers=_cookie()))[1] == PPT
    assert _assertion(*_start(client, md, SP_A, _cookie(**MFA)))[1] == PPT
    registry["settings"] = {"sso.saml.mfa_authn_context": "true"}
    assert _assertion(*_start(client, md, SP_A, _cookie(**MFA)))[1] == REFEDS


def test_decision_table():
    from app.authn_context import UNSPECIFIED, decide

    def d(cmp, *refs, mfa=False, grade=False, strict=False, custom=None):
        sp = types.SimpleNamespace(mfa_authn_context=custom, strict_authn_context=strict)
        got = decide({"cmp": cmp, "refs": list(refs)}, sp, mfa=mfa, mfa_grade=grade)
        return got.class_ref if got.outcome == "ok" else got.outcome

    assert d("exact", PPT) == PPT and d("exact", PPT, mfa=True, grade=True) == PPT
    assert d("exact", REFEDS, PPT) == PPT and d("exact", REFEDS, PPT, mfa=True) == REFEDS
    assert d("exact", REFEDS) == "stepup" and d("minimum", REFEDS) == "stepup" and d("better", PPT) == "stepup"
    assert d("minimum", PPT) == PPT and d("minimum", PPT, mfa=True, grade=True) == REFEDS
    assert d("minimum", REFEDS, mfa=True) == REFEDS and d("better", PPT, mfa=True) == REFEDS and d("better", REFEDS, mfa=True) == "fail"
    assert d("maximum", PPT, mfa=True, grade=True) == PPT and d("maximum", REFEDS) == PPT and d("maximum", UNSPECIFIED) == UNSPECIFIED
    assert d("exact", KERBEROS) == PPT and d("exact", KERBEROS, strict=True) == "fail"
    assert d("exact", "urn:x", custom="urn:x") == "stepup" and d("exact", "urn:x", custom="urn:x", mfa=True) == "urn:x"


def test_login_hint_for_another_user_forces_a_new_login(client, md, registry):
    registry["rows"] = [_row(honor_login_hint=True)]
    r = _start(client, md, extra="&login_hint=bob%40example.test")[2]
    assert r.status_code == 302 and r.headers["location"].startswith("/login?force=1")
    assert "SAMLResponse" in _start(client, md, extra="&login_hint=ALICE%40example.test")[2].text
    subject = Subject(name_id=NameID(text="bob"))
    assert _start(client, md, subject=subject)[2].status_code == 302
    # 지정하지 않은 SP 는 이전과 같이 무시한다
    assert "SAMLResponse" in _start(client, md, SP_A, extra="&login_hint=bob")[2].text


# ── 단일 로그아웃 ──────────────────────────────────────


@pytest.fixture
def revoked(monkeypatch):
    from app import identity

    state = {"ok": True, "calls": []}

    async def _revoke(sid, user_id):
        state["calls"].append((sid, user_id))
        return state["ok"]

    monkeypatch.setattr(identity, "revoke_backend_session", _revoke)
    return state


def _logout_request(client, md, name=None, headers=None):
    from app.saml_router import persistent_name_id

    sp = sp_client(SP_A, metadata_xml=md)
    nid = NameID(format=NAMEID_FORMAT_PERSISTENT, name_qualifier=IDP_ENTITY, sp_name_qualifier=SP_A,
                 text=name or persistent_name_id(USER.id, SP_A))
    _, req = sp.create_logout_request(f"{IDP_BASE}/sso/saml/slo", issuer_entity_id=IDP_ENTITY, name_id=nid, sign=False)
    info = sp.apply_binding(BINDING_HTTP_REDIRECT, str(req), f"{IDP_BASE}/sso/saml/slo", "rs", sign=True, sigalg=SIG_RSA_SHA256)
    r = client.get(_path(dict(info["headers"])["Location"]), headers=headers or _cookie())
    loc = r.headers.get("location") or html.unescape(re.search(r'<a href="([^"]+)"', r.text)[1])
    q = parse_qs(urlparse(loc).query)
    assert loc.startswith("https://sp-a.example.test/slo?") and q["RelayState"] == ["rs"]
    return r, sp.parse_logout_request_response(q["SAMLResponse"][0], BINDING_HTTP_REDIRECT).response.status.status_code


def test_sp_initiated_logout_is_partial_by_default(client, md, revoked):
    r, status = _logout_request(client, md)
    assert status.value == STATUS_SUCCESS and status.status_code.value == STATUS_PARTIAL_LOGOUT
    assert not revoked["calls"] and "set-cookie" not in r.headers


def test_sp_initiated_logout_ends_the_session_and_propagates(client, md, registry, revoked):
    registry["settings"] = {"sso.saml.slo": "true"}
    registry["rows"] = [_row(slo_url="https://sp-new.example.test/slo"),
                        _row("https://sp-x.example.test/metadata", slo_url="https://sp-x.example.test/slo", allowed_groups=["other"])]
    r, status = _logout_request(client, md)
    # USER 는 관리자이나 "admin" 이 허용되지 않은 SP 는 로그인한 적이 없으므로 전파하지 않는다
    assert status.value == STATUS_SUCCESS and status.status_code is None
    assert revoked["calls"] == [("sid-1", USER.id)] and 'ws_session=""' in r.headers["set-cookie"]
    frames = [html.unescape(u) for u in re.findall(r'<iframe src="([^"]+)"', r.text)]
    assert [urlparse(u).netloc for u in frames] == ["sp-new.example.test"]
    q = parse_qs(urlparse(frames[0]).query)
    assert "SAMLRequest" in q and "Signature" in q
    assert "frame-src https://sp-new.example.test;" in r.headers["content-security-policy"]


@pytest.mark.parametrize("case", ["other-user", "no-session", "backend-down"])
def test_sp_initiated_logout_stays_partial_when_it_cannot_end_the_session(client, md, registry, revoked, case):
    registry["settings"] = {"sso.saml.slo": "true"}
    revoked["ok"] = case != "backend-down"
    r, status = _logout_request(client, md, name="someone-else" if case == "other-user" else None,
                                headers={"Cookie": "x=1"} if case == "no-session" else None)
    assert status.status_code.value == STATUS_PARTIAL_LOGOUT and "set-cookie" not in r.headers


def test_unsigned_logout_request_never_ends_the_session(client, md, registry, revoked):
    """SP 인증서가 없으면 요청의 서명을 검증할 수 없다."""
    registry["settings"] = {"sso.saml.slo": "true"}
    registry["rows"] = [_row(SP_B, slo_url="https://sp-b.example.test/slo", name_id_format="unspecified")]
    sp = sp_client(SP_B, metadata_xml=md)
    _, req = sp.create_logout_request(f"{IDP_BASE}/sso/saml/slo", issuer_entity_id=IDP_ENTITY, name_id=NameID(text=USER.username), sign=False)
    info = sp.apply_binding(BINDING_HTTP_REDIRECT, str(req), f"{IDP_BASE}/sso/saml/slo", "", sign=False)
    assert client.get(_path(dict(info["headers"])["Location"]), headers=_cookie()).status_code == 302
    assert not revoked["calls"]


def test_idp_initiated_logout(client, md, registry, revoked, monkeypatch):
    from app import identity

    own = {"Origin": IDP_BASE, "Content-Type": "application/x-www-form-urlencoded"}
    assert client.post("/sso/saml/logout", headers={**_cookie(), "Origin": "https://evil.example"}).status_code == 403
    assert client.post("/sso/saml/logout", headers=_cookie()).status_code == 403
    assert not revoked["calls"]
    r = client.post("/sso/saml/logout", headers={**_cookie(), **own})
    assert "<iframe" not in r.text and revoked["calls"] == [("sid-1", USER.id)]      # 설정이 꺼져 있으면 전파하지 않는다
    registry["settings"] = {"sso.saml.slo": "true"}
    r = client.post("/sso/saml/logout", headers={**_cookie(), **own})
    assert "https://sp-a.example.test/slo?SAMLRequest=" in r.text and 'location.replace("/login")' in r.text
    # 세션을 종료하지 못했으면 로그아웃된 것으로 표시하지 않는다
    revoked["ok"] = False
    r = client.post("/sso/saml/logout", headers={**_cookie(), **own})
    assert r.status_code == 503 and "set-cookie" not in r.headers

    # 워크스페이스 세션이 먼저 종료된 경우(유휴 로그아웃 등)에도 SP 에는 전파한다
    async def _dead(cookie):
        return {"valid": False}

    monkeypatch.setattr(identity, "check_backend_session", _dead)
    assert "<iframe" in client.post("/sso/saml/logout", headers={**_cookie(), **own}).text
    assert "<iframe" not in client.post("/sso/saml/logout", headers={**_cookie(tv=99), **own}).text


def test_sp_logout_response_is_accepted_in_the_hidden_frame(client):
    assert client.get("/sso/saml/slo?SAMLResponse=x").status_code == 200
