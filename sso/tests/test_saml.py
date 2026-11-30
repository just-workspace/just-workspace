"""SAML IdP 종단 테스트 — pysaml2 SP 로 요청을 생성하고 응답을 검증한다."""

from __future__ import annotations

import base64
import html
import re
import xml.etree.ElementTree as ET
from urllib.parse import parse_qs, urlparse

import pytest
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.saml import NAMEID_FORMAT_PERSISTENT, NameID
from saml2.samlp import STATUS_PARTIAL_LOGOUT, STATUS_SUCCESS
from saml2.xmldsig import SIG_RSA_SHA256

from conftest import IDP_BASE, IDP_ENTITY, SP_A, SP_B, SP_SIGNED, USER, make_cookie, sp_client

SSO_URL = f"{IDP_BASE}/sso/saml/sso"
SLO_URL = f"{IDP_BASE}/sso/saml/slo"
MD_NS = {"md": "urn:oasis:names:tc:SAML:2.0:metadata", "ds": "http://www.w3.org/2000/09/xmldsig#"}


@pytest.fixture
def idp_metadata(client) -> str:
    r = client.get("/sso/saml/metadata")
    assert r.status_code == 200
    return r.text


def _cookie(age: int = 3600) -> dict:
    return {"Cookie": f"ws_session={make_cookie(age=age)}"}


def _path(url: str) -> str:
    u = urlparse(url)
    return u.path + ("?" + u.query if u.query else "")


def _form(resp) -> tuple[str, dict[str, str]]:
    """자동 POST 화면에서 action 과 hidden 필드를 추출한다."""
    assert resp.status_code == 200, resp.text
    body = resp.text
    action = html.unescape(re.search(r'<form[^>]*action="([^"]+)"', body).group(1))
    fields = {
        html.unescape(m.group(1)): html.unescape(m.group(2))
        for m in re.finditer(r'<input type="hidden" name="([^"]+)" value="([^"]*)">', body)
    }
    return action, fields


def _ava(authn_resp) -> dict:
    return {k: v for k, v in authn_resp.get_identity().items()}


# ── 메타데이터 ──────────────────────────────────────────


def test_metadata_contains_signing_cert(idp_metadata):
    from app.config import settings
    from app.saml_keys import cert_body

    root = ET.fromstring(idp_metadata.split("\n", 1)[1] if idp_metadata.startswith("<?xml") else idp_metadata)
    assert root.get("entityID") == IDP_ENTITY
    idp = root.find("md:IDPSSODescriptor", MD_NS)
    assert idp is not None
    certs = [c.text.strip() for c in idp.findall(".//ds:X509Certificate", MD_NS)]
    expected = cert_body(f"{settings.sso_data_dir}/saml-idp.crt")
    assert expected in certs
    sso = {(e.get("Binding"), e.get("Location")) for e in idp.findall("md:SingleSignOnService", MD_NS)}
    assert (BINDING_HTTP_REDIRECT, SSO_URL) in sso
    assert (BINDING_HTTP_POST, SSO_URL) in sso
    slo = {(e.get("Binding"), e.get("Location")) for e in idp.findall("md:SingleLogoutService", MD_NS)}
    assert (BINDING_HTTP_REDIRECT, SLO_URL) in slo
    formats = {e.text for e in idp.findall("md:NameIDFormat", MD_NS)}
    assert NAMEID_FORMAT_PERSISTENT in formats


def test_key_file_reused(client):
    from app.config import settings
    from app.saml_keys import ensure_keypair

    import os

    key1, cert1 = ensure_keypair(settings.sso_data_dir, IDP_BASE)
    before = cert1.read_bytes()
    key2, cert2 = ensure_keypair(settings.sso_data_dir, IDP_BASE)
    assert cert2.read_bytes() == before
    if os.name != "nt":
        assert (os.stat(key2).st_mode & 0o777) == 0o600


# ── SP 개시 로그인 ──────────────────────────────────────


