"""ws-ldap 디렉터리·페이지 검색 시험(DB 불필요 — 조회 함수를 가짜로 대체한다).

실행(운영 이미지에는 시험 코드를 포함하지 않는다):
  docker run --rm -v $PWD/ldap:/src -w /src --entrypoint sh <ldap 이미지> -c \
    "pip install -q pytest && python -m pytest -q -p no:cacheprovider tests"
"""
from __future__ import annotations

import pytest
from ldaptor.protocols import pureber, pureldap
from twisted.internet.testing import StringTransport

from app import directory, server
from app.config import settings

USERS = [
    {"id": "11111111-1111-1111-1111-111111111111", "username": f"user{i:02d}",
     "display_name": "김하나" if i == 0 else f"User {i}", "email": f"user{i:02d}@example.com", "is_admin": False}
    for i in range(5)
]
GROUPS = [
    {"id": "22222222-2222-2222-2222-222222222222", "name": "lab-users", "description": "",
     "members": ["user00", "user01"]},
]


@pytest.fixture(autouse=True)
def fake_db(monkeypatch):
    monkeypatch.setattr(directory, "_fetch_users", lambda: [dict(u) for u in USERS])
    monkeypatch.setattr(directory, "_fetch_groups", lambda: [dict(g) for g in GROUPS])
    directory.invalidate()
    yield
    directory.invalidate()


def _decoder():
    return pureldap.LDAPBERDecoderContext_TopLevel(
        inherit=pureldap.LDAPBERDecoderContext_LDAPMessage(
            fallback=pureldap.LDAPBERDecoderContext(fallback=pureber.BERDecoderContext()),
            inherit=pureldap.LDAPBERDecoderContext(fallback=pureber.BERDecoderContext()),
        )
    )


def _proto():
    proto = server.WorkspaceLDAPFactory().buildProtocol(None)
    proto.makeConnection(StringTransport())
    proto.boundUser = "svc"
    return proto


def _search(proto, controls=None, mid=2, base=None, flt=None):
    req = pureldap.LDAPSearchRequest(
        baseObject=(base or settings.ldap_base_dn).encode(),
        scope=pureldap.LDAP_SCOPE_wholeSubtree,
        filter=flt or pureldap.LDAPFilter_equalityMatch(
            attributeDesc=pureldap.LDAPAttributeDescription("objectClass"),
            assertionValue=pureldap.LDAPAssertionValue("inetOrgPerson"),
        ),
        attributes=[],
    )
    proto.transport.clear()
    proto.dataReceived(pureldap.LDAPMessage(req, controls=controls, id=mid).toWire())
    data = proto.transport.value()
    msgs = []
    while data:
        m, used = pureber.berDecodeObject(_decoder(), data)
        msgs.append(m)
        data = data[used:]
    return msgs


def _s(v) -> str:
    v = getattr(v, "value", v)
    return v.decode() if isinstance(v, bytes) else str(v)


def _attrs(entry_msg) -> dict:
    return {_s(k): [_s(v) for v in vs] for k, vs in entry_msg.value.attributes}


def test_user_entry_has_directory_sync_attributes():
    msgs = _search(_proto())
    entries = [m for m in msgs if isinstance(m.value, pureldap.LDAPSearchResultEntry)]
    assert len(entries) == 5
    a = {(_attrs(e)["uid"][0]): _attrs(e) for e in entries}
    u0 = a["user00"]
    assert "organizationalPerson" in u0["objectClass"]
    assert u0["entryUUID"] == [USERS[0]["id"]]
    assert u0["entryDN"] == [f"uid=user00,{settings.users_dn}"]
    assert u0["memberOf"] == [f"cn=lab-users,{settings.groups_dn}"]
    assert u0["givenName"] == ["하나"]
    assert u0["mail"] == ["user00@example.com"]
    assert "memberOf" not in a["user03"]
    assert a["user01"]["givenName"] == ["User"]


def test_group_entry_has_entry_uuid_and_dn():
    flt = pureldap.LDAPFilter_equalityMatch(
        attributeDesc=pureldap.LDAPAttributeDescription("objectClass"),
        assertionValue=pureldap.LDAPAssertionValue("groupOfNames"),
    )
    msgs = _search(_proto(), flt=flt)
    entries = [m for m in msgs if isinstance(m.value, pureldap.LDAPSearchResultEntry)]
    assert len(entries) == 1
    g = _attrs(entries[0])
    assert g["entryUUID"] == [GROUPS[0]["id"]]
    assert g["entryDN"] == [f"cn=lab-users,{settings.groups_dn}"]
    assert len(g["member"]) == 2


