"""RFC 2696 페이지 및 RFC 2891 정렬 컨트롤. 응답은 SearchResultDone에만 붙인다."""

from dataclasses import dataclass

from ldaptor.protocols import pureber as ber
from ldaptor.protocols.ldap import ldaperrors

from app.matching import attribute, normalize, values

PAGED_RESULTS_OID = b"1.2.840.113556.1.4.319"
SORT_REQUEST_OID = b"1.2.840.113556.1.4.473"
SORT_RESPONSE_OID = b"1.2.840.113556.1.4.474"
MAX_PAGE_SIZE = 1000


class _ControlDecoder(ber.BERDecoderContext):
    Identities = {
        ber.BERSequence.tag: ber.BERSequence,
        ber.BEROctetString.tag: ber.BEROctetString,
        ber.BERInteger.tag: ber.BERInteger,
        0x80: ber.BEROctetString,  # orderingRule [0]
        0x81: ber.BERBoolean,      # reverseOrder [1]
    }

    def lookup_id(self, tag):
        if tag not in self.Identities:
            raise ValueError("unknown tag")
        return self.Identities[tag]


def _sequence(value):
    if not value:
        raise ValueError("missing control value")
    seq, used = ber.berDecodeObject(_ControlDecoder(), value)
    if used != len(value) or not isinstance(seq, ber.BERSequence):
        raise ValueError("invalid control value")
    # ldaptor의 len(BERSequence)는 요소 수가 아니라 인코딩한 바이트 수이다.
    return seq.data


def decode_paged_value(value: bytes | None) -> tuple[int, bytes]:
    seq = _sequence(value)
    if (len(seq) != 2 or seq[0].tag != ber.BERInteger.tag or seq[1].tag != ber.BEROctetString.tag
            or not 0 <= seq[0].value <= 2147483647):
        raise ValueError("invalid paged results control")
    return seq[0].value, seq[1].value


def encode_paged_value(size: int, cookie: bytes) -> bytes:
    return ber.BERSequence([ber.BERInteger(size), ber.BEROctetString(cookie)]).toWire()


_TEXT = {"uid", "cn", "sn", "givenName", "displayName", "employeeNumber", "mail", "description", "o", "ou", "dc"}
_ORDERING = {
    **dict.fromkeys(_TEXT, ("2.5.13.3", "caseignoreorderingmatch")),
    **dict.fromkeys(("gidNumber", "uidNumber"), ("2.5.13.15", "integerorderingmatch")),
    "entryUUID": ("1.3.6.1.1.16.3", "uuidorderingmatch"),
}


def _sort_keys(value):
    seq = _sequence(value)
    if not seq:
        raise ValueError("empty sort list")
    keys = []
    seen = set()
    for key in seq:
        if not isinstance(key, ber.BERSequence) or [v.tag for v in key] not in (
            [4], [4, 0x80], [4, 0x81], [4, 0x80, 0x81],
        ):
            raise ValueError("invalid sort key")
        key = key.data
        name = attribute(key[0])
        rule = key[1].value.decode().lower() if len(key) > 1 and key[1].tag == 0x80 else None
        if name in seen or name not in _ORDERING or (rule is not None and rule not in _ORDERING[name]):
            return [], key[0].value
        seen.add(name)
        keys.append((name, key[-1].tag == 0x81 and bool(key[-1].value)))
    return keys, None


@dataclass
class SearchControls:
    size: int | None = None
    offset: int = 0
    keys: list | None = None
    failed_key: bytes | None = None
    sort_critical: bool = False

    @classmethod
    def parse(cls, controls):
        result = cls()
        for oid, critical, value in controls or ():
            try:
                if oid == PAGED_RESULTS_OID and result.size is None:
                    size, cookie = decode_paged_value(value)
                    if cookie and not cookie.isdigit():
                        raise ValueError("invalid cookie")
                    result.offset = int(cookie or b"0")
                    result.size = min(MAX_PAGE_SIZE, size)
                elif oid == SORT_REQUEST_OID and result.keys is None:
                    result.keys, result.failed_key = _sort_keys(value)
                    result.sort_critical = bool(critical)
                elif oid in (PAGED_RESULTS_OID, SORT_REQUEST_OID):
                    raise ValueError("duplicate control")
                elif critical:
                    raise ldaperrors.LDAPUnavailableCriticalExtension(b"Unsupported critical control")
            except (ValueError, IndexError, AssertionError, RecursionError, ber.BERExceptionInsufficientData) as exc:
                raise ldaperrors.LDAPProtocolError(b"Invalid search control") from exc
        return result

    def sort(self, entries):
        # RFC 2891 §§2.2, 3. 누락값은 최댓값, 다중값은 최솟값으로 전체를 정렬한 뒤 페이지를 나눈다.
        if self.size is not None or self.keys:
            entries.sort(key=lambda e: e.dn.casefold())
        for name, reverse in reversed(self.keys or ()):
            def key(entry):
                least = min((normalize(name, v) for v in values(entry.attrs, name)), default=None)
                return least is None, least
            entries.sort(key=key, reverse=reverse)

    def sort_response(self):
        if self.keys is None:
            return []
        fields = [ber.BEREnumerated(0 if self.failed_key is None else 53)]
        if self.failed_key is not None:
            fields.append(ber.BEROctetString(self.failed_key, tag=0x80))
        return [(SORT_RESPONSE_OID, None, ber.BERSequence(fields).toWire())]