def test_redirect_binding_full_flow(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    reqid, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, relay_state="rs-<1>", binding=BINDING_HTTP_REDIRECT)
    loc = dict(info["headers"])["Location"]
    r = client.get(_path(loc), headers=_cookie())
    action, fields = _form(r)
    assert action == "https://sp-a.example.test/acs"
    assert fields["RelayState"] == "rs-<1>"
    # 사용자 입력이 이스케이프 없이 반영되지 않는다
    assert "rs-<1>" not in r.text
    assert "SP <A>" not in r.text
    csp = r.headers["content-security-policy"]
    assert "script-src 'nonce-" in csp and "frame-ancestors 'none'" in csp

    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp is not None
    assert resp.in_response_to == reqid
    assert resp.response.destination == "https://sp-a.example.test/acs"
    assertion = resp.assertion
    assert assertion.signature is not None
    assert resp.response.signature is not None
    audiences = [a.text for c in assertion.conditions.audience_restriction for a in c.audience]
    assert audiences == [SP_A]
    assert resp.name_id.format == NAMEID_FORMAT_PERSISTENT
    from app.saml_router import persistent_name_id

    assert resp.name_id.text == persistent_name_id(USER.id, SP_A)
    stmt = assertion.authn_statement[0]
    assert stmt.session_index
    assert stmt.authn_context.authn_context_class_ref.text.endswith("PasswordProtectedTransport")
    ava = _ava(resp)
    assert ava["uid"] == ["alice"]
    assert ava["mail"] == ["alice@example.test"]
    assert ava["displayName"] == ["Alice <Kim>"]
    # 관리자 표식이 맨 앞이며, 실제 "Admin" 그룹은 제외된다
    assert ava["groups"] == ["admin", "staff", "운영팀"]
    # Basic 이름 형식 + FriendlyName
    attrs = assertion.attribute_statement[0].attribute
    uid = next(a for a in attrs if a.name == "uid")
    assert uid.name_format == "urn:oasis:names:tc:SAML:2.0:attrname-format:basic"
    assert uid.friendly_name == "uid"


def test_post_binding_flow(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    reqid, req = sp.create_authn_request(SSO_URL, binding=BINDING_HTTP_POST)
    saml_req = base64.b64encode(str(req).encode()).decode()
    r = client.post("/sso/saml/sso", data={"SAMLRequest": saml_req, "RelayState": "post-rs"}, headers=_cookie())
    action, fields = _form(r)
    assert fields["RelayState"] == "post-rs"
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.in_response_to == reqid
    assert _ava(resp)["uid"] == ["alice"]


def test_email_name_id(client, idp_metadata):
    sp = sp_client(SP_B, metadata_xml=idp_metadata)
    reqid, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT)
    r = client.get(_path(dict(info["headers"])["Location"]), headers=_cookie())
    _, fields = _form(r)
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.name_id.text == "alice@example.test"


def test_unknown_sp_rejected(client, idp_metadata):
    sp = sp_client("https://unknown.example.test/metadata", metadata_xml=idp_metadata)
    _, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT)
    r = client.get(_path(dict(info["headers"])["Location"]), headers=_cookie())
    assert r.status_code == 400
    assert "location" not in r.headers


