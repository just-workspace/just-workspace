"""검색·Compare·정렬에 공용으로 적용하는 속성별 일치 규칙."""

import re
import unicodedata
from uuid import UUID

from ldaptor.protocols import pureldap as ldap
from ldaptor.protocols.ldap import distinguishedname as dn

from app.schema import ATTRIBUTES, CLASSES, RULES, SUPERIOR


def text(value):
    value = getattr(value, "value", value)
    return value.decode("utf-8") if isinstance(value, bytes) else value


def attribute(value):
    return ATTRIBUTES.get(text(value).lower())


def _fold(value):
    return " ".join(unicodedata.normalize("NFKC", value).casefold().split())


def _hex_escape(match):
    # RFC 4514 §2.4. ldaptor는 \HH를 단일 문자로 해석하므로 UTF-8 옥텟을 먼저 합친다.
    token = match.group()
    if len(token) == 2:
        return token
    return dn.escape(bytes.fromhex(token.replace("\\", "")).decode())


def dn_key(value):
    try:
        value = re.sub(r"(?:\\[0-9a-fA-F]{2})+|\\.", _hex_escape, text(value))
        parsed = dn.DistinguishedName(value)
    except (dn.InvalidRelativeDistinguishedName, IndexError, ValueError) as exc:
        raise ValueError("invalid DN") from exc
    # distinguishedNameMatch: RDN 순서는 보존하고 한 RDN 안의 AVA 순서는 무시한다.
    result = []
    for rdn in parsed.split():
        parts = []
        for av in rdn.split():
            name = av.attributeType.strip().lower()
            if not re.fullmatch(r"[a-z][a-z0-9-]*|[0-9]+(?:\.[0-9]+)+", name):
                raise ValueError("invalid attribute type")
            parts.append((ATTRIBUTES.get(name, name), _fold(av.value)))
        if not parts:
            raise ValueError("empty RDN")
        result.append(tuple(sorted(parts)))
    return tuple(result)


def _rules(name):
    return RULES.get(SUPERIOR.get(name, name), "")


def normalize(name, value):
    rules = _rules(name)
    if "distinguishedNameMatch" in rules or name == "defaultNamingContext":
        return dn_key(value)
    if "integerMatch" in rules:
        if not re.fullmatch(r"0|-?[1-9][0-9]*", value):
            raise ValueError("invalid integer")
        return int(value)
    if "UUIDMatch" in rules:
        return UUID(value)
    if "caseExactIA5Match" in rules:
        return " ".join(value.split())
    if name in ("objectClass", "structuralObjectClass"):
        return CLASSES.get(value.lower(), value.lower())
    if name in ("objectClasses", "attributeTypes"):
        return value[2:].partition(" ")[0] if value.startswith("( ") else value
    return _fold(value)


def values(attrs, name):
    # RFC 4512 §2.5.3. 상위 형식으로 검색하면 하위 형식도 포함한다.
    if name in ("name", "distinguishedName"):
        return [v for k, vs in attrs.items() if SUPERIOR.get(k) == name for v in vs]
    return attrs.get(name, ())


def _substring(name, value, parts):
    value = normalize(name, value)
    start = 0
    for part in parts:
        piece = normalize(name, text(part))
        if isinstance(part, ldap.LDAPFilter_substrings_initial):
            if not value.startswith(piece):
                return False
            start = len(piece)
        elif isinstance(part, ldap.LDAPFilter_substrings_final):
            return value.endswith(piece, start)
        else:
            index = value.find(piece, start)
            if index < 0:
                return False
            start = index + len(piece)
    return True


def matches(attrs, f):
    """RFC 4511 §4.5.1.7. 알 수 없는 형식·잘못된 단언은 NOT 아래에서도 Undefined이다."""
    if isinstance(f, (ldap.LDAPFilter_and, ldap.LDAPFilter_or)):
        decisive = isinstance(f, ldap.LDAPFilter_or)
        result = not decisive
        for child in f:
            match = matches(attrs, child)
            if match is decisive:
                return decisive
            if match is None:
                result = None
        return result
    if isinstance(f, ldap.LDAPFilter_not):
        match = matches(attrs, f.value)
        return None if match is None else not match
    try:
        if isinstance(f, ldap.LDAPFilter_present):
            name = attribute(f)
            return bool(values(attrs, name)) if name else None
        if isinstance(f, ldap.LDAPFilter_substrings):
            name = attribute(f.type)
            if "SUBSTR " not in _rules(name):
                return None
            return any(_substring(name, v, f.substrings) for v in values(attrs, name))
        if isinstance(f, ldap.LDAPFilter_extensibleMatch):
            if f.type is None or (f.dnAttributes and f.dnAttributes.value):
                return None
            name = attribute(f.type)
            if f.matchingRule:
                rule = text(f.matchingRule).lower()
                rule = {"2.5.13.2": "caseignorematch", "2.5.13.1": "distinguishednamematch",
                        "2.5.13.14": "integermatch"}.get(rule, rule)
                if not _rules(name).lower().startswith("equality " + rule + " "):
                    return None
            assertion = text(f.matchValue)
        elif isinstance(f, ldap.LDAPAttributeValueAssertion):
            name = attribute(f.attributeDesc)
            assertion = text(f.assertionValue)
        else:
            return None
        if not name:
            return None
        target = normalize(name, assertion)
        candidates = (normalize(name, v) for v in values(attrs, name))
        if isinstance(f, (ldap.LDAPFilter_greaterOrEqual, ldap.LDAPFilter_lessOrEqual)):
            if "ORDERING " not in _rules(name):
                return None
            if isinstance(f, ldap.LDAPFilter_greaterOrEqual):
                return any(v >= target for v in candidates)
            return any(v <= target for v in candidates)
        return target in candidates
    except ValueError:
        return None
