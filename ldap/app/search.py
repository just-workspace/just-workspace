"""RFC 4511 §§4.5, 4.10. 검색과 Compare는 같은 DIT·스키마·DN 해석을 사용한다."""

import logging

from ldaptor.protocols import pureldap as ldap
from ldaptor.protocols.ldap import ldaperrors

from app.config import settings
from app.controls import PAGED_RESULTS_OID, SORT_REQUEST_OID, encode_paged_value
from app.directory import Entry, get_tree
from app.matching import attribute, dn_key, matches, text, values
from app.schema import OPERATIONAL, SCHEMA_ATTRS, SUBSCHEMA, SUPERIOR

logger = logging.getLogger("ws-ldap")
WHOAMI_OID = b"1.3.6.1.4.1.4203.1.11.3"
STARTTLS_OID = b"1.3.6.1.4.1.1466.20037"
_SCHEMA_KEY = dn_key(SUBSCHEMA)


def root_dse(start_tls):
    # RFC 4512 §5.1. 현재 연결에서 사용할 수 있는 요청 OID만 광고한다.
    extensions = [WHOAMI_OID.decode()]
    if start_tls:
        extensions.append(STARTTLS_OID.decode())
    return Entry("", {
        "objectClass": ["top", "OpenLDAProotDSE"],
        "namingContexts": [settings.ldap_base_dn],
        "defaultNamingContext": [settings.ldap_base_dn],
        "supportedLDAPVersion": ["3"],
        "supportedControl": [PAGED_RESULTS_OID.decode(), SORT_REQUEST_OID.decode()],
        "supportedExtension": extensions,
        "supportedFeatures": ["1.3.6.1.4.1.4203.1.5.1"],  # RFC 3673
    }, "OpenLDAProotDSE", True)


def _lookup(base, scope, start_tls, response):
    try:
        key = dn_key(base)
    except ValueError:
        return (), response(resultCode=34, errorMessage=b"Invalid DN syntax")
    if not key and scope == ldap.LDAP_SCOPE_baseObject:
        return [root_dse(start_tls)], None
    if key == _SCHEMA_KEY:
        schema = Entry(SUBSCHEMA, SCHEMA_ATTRS, "subentry")
        return ([] if scope == ldap.LDAP_SCOPE_singleLevel else [schema]), None
    tree = get_tree()
    if not key:
        # 루트 DSE와 스키마는 일반 하위 트리 열거 대상에서 제외한다.
        if scope == ldap.LDAP_SCOPE_wholeSubtree:
            return tree.values(), None
        return [tree[dn_key(settings.ldap_base_dn)]], None
    if key not in tree:
        # RFC 4511 §4.1.9. 존재하는 가장 가까운 상위 DN만 공개한다.
        ancestor = next((tree[key[i:]].dn for i in range(1, len(key)) if key[i:] in tree), "")
        return (), response(resultCode=32, matchedDN=ancestor, errorMessage=b"No such object")
    if scope == ldap.LDAP_SCOPE_baseObject:
        return [tree[key]], None
    if scope == ldap.LDAP_SCOPE_singleLevel:
        return (entry for k, entry in tree.items() if k[1:] == key), None
    return (entry for k, entry in tree.items() if k[-len(key):] == key), None


def compare(request, start_tls):
    entries, error = _lookup(request.entry, ldap.LDAP_SCOPE_baseObject, start_tls, ldap.LDAPCompareResponse)
    if error is not None:
        return error
    attrs = entries[0].attrs
    name = attribute(request.ava.attributeDesc)
    if not name:
        return ldap.LDAPCompareResponse(resultCode=17, errorMessage=b"Undefined attribute type")
    if not values(attrs, name):
        return ldap.LDAPCompareResponse(resultCode=16, errorMessage=b"No such attribute")
    result = matches(attrs, request.ava)
    if result is None:
        return ldap.LDAPCompareResponse(resultCode=21, errorMessage=b"Invalid assertion syntax")
    return ldap.LDAPCompareResponse(resultCode=6 if result else 5)


# 이 운영 속성은 "*" 와 빈 목록에도 반환한다. 디렉터리 동기화 클라이언트가 속성 목록 없이 검색한 뒤 memberOf 와
# entryUUID 를 읽으며, AD 도 memberOf 를 기본으로 반환한다. 표준(RFC 4511 §4.5.1.8)에서 벗어나는 의도된 예외이다.
DEFAULT_RETURNED_OPERATIONAL = frozenset({"memberOf", "entryUUID", "entryDN"})


def _project(entry, want, types_only):
    # RFC 4511 §4.5.1.8, RFC 3673. 1.1 자체는 어떤 속성에도 대응하지 않는다.
    selected = []
    dn = text(entry.dn).lower()
    compat = DEFAULT_RETURNED_OPERATIONAL if dn and dn != "cn=subschema" else frozenset()
    for name, vs in entry.attrs.items():
        operational = name in OPERATIONAL
        by_wildcard = ("+" in want) if operational else ("*" in want)
        if operational and name in compat and "*" in want:
            by_wildcard = True
        if name in want or by_wildcard or SUPERIOR.get(name) in want:
            selected.append((name, [] if types_only else vs))
    return ldap.LDAPSearchResultEntry(objectName=entry.dn, attributes=selected)


def search(request, controls, start_tls, cancelled):
    done = ldap.LDAPSearchResultDone
    if (request.scope not in (0, 1, 2) or request.derefAliases not in (0, 1, 2, 3)
            or not 0 <= request.sizeLimit <= 2147483647):
        raise ldaperrors.LDAPProtocolError(b"Invalid search parameters")
    want = {attribute(raw) or text(raw) for raw in request.attributes or ["*"]}
    if controls.failed_key is not None and controls.sort_critical:
        return [], done(resultCode=12, errorMessage=b"Cannot sort results"), controls.sort_response()
    candidates, error = _lookup(request.baseObject, request.scope, start_tls, done)
    if error is not None:
        return [], error, []
    entries = []
    for entry in candidates:
        if cancelled.is_set():
            return [], done(resultCode=0), []
        if controls.size == 0:
            break
        if matches(entry.attrs, request.filter):
            entries.append(entry)
            if (request.sizeLimit and len(entries) > request.sizeLimit
                    and controls.size is None and not controls.keys):
                break
    controls.sort(entries)
    total = len(entries)
    limit = min(request.sizeLimit or total, total)
    start = controls.offset
    stop = limit if controls.size is None else min(limit, start + controls.size)
    truncated = stop == limit and limit < total
    result = (done(resultCode=4, errorMessage=b"Size limit exceeded") if truncated else done(resultCode=0))
    responses = controls.sort_response() if entries or controls.failed_key is not None else []
    if controls.size is not None:
        cookie = str(stop).encode() if stop < limit else b""
        logger.debug("paged: base=%r size=%d offset=%d total=%d sent=%d next=%r",
                     request.baseObject, controls.size, start, total, max(0, stop - start), cookie)
        responses.append((PAGED_RESULTS_OID, None, encode_paged_value(total, cookie)))
    return [_project(e, want, request.typesOnly) for e in entries[start:stop]], result, responses
