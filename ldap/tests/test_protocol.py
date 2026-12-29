"""DB·서버 접속 없이 실제 BER 요청과 응답을 왕복한다."""

import logging

import pytest
from ldaptor import ldapfilter, schema
from ldaptor.protocols import pureber as ber, pureldap as ldap
from twisted.internet import defer, task
from twisted.internet.testing import StringTransport

from app import directory, server
from app.config import settings
from app.controls import PAGED_RESULTS_OID, SORT_REQUEST_OID, SORT_RESPONSE_OID
from app.search import STARTTLS_OID, WHOAMI_OID

BASE = "dc=example,dc=com"
USERS = "ou=users," + BASE
ALICE = "uid=alice," + USERS
GROUP = r"cn=Dev\, Ops\+QA,ou=groups," + BASE
SCHEMA = "cn=Subschema"
PASSWORD_MODIFY = b"1.3.6.1.4.1.4203.1.11.1"


@pytest.fixture
def proto(monkeypatch):
    monkeypatch.setattr(settings, "domain", "example.com")
    monkeypatch.setattr(settings, "ldap_base_dn", BASE)
    monkeypatch.setattr(settings, "ldap_allow_anonymous_search", False)
    monkeypatch.setattr(settings, "ldap_service_user", "sync")
    monkeypatch.setattr(settings, "ldap_service_password", "test-only")
    monkeypatch.setattr(directory, "_fetch_users", lambda: [
        dict(id=f"00000000-0000-0000-0000-{i:012d}", username=uid, display_name=name, email=mail)
        for i, (uid, name, mail) in enumerate([
            ("alice", "Zulu", "alice@example.com"), ("bob", "Alpha", ""),
            ("carol", "alpha", "carol@example.com"), ("dave", "Mike", ""),
        ])
    ])
    monkeypatch.setattr(directory, "_fetch_groups", lambda: [
        dict(id="12345678-1234-1234-1234-123456789abc", name="Dev, Ops+QA",
             description="", members=["alice", "bob"]),
    ])
    directory.invalidate()
    server._ok_cache.clear()
    p = server.WorkspaceLDAPFactory().buildProtocol(None)
    p.makeConnection(StringTransport())
    p.boundUser = "alice"
    yield p
    directory.invalidate()
    server._ok_cache.clear()


def decode(data):
    messages = []
    while data:
        msg, used = ber.berDecodeObject(server.WorkspaceLDAPServer.berdecoder, data)
        messages.append(msg)
        data = data[used:]
    return messages


def send(p, op, controls=None, mid=17):
    p.transport.clear()
    p.dataReceived(ldap.LDAPMessage(op, controls=controls, id=mid).toWire())
    messages = decode(p.transport.value())
    assert all(msg.id == mid for msg in messages)
    return messages


def search(p, base="", scope=0, attrs=(), flt="(objectclass=*)", controls=None, **kwargs):
    if isinstance(flt, str):
        flt = ldapfilter.parseFilter(flt)
    request = ldap.LDAPSearchRequest(baseObject=base, scope=scope, filter=flt,
                                     attributes=list(attrs), **kwargs)
    msgs = send(p, request, controls)
    assert isinstance(msgs[-1].value, ldap.LDAPSearchResultDone)
    return msgs


def attrs(msg):
    return {k.decode(): [v.decode() for v in vs] for k, vs in msg.value.attributes}


def success(msgs):
    assert msgs[-1].value.resultCode == 0
    assert msgs[-1].value.matchedDN == msgs[-1].value.errorMessage == b""
    return [attrs(m) for m in msgs[:-1]]


def assertion(name, value, cls=ldap.LDAPFilter_equalityMatch):
    return cls(attributeDesc=ldap.LDAPAttributeDescription(name),
               assertionValue=ldap.LDAPAssertionValue(value))