def test_acs_mismatch_rejected(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    _, req = sp.create_authn_request(
        SSO_URL, binding=BINDING_HTTP_POST, assertion_consumer_service_url="https://evil.example.test/acs"
    )
    r = client.post(
        "/sso/saml/sso", data={"SAMLRequest": base64.b64encode(str(req).encode()).decode()}, headers=_cookie()
    )
    assert r.status_code == 400
    assert "evil.example.test" not in r.text


def test_unauthenticated_redirects_to_login_and_continue_resumes(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    reqid, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, relay_state="later", binding=BINDING_HTTP_REDIRECT)
    r = client.get(_path(dict(info["headers"])["Location"]))
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/login?redirect=")
    target = parse_qs(urlparse(loc).query)["redirect"][0]
    assert target.startswith("/sso/saml/continue?p=")

    # 로그인 전 재개 → 다시 로그인 화면으로
    r2 = client.get(target)
    assert r2.status_code == 302 and r2.headers["location"].startswith("/login?redirect=")

    r3 = client.get(target, headers=_cookie())
    _, fields = _form(r3)
    assert fields["RelayState"] == "later"
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.in_response_to == reqid


def test_continue_rejects_tampered_token(client):
    r = client.get("/sso/saml/continue?p=abc.def.ghi", headers=_cookie())
    assert r.status_code == 400


def test_revoked_cookie_treated_as_unauthenticated(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    _, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT)
    r = client.get(
        _path(dict(info["headers"])["Location"]), headers={"Cookie": f"ws_session={make_cookie(tv=1)}"}
    )
    assert r.status_code == 302 and r.headers["location"].startswith("/login?")


# ── 서명된 요청 필수 SP ─────────────────────────────────


def test_signed_required_rejects_unsigned_redirect(client, idp_metadata):
    sp = sp_client(SP_SIGNED, sign_requests=False, metadata_xml=idp_metadata)
    _, info = sp.prepare_for_authenticate(entityid=IDP_ENTITY, binding=BINDING_HTTP_REDIRECT, sign=False)
    r = client.get(_path(dict(info["headers"])["Location"]), headers=_cookie())
    assert r.status_code == 400


def test_signed_required_accepts_signed_redirect(client, idp_metadata):
    sp = sp_client(SP_SIGNED, sign_requests=True, metadata_xml=idp_metadata)
    reqid, info = sp.prepare_for_authenticate(
        entityid=IDP_ENTITY, relay_state="signed-rs", binding=BINDING_HTTP_REDIRECT, sign=True, sigalg=SIG_RSA_SHA256
    )
    loc = dict(info["headers"])["Location"]
    assert "Signature=" in loc
    r = client.get(_path(loc), headers=_cookie())
    _, fields = _form(r)
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.name_id.text == "alice"


def test_signed_required_rejects_tampered_redirect(client, idp_metadata):
    sp = sp_client(SP_SIGNED, sign_requests=True, metadata_xml=idp_metadata)
    _, info = sp.prepare_for_authenticate(
        entityid=IDP_ENTITY, relay_state="orig", binding=BINDING_HTTP_REDIRECT, sign=True, sigalg=SIG_RSA_SHA256
    )
    loc = dict(info["headers"])["Location"].replace("RelayState=orig", "RelayState=evil")
    r = client.get(_path(loc), headers=_cookie())
    assert r.status_code == 400


def test_signed_required_post(client, idp_metadata):
    sp = sp_client(SP_SIGNED, sign_requests=True, metadata_xml=idp_metadata)
    _, unsigned = sp.create_authn_request(SSO_URL, binding=BINDING_HTTP_POST, sign=False)
    r = client.post(
        "/sso/saml/sso", data={"SAMLRequest": base64.b64encode(str(unsigned).encode()).decode()}, headers=_cookie()
    )
    assert r.status_code == 400

    reqid, signed = sp.create_authn_request(SSO_URL, binding=BINDING_HTTP_POST, sign=True, sign_alg=SIG_RSA_SHA256)
    r = client.post(
        "/sso/saml/sso", data={"SAMLRequest": base64.b64encode(str(signed).encode()).decode()}, headers=_cookie()
    )
    _, fields = _form(r)
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.in_response_to == reqid


# ── IdP 개시 ────────────────────────────────────────────


def test_idp_initiated_allowed(client, idp_metadata):
    from urllib.parse import quote

    r = client.get(f"/sso/saml/sso?sp={quote(SP_A, safe='')}&RelayState=home", headers=_cookie())
    _, fields = _form(r)
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST)
    assert resp.in_response_to is None
    assert _ava(resp)["uid"] == ["alice"]


def test_idp_initiated_refused(client):
    from urllib.parse import quote

    r = client.get(f"/sso/saml/sso?sp={quote(SP_B, safe='')}", headers=_cookie())
    assert r.status_code == 400
    r = client.get("/sso/saml/sso?sp=https%3A%2F%2Fnope.example.test", headers=_cookie())
    assert r.status_code == 400


# ── ForceAuthn ──────────────────────────────────────────


def test_force_authn(client, idp_metadata, monkeypatch):
    import time as _time

    import app.saml_router as saml_router

    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    reqid, req = sp.create_authn_request(SSO_URL, binding=BINDING_HTTP_POST, force_authn="true")
    # 재인증 요청 시각을 60초 전으로 지정한다(itsdangerous 는 미래 시각으로 서명된 쿠키를 거부하므로 기준 시각을 앞당긴다).
    real_time = _time.time
    with monkeypatch.context() as m:
        m.setattr(saml_router.time, "time", lambda: real_time() - 60)
        r = client.post(
            "/sso/saml/sso", data={"SAMLRequest": base64.b64encode(str(req).encode()).decode()}, headers=_cookie()
        )
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("/login?force=1&redirect=")
    target = parse_qs(urlparse(loc).query)["redirect"][0]

    # 재인증 이전 쿠키(1시간 전 서명) → 다시 강제 로그인
    r2 = client.get(target, headers=_cookie(age=3600))
    assert r2.status_code == 302 and r2.headers["location"].startswith("/login?force=1&")

    # 재인증 이후 쿠키(요청 이후 서명)
    r3 = client.get(target, headers=_cookie(age=0))
    _, fields = _form(r3)
    resp = sp.parse_authn_request_response(fields["SAMLResponse"], BINDING_HTTP_POST, outstanding={reqid: "/"})
    assert resp.in_response_to == reqid