def _done_cookie(msgs):
    done = msgs[-1]
    assert isinstance(done.value, pureldap.LDAPSearchResultDone)
    assert done.value.resultCode == 0
    ctl = [c for c in (done.controls or []) if (c[0] if isinstance(c[0], bytes) else c[0].encode()) == server.PAGED_RESULTS_OID]
    assert ctl, "페이지 컨트롤 응답이 없다"
    size, cookie = server.decode_paged_value(ctl[0][2])
    return size, cookie


def test_paged_search_walks_all_pages_with_critical_control():
    proto = _proto()
    seen, cookie, rounds = [], b"", 0
    while True:
        rounds += 1
        msgs = _search(proto, controls=[(server.PAGED_RESULTS_OID, True, server.encode_paged_value(2, cookie))],
                       mid=10 + rounds)
        seen += [_attrs(m)["uid"][0] for m in msgs if isinstance(m.value, pureldap.LDAPSearchResultEntry)]
        total, cookie = _done_cookie(msgs)
        assert total == 5
        if not cookie:
            break
        assert rounds < 10
    assert rounds == 3
    assert seen == [u["username"] for u in USERS]


def test_paged_search_size_zero_abandons():
    msgs = _search(_proto(), controls=[(server.PAGED_RESULTS_OID, True, server.encode_paged_value(0, b""))])
    assert not [m for m in msgs if isinstance(m.value, pureldap.LDAPSearchResultEntry)]
    _, cookie = _done_cookie(msgs)
    assert cookie == b""


def test_unknown_critical_control_still_rejected():
    msgs = _search(_proto(), controls=[(b"1.2.3.4.5", True, None)])
    done = msgs[-1]
    assert isinstance(done.value, pureldap.LDAPSearchResultDone)
    assert done.value.resultCode == 12  # unavailableCriticalExtension


def test_root_dse_advertises_paged_control():
    proto = _proto()
    req = pureldap.LDAPSearchRequest(baseObject=b"", scope=pureldap.LDAP_SCOPE_baseObject,
                                     filter=pureldap.LDAPFilter_present("objectClass"), attributes=[b"supportedControl"])
    proto.transport.clear()
    proto.dataReceived(pureldap.LDAPMessage(req, id=3).toWire())
    m, _ = pureber.berDecodeObject(_decoder(), proto.transport.value())
    assert server.PAGED_RESULTS_OID.decode() in _attrs(m)["supportedControl"]


def test_default_group_contains_every_user(monkeypatch):
    """전체 사용자 그룹을 지정하면 그룹에 속하지 않은 사용자도 구성원이 되고 memberOf 에 포함된다."""
    monkeypatch.setattr(directory.settings, "ldap_default_group", "all-users")
    directory._cache["root"] = None
    directory._cache["at"] = 0.0
    idx = directory.get_tree()
    users = {u["username"] for u in USERS}
    g = idx[directory.dn_key(directory.group_dn("all-users"))]
    assert set(g.attrs["memberUid"]) == users
    assert g.attrs["gidNumber"] == ["10000"]
    for u in USERS:
        e = idx[directory.dn_key(directory.user_dn(u["username"]))]
        assert directory.group_dn("all-users") in e.attrs["memberOf"]
    directory._cache["root"] = None


def test_default_group_is_off_unless_configured():
    """설정하지 않은 설치에서는 그룹이 추가되지 않는다. 이름이 같은 실제 그룹이 있으면 그 그룹을 사용한다."""
    from app.config import Settings

    assert Settings.model_fields["ldap_default_group"].default == ""
    names = [e.attrs["cn"] for e in directory.build_tree().values() if "groupOfNames" in e.attrs["objectClass"]]
    assert names == [["lab-users"]]


def test_default_group_does_not_replace_a_real_group(monkeypatch):
    monkeypatch.setattr(settings, "ldap_default_group", "LAB-users")
    groups = [e for e in directory.build_tree().values() if "groupOfNames" in e.attrs["objectClass"]]
    assert len(groups) == 1 and groups[0].attrs["memberUid"] == ["user00", "user01"]


@pytest.mark.parametrize("name", [
    "개발, 운영", " 앞 공백", "뒤 공백 ", "#해시", 'a"b<c>d;e=f+g', "back\\slash", "a/b", "이모지 🙂", "줄\n바꿈", "=", "A" * 255,
])
def test_group_name_with_special_characters_does_not_break_the_directory(monkeypatch, name):
    """이름에 특수 문자가 있는 그룹 하나 때문에 전체 디렉터리의 구성이 실패하지 않아야 한다."""
    monkeypatch.setattr(directory, "_fetch_groups", lambda: [dict(GROUPS[0], name=name)])
    msgs = _search(_proto())
    users = [_attrs(m) for m in msgs if isinstance(m.value, pureldap.LDAPSearchResultEntry)]
    assert len(users) == 5
    msgs = _search(_proto(), base=users[0]["memberOf"][0], flt=pureldap.LDAPFilter_present("objectClass"))
    assert _attrs(msgs[0])["cn"] == [name]