@pytest.mark.parametrize("name", ["uid=alice", "alice", "alice@EXAMPLE.com", ALICE])
def test_appliance_sequence(proto, monkeypatch, name, caplog):
    monkeypatch.setattr(server, "_verify_credentials", lambda u, p, ip: {"ok": u == "alice"})
    caplog.set_level(logging.DEBUG, logger="ws-ldap")
    assert send(proto, ldap.LDAPBindRequest(dn=name, auth=b"test-only"))[0].value.resultCode == 0
    msgs = search(proto, attrs=["supportedControl"])
    assert len(msgs) == 2 and msgs[0].value.objectName == b""
    assert success(msgs) == [{"supportedControl": [PAGED_RESULTS_OID.decode(), SORT_REQUEST_OID.decode()]}]
    assert all(m.controls is None for m in msgs)
    assert send(proto, ldap.LDAPUnbindRequest()) == []
    assert proto.transport.disconnecting
    lines = [r for r in caplog.records if "search:" in r.message]
    assert len(lines) == 1 and lines[0].levelno == logging.DEBUG
    assert "test-only" not in caplog.text


@pytest.mark.parametrize("selection,expected", [
    ([], {"objectClass"}), (["*"], {"objectClass"}), (["1.1"], set()),
    (["1.1", "SuPPORtedCONTROL"], {"supportedControl"}),
    (["*", "namingContexts"], {"objectClass", "namingContexts"}),
    (["1.3.6.1.4.1.1466.101.120.13"], {"supportedControl"}),
])
def test_root_selection(proto, selection, expected):
    entry, = success(search(proto, attrs=selection))
    assert set(entry) == expected


def test_root_capabilities(proto):
    operational, = success(search(proto, attrs=["+"]))
    assert "objectClass" not in operational
    assert operational["namingContexts"] == operational["defaultNamingContext"] == [BASE]
    assert operational["supportedLDAPVersion"] == ["3"]
    assert operational["supportedExtension"] == [WHOAMI_OID.decode()]
    assert operational["supportedFeatures"] == ["1.3.6.1.4.1.4203.1.5.1"]
    assert "supportedSASLMechanisms" not in operational
    assert operational["subschemaSubentry"] == [SCHEMA]
    assert success(search(proto, flt="(objectclass=person)")) == []
    all_attrs, = success(search(proto, attrs=["*", "+"], flt="(OBJECTCLASS=top)"))
    assert all_attrs == {**operational, "objectClass": ["top", "OpenLDAProotDSE"]}


def test_subschema(proto):
    entry, = success(search(proto, "CN=subSCHEMA", attrs=["*", "+"], flt="(objectClass=subschema)"))
    assert "subschema" in entry["objectClass"]
    assert entry["cn"] == ["Subschema"] and entry["structuralObjectClass"] == ["subentry"]
    classes = entry["objectClasses"]
    for item in ["inetOrgPerson", "posixAccount", "posixGroup", "groupOfNames", "organization",
                 "organizationalUnit", "person", "dcObject", "subschema"]:
        assert any(f"'{item}'" in definition for definition in classes)
    defs = entry["attributeTypes"]
    for rows, parser in [(classes, schema.ObjectClassDescription), (defs, schema.AttributeTypeDescription)]:
        assert len({parser(row.encode()).oid for row in rows}) == len(rows)
    for name in ["uid", "cn", "sn", "givenName", "displayName", "employeeNumber", "description",
                 "dc", "o", "ou", "member", "memberOf", "memberUid", "mail", "uidNumber", "gidNumber",
                 "loginShell", "homeDirectory", "entryUUID", "entryDN", "structuralObjectClass",
                 "subschemaSubentry", "hasSubordinates", "objectClass"]:
        assert sum(f"'{name}'" in d for d in defs) == 1
    assert any(d.startswith("( 1.3.6.1.1.16.4 ") and "UUIDMatch" in d for d in defs)
    assert any("'memberOf'" in d and "distinguishedNameMatch" in d for d in defs)
    assert any("'memberUid'" in d and "caseExactIA5Match" in d for d in defs)
    assert set(success(search(proto, SCHEMA))[0]) == {"objectClass", "cn"}