# ── SLO ─────────────────────────────────────────────────


def _logout_request(sp):
    nid = NameID(format=NAMEID_FORMAT_PERSISTENT, text="whatever")
    return sp.create_logout_request(SLO_URL, IDP_ENTITY, name_id=nid, sign=False)


def test_slo_redirect_round_trip(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    _, req = _logout_request(sp)
    info = sp.apply_binding(BINDING_HTTP_REDIRECT, str(req), SLO_URL, "slo-rs", sign=True, sigalg=SIG_RSA_SHA256)
    r = client.get(_path(dict(info["headers"])["Location"]))
    assert r.status_code == 302
    loc = r.headers["location"]
    assert loc.startswith("https://sp-a.example.test/slo?")
    q = parse_qs(urlparse(loc).query)
    assert q["RelayState"] == ["slo-rs"]
    assert "Signature" in q and "SigAlg" in q
    resp = sp.parse_logout_request_response(q["SAMLResponse"][0], BINDING_HTTP_REDIRECT)
    assert resp is not None
    assert resp.response.in_response_to == req.id
    assert resp.response.status.status_code.value == STATUS_SUCCESS
    assert resp.response.status.status_code.status_code.value == STATUS_PARTIAL_LOGOUT


def test_slo_redirect_unsigned_rejected_when_cert(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    _, req = _logout_request(sp)
    info = sp.apply_binding(BINDING_HTTP_REDIRECT, str(req), SLO_URL, "", sign=False)
    r = client.get(_path(dict(info["headers"])["Location"]))
    assert r.status_code == 400


def test_slo_post_round_trip(client, idp_metadata):
    sp = sp_client(SP_A, metadata_xml=idp_metadata)
    nid = NameID(format=NAMEID_FORMAT_PERSISTENT, text="whatever")
    req_id, signed_xml = sp.create_logout_request(
        SLO_URL, IDP_ENTITY, name_id=nid, sign=True, sign_alg=SIG_RSA_SHA256
    )
    r = client.post("/sso/saml/slo", data={"SAMLRequest": base64.b64encode(str(signed_xml).encode()).decode()})
    action, fields = _form(r)
    assert action == "https://sp-a.example.test/slo"
    resp = sp.parse_logout_request_response(fields["SAMLResponse"], BINDING_HTTP_POST)
    assert resp.response.in_response_to == req_id
    assert resp.response.signature is not None


def test_slo_without_slo_url_rejected(client, idp_metadata):
    sp = sp_client(SP_B, metadata_xml=idp_metadata)
    _, req = _logout_request(sp)
    info = sp.apply_binding(BINDING_HTTP_REDIRECT, str(req), SLO_URL, "", sign=False)
    r = client.get(_path(dict(info["headers"])["Location"]))
    assert r.status_code == 400


# ── 등록부 검증 ─────────────────────────────────────────


def test_sp_registry_validation():
    from app.saml_sps import SpConfigError, load_sps

    with pytest.raises(SpConfigError):
        load_sps('{"x": {"acs_url": "http://sp.example.test/acs"}}')
    with pytest.raises(SpConfigError):
        load_sps('{"x": {"acs_url": "https://sp.example.test/acs", "want_authn_requests_signed": true}}')
    with pytest.raises(SpConfigError):
        load_sps('{"x": {"acs_url": "https://sp.example.test/acs", "acs_binding": "HTTP-Redirect"}}')
    ok = load_sps('{"x": {"acs_url": "http://localhost:8080/acs"}}')
    assert ok["x"].name_id_format == NAMEID_FORMAT_PERSISTENT
    assert ok["x"].allow_idp_initiated is False