@pytest.mark.parametrize("dn,structural,has_children", [
    (BASE, "organization", "TRUE"), (USERS, "organizationalUnit", "TRUE"),
    (ALICE, "inetOrgPerson", "FALSE"), (GROUP, "groupOfNames", "FALSE"),
])
def test_operational(proto, dn, structural, has_children):
    entry, = success(search(proto, dn, attrs=["+"]))
    assert entry["entryDN"] == [dn]
    assert entry["entryUUID"] == success(search(proto, dn, attrs=["entryUUID"]))[0]["entryUUID"]
    assert entry["structuralObjectClass"] == [structural]
    assert entry["hasSubordinates"] == [has_children]
    assert entry["subschemaSubentry"] == [SCHEMA]
    assert not {"createTimestamp", "modifyTimestamp", "objectClass"} & entry.keys()
    ordinary, = success(search(proto, dn))
    # 기존 클라이언트 호환 예외(search.DEFAULT_RETURNED_OPERATIONAL)만 겹친다
    from app.search import DEFAULT_RETURNED_OPERATIONAL
    assert ordinary.keys() & entry.keys() <= DEFAULT_RETURNED_OPERATIONAL
    assert ordinary == success(search(proto, dn, attrs=["*"]))[0]
    if dn == ALICE:
        assert entry["memberOf"] == [GROUP]
    if dn == GROUP:
        assert ordinary["memberUid"] == ["alice", "bob"] and ALICE in ordinary["member"]
    if dn == BASE:
        assert ordinary["dc"] == ["example"]


def test_scope_selection_and_types_only(proto):
    assert len(success(search(proto, BASE, 1))) == 2
    assert len(success(search(proto, BASE, 2))) == 8
    assert success(search(proto, ALICE, 1)) == []
    assert success(search(proto, ALICE, attrs=["1.1"])) == [{}]
    assert success(search(proto, ALICE, attrs=["CN", "userID", "entrydn"], typesOnly=True)) == [
        {"cn": [], "uid": [], "entryDN": []}]


@pytest.mark.parametrize("flt", [
    "(&(objectclass=INETORGPERSON)(UID=aLIcE))", "(|(mail=ALICE@EXAMPLE.COM)(uid=missing))",
    "(&(CN=z*L*u)(!(uid=BOB)))", assertion("2.5.4.3", "ZULU"), "(commonName=Zulu)",
    "(uid:caseIgnoreMatch:=ALICE)", "(&(uid=alice)(gidNumber>=10000))",
])
def test_filter_matching(proto, flt):
    assert success(search(proto, USERS.upper(), 2, ["uid"], flt)) == [{"uid": ["alice"]}]


def test_dn_and_exact_matching(proto):
    member_of = assertion("MEMBEROF", r"CN=DEV\2C OPS\2BQA, OU=Groups, DC=example,DC=com")
    assert success(search(proto, USERS, 1, ["uid"], member_of)) == [{"uid": ["alice"]}, {"uid": ["bob"]}]
    assert success(search(proto, GROUP, flt=assertion("member", ALICE.upper())))
    assert success(search(proto, GROUP, flt="(memberUid=ALICE)")) == []
    assert success(search(proto, ALICE, flt="(!(unknown=x))")) == []
    assert success(search(proto, ALICE, flt="(homeDirectory=/HOME/alice)")) == []


@pytest.mark.parametrize("base,code,matched", [
    ("uid=missing," + USERS.upper(), 32, USERS), ("cn=x,ou=missing," + BASE, 32, BASE),
    ("dc=other", 32, ""), ("not-a-dn", 34, ""),
])
def test_missing_base(proto, base, code, matched):
    msg, = search(proto, base)
    assert msg.value.resultCode == code and msg.value.errorMessage
    assert msg.value.matchedDN == matched.encode()


def test_size_limit(proto):
    msgs = search(proto, USERS, 1, sizeLimit=2)
    assert len(msgs) == 3 and msgs[-1].value.resultCode == 4 and msgs[-1].value.errorMessage
    assert len(success(search(proto, USERS, 1, sizeLimit=4))) == 4


def test_time_limit_covers_database(proto, monkeypatch):
    clock = task.Clock()
    monkeypatch.setattr(server, "reactor", clock)
    pending = defer.Deferred()
    monkeypatch.setattr(server.threads, "deferToThread", lambda *a: pending)
    assert send(proto, ldap.LDAPSearchRequest(baseObject=BASE, timeLimit=2)) == []
    clock.advance(2)
    msg, = decode(proto.transport.value())
    assert msg.id == 17 and msg.value.resultCode == 3 and msg.value.errorMessage
    assert not proto._reads


def test_abandon_during_search(proto, monkeypatch):
    pending = defer.Deferred()
    monkeypatch.setattr(server.threads, "deferToThread", lambda *a: pending)
    assert send(proto, ldap.LDAPSearchRequest(baseObject=BASE), mid=12) == []
    assert send(proto, ldap.LDAPAbandonRequest(id=12)) == []
    assert pending.called and not proto._reads
    pending.callback(None)
    assert proto.transport.value() == b""
    assert send(proto, ldap.LDAPAbandonRequest(id=12)) == []


def test_abandon_during_transmission(proto, monkeypatch):
    clock = task.Clock()
    monkeypatch.setattr(server, "reactor", clock)
    monkeypatch.setattr(directory, "_fetch_users", lambda: [
        dict(id=f"00000000-0000-0000-0000-{i:012d}", username=f"user{i}", display_name=str(i), email="")
        for i in range(100)
    ])
    req = ldap.LDAPSearchRequest(baseObject=USERS, scope=1, attributes=[b"uid"])
    entries = send(proto, req, mid=11)
    assert 0 < len(entries) < 100
    assert all(isinstance(m.value, ldap.LDAPSearchResultEntry) for m in entries)
    assert send(proto, ldap.LDAPAbandonRequest(id=11)) == []
    clock.advance(0)
    assert not proto.transport.value() and not proto._reads


@pytest.mark.parametrize("dn,name,value,code", [
    (ALICE, "UID", "ALICE", 6), (ALICE, "uid", "bob", 5), (GROUP, "member", ALICE.upper(), 6),
    (GROUP, "memberUid", "ALICE", 5), (GROUP, "mail", "x", 16), (ALICE, "unknown", "x", 17),
    ("uid=missing," + USERS, "uid", "x", 32), ("", "objectClass", "top", 6),
])
def test_compare(proto, dn, name, value, code):
    req = ldap.LDAPCompareRequest(dn, assertion(name, value, ldap.LDAPAttributeValueAssertion))
    msg, = send(proto, req)
    assert isinstance(msg.value, ldap.LDAPCompareResponse)
    assert msg.value.resultCode == code
    assert msg.value.matchedDN == (USERS.encode() if code == 32 else b"")
    assert bool(msg.value.errorMessage) == (code not in (5, 6))



@pytest.mark.parametrize("op,response", [
    (ldap.LDAPAddRequest(entry=ALICE, attributes=[]), ldap.LDAPAddResponse),
    (ldap.LDAPModifyRequest(object=ALICE, modification=[]), ldap.LDAPModifyResponse),
    (ldap.LDAPDelRequest(entry=ALICE), ldap.LDAPDelResponse),
    (ldap.LDAPModifyDNRequest(ALICE, "uid=new", True), ldap.LDAPModifyDNResponse),
    (ldap.LDAPExtendedRequest(PASSWORD_MODIFY), ldap.LDAPExtendedResponse),
])
def test_read_only(proto, op, response):
    msg, = send(proto, op)
    assert isinstance(msg.value, response)
    assert msg.value.resultCode == 53 and msg.value.errorMessage
    assert success(search(proto, ALICE, attrs=["uid"])) == [{"uid": ["alice"]}]


def extended(proto, oid, value=None):
    msg, = send(proto, ldap.LDAPExtendedRequest(oid, value))
    assert isinstance(msg.value, ldap.LDAPExtendedResponse)
    return msg.value


def test_anonymous_and_whoami(proto, monkeypatch):
    msg, = send(proto, ldap.LDAPBindRequest(dn=b"", auth=b""))
    assert msg.value.resultCode == 0 and proto.boundUser is None
    identity = extended(proto, WHOAMI_OID)
    assert identity.response == b"" and identity.responseName is None
    # 루트 DSE 는 bind 전에도 조회할 수 있다(RFC 4512 §5.1). 스키마와 사용자·그룹은 조회할 수 없다.
    entry, = success(search(proto, attrs=["namingContexts"]))
    assert entry == {"namingContexts": [BASE]}
    for base, scope in ((SCHEMA, 0), (BASE, 0), (BASE, 2), ("", 1), ("", 2)):
        assert [m.value.resultCode for m in search(proto, base, scope=scope)] == [50]
    ava = assertion("uid", "alice", ldap.LDAPAttributeValueAssertion)
    assert send(proto, ldap.LDAPCompareRequest(ALICE, ava))[0].value.resultCode == 50
    monkeypatch.setattr(settings, "ldap_allow_anonymous_search", True)
    assert success(search(proto, ALICE, attrs=["uid"])) == [{"uid": ["alice"]}]
    assert send(proto, ldap.LDAPCompareRequest(ALICE, ava))[0].value.resultCode == 6


def test_whoami_and_failed_rebind(proto, monkeypatch):
    calls = []
    def verify(name, password, ip):
        calls.append(name)
        return {"ok": password == "test-only"}

    monkeypatch.setattr(server, "_verify_credentials", verify)
    for login in ["alice@example.com", ALICE, "uid=alice", "alice"]:
        assert send(proto, ldap.LDAPBindRequest(dn=login, auth="test-only"))[0].value.resultCode == 0
        who = extended(proto, WHOAMI_OID)
        assert who.response == ("dn:" + ALICE).encode() and who.responseName is None
    assert calls == ["alice"] and server._OK_TTL == 60
    for _ in range(2):
        assert send(proto, ldap.LDAPBindRequest(dn=ALICE, auth="invalid"))[0].value.resultCode == 49
        assert search(proto, ALICE)[0].value.resultCode == 50
    assert calls == ["alice"] * 3
    assert send(proto, ldap.LDAPBindRequest(dn=settings.service_dn, auth="test-only"))[0].value.resultCode == 0
    assert extended(proto, WHOAMI_OID).response == ("dn:cn=sync,ou=services," + BASE).encode()
    assert send(proto, ldap.LDAPBindRequest(dn="sync", auth="invalid"))[0].value.resultCode == 49
    assert extended(proto, WHOAMI_OID).response == b"" and calls == ["alice"] * 3
    assert extended(proto, WHOAMI_OID, b"").resultCode == 2


@pytest.mark.parametrize("req,code", [
    (ldap.LDAPBindRequest(dn="alice", auth=b""), 53),
    (ldap.LDAPBindRequest(dn="sync", auth=b""), 53),
    (ldap.LDAPBindRequest(dn="", auth=b"x"), 49),
    (ldap.LDAPBindRequest(version=2), 2),
    (ldap.LDAPBindRequest(sasl=True, auth=(b"EXTERNAL", b"")), 7),
])
def test_bind_rejections(proto, req, code):
    msg, = send(proto, req)
    assert msg.value.resultCode == code and msg.value.errorMessage and msg.value.matchedDN == b""
    assert proto.boundUser is None


def test_tls_unavailable_and_ldaps(proto):
    assert extended(proto, STARTTLS_OID).resultCode == 52
    ldaps = server.WorkspaceLDAPFactory(implicit_tls=True).buildProtocol(None)
    ldaps.makeConnection(StringTransport())
    ldaps.boundUser = "alice"
    assert extended(ldaps, STARTTLS_OID).resultCode == 1
    assert success(search(ldaps, attrs=["supportedExtension"])) == [{"supportedExtension": [WHOAMI_OID.decode()]}]


def test_start_tls_order_and_state(proto):
    ctx = proto.factory.tls_context = object()
    recorded = []
    proto.transport.startTLS = lambda context: recorded.append((context, proto.transport.value()))
    assert STARTTLS_OID.decode() in success(search(proto, attrs=["+"]))[0]["supportedExtension"]
    assert extended(proto, STARTTLS_OID, b"").resultCode == 2
    assert not recorded
    result = extended(proto, STARTTLS_OID)
    assert result.resultCode == 0 and result.response is None
    assert recorded == [(ctx, proto.transport.value())]
    assert STARTTLS_OID.decode() not in success(search(proto, attrs=["+"]))[0]["supportedExtension"]
    assert extended(proto, STARTTLS_OID).resultCode == 1


def sort_control(*keys, critical=True):
    seq = []
    for name, reverse, rule in keys:
        fields = [ber.BEROctetString(name)]
        if rule:
            fields.append(ber.BEROctetString(rule, tag=0x80))
        if reverse:
            fields.append(ber.BERBoolean(True, tag=0x81))
        seq.append(ber.BERSequence(fields))
    return SORT_REQUEST_OID, critical, ber.BERSequence(seq).toWire()


def control_value(msgs, oid):
    value, = [v for k, _, v in msgs[-1].controls if k == oid]
    return value


def paged(size, cookie=b""):
    return PAGED_RESULTS_OID, True, server.encode_paged_value(size, cookie)


def test_sort_before_projection_and_paging(proto):
    sort = sort_control(("CN", False, "2.5.13.3"), ("uid", True, None))
    cookie = b""
    result = []
    for _ in range(2):
        msgs = search(proto, USERS, 1, ["uid"], controls=[sort, paged(2, cookie)])
        assert control_value(msgs, SORT_RESPONSE_OID) == bytes.fromhex("30030a0100")
        total, cookie = server.decode_paged_value(control_value(msgs, PAGED_RESULTS_OID))
        assert total == 4
        result.extend(success(msgs))
    assert not cookie
    assert result == [{"uid": [u]} for u in ("carol", "bob", "dave", "alice")]


@pytest.mark.parametrize("reverse,expected", [
    (False, ["alice", "carol", "bob", "dave"]),
    (True, ["bob", "dave", "carol", "alice"]),
])
def test_sort_missing_values(proto, reverse, expected):
    sort = sort_control(("mail", reverse, None))
    assert success(search(proto, USERS, 1, ["uid"], controls=[sort])) == [{"uid": [u]} for u in expected]


@pytest.mark.parametrize("critical", [True, False])
@pytest.mark.parametrize("key", [("unknown", False, None), ("uid", False, "2.5.13.15")])
def test_unsupported_sort(proto, critical, key):
    sort = sort_control(key, critical=critical)
    msgs = search(proto, USERS, 1, controls=[sort])
    assert len(msgs) == (1 if critical else 5)
    assert msgs[-1].value.resultCode == (12 if critical else 0)
    expected = ber.BERSequence([ber.BEREnumerated(53), ber.BEROctetString(key[0], tag=0x80)])
    assert control_value(msgs, SORT_RESPONSE_OID) == expected.toWire()


def test_page_total_size_limit(proto):
    msgs = search(proto, USERS, 1, ["uid"], controls=[paged(2)], sizeLimit=3)
    assert len(success(msgs)) == 2
    total, cookie = server.decode_paged_value(control_value(msgs, PAGED_RESULTS_OID))
    assert total == 4 and cookie
    msgs = search(proto, USERS, 1, ["uid"], controls=[paged(2, cookie)], sizeLimit=3)
    assert len(msgs) == 2 and msgs[-1].value.resultCode == 4
    assert server.decode_paged_value(control_value(msgs, PAGED_RESULTS_OID)) == (4, b"")


@pytest.mark.parametrize("controls", [
    [paged(1, b"-1")], [paged(1, b"bad")], [paged(-1)], [paged(2), paged(2)],
    [(PAGED_RESULTS_OID, True, bytes.fromhex("3003020101"))],
    [(SORT_REQUEST_OID, True, b"")], [(SORT_REQUEST_OID, True, bytes.fromhex("3000"))],
])
def test_malformed_controls(proto, controls):
    msg, = search(proto, USERS, 1, controls=controls)
    assert msg.value.resultCode == 2 and msg.value.errorMessage


@pytest.mark.parametrize("reason,code", [
    ("locked", 51), ("unavailable", 51), ("backend_unreachable", 51), ("invalid_credentials", 49), ("totp_required", 49),
])
def test_temporary_failures_are_not_reported_as_wrong_password(proto, monkeypatch, reason, code):
    monkeypatch.setattr(server, "_verify_credentials", lambda u, p, ip: {"ok": False, "reason": reason})
    msg, = send(proto, ldap.LDAPBindRequest(dn=ALICE, auth=b"pw"))
    assert msg.value.resultCode == code and proto.boundUser is None
