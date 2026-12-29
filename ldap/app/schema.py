"""RFC 4512 §4.2. OpenLDAP 2.6 내장·core·cosine·inetorgperson·nis 중 공개하는 형식."""

SUBSCHEMA = "cn=Subschema"
_SYNTAX = "1.3.6.1.4.1.1466.115.121.1."
_DIRECTORY = "SINGLE-VALUE NO-USER-MODIFICATION USAGE directoryOperation"
_STRING = "EQUALITY caseIgnoreMatch SUBSTR caseIgnoreSubstringsMatch SYNTAX " + _SYNTAX + "15"
_IA5 = "EQUALITY caseIgnoreIA5Match SUBSTR caseIgnoreIA5SubstringsMatch SYNTAX " + _SYNTAX + "26"
_EXACT = "EQUALITY caseExactIA5Match SYNTAX " + _SYNTAX + "26 SINGLE-VALUE"
_NUMBER = "EQUALITY integerMatch ORDERING integerOrderingMatch SYNTAX " + _SYNTAX + "27 SINGLE-VALUE"
_DN = "EQUALITY distinguishedNameMatch SYNTAX " + _SYNTAX + "12"
_OID = "EQUALITY objectIdentifierMatch SYNTAX " + _SYNTAX + "38"
_FIRST = "EQUALITY objectIdentifierFirstComponentMatch SYNTAX " + _SYNTAX

# 첫 이름으로 출력한다. 선택·비교·정렬에서도 같은 별칭과 OID를 사용한다.
_ATTRIBUTES = [
    ("2.5.4.0", "objectClass", _OID),
    ("2.5.4.41", "name", _STRING + "{32768}"),
    ("2.5.4.3", "cn commonName", "SUP name"),
    ("2.5.4.4", "sn surname", "SUP name"),
    ("2.5.4.42", "givenName gn", "SUP name"),
    ("2.5.4.10", "o organizationName", "SUP name"),
    ("2.5.4.11", "ou organizationalUnitName", "SUP name"),
    ("2.5.4.13", "description", _STRING + "{1024}"),
    ("2.5.4.49", "distinguishedName", _DN),
    ("2.5.4.31", "member", "SUP distinguishedName"),
    ("0.9.2342.19200300.100.1.1", "uid userid", _STRING + "{256}"),
    ("0.9.2342.19200300.100.1.3", "mail rfc822Mailbox", _IA5 + "{256}"),
    ("0.9.2342.19200300.100.1.25", "dc domainComponent", _IA5 + " SINGLE-VALUE"),
    ("2.16.840.1.113730.3.1.241", "displayName", _STRING + " SINGLE-VALUE"),
    ("2.16.840.1.113730.3.1.3", "employeeNumber", _STRING + " SINGLE-VALUE"),
    ("1.3.6.1.1.1.1.0", "uidNumber", _NUMBER),
    ("1.3.6.1.1.1.1.1", "gidNumber", _NUMBER),
    ("1.3.6.1.1.1.1.3", "homeDirectory", _EXACT),
    ("1.3.6.1.1.1.1.4", "loginShell", _EXACT),
    ("1.3.6.1.1.1.1.12", "memberUid",
     "EQUALITY caseExactIA5Match SUBSTR caseExactIA5SubstringsMatch SYNTAX " + _SYNTAX + "26"),
    ("1.2.840.113556.1.2.102", "memberOf", _DN + " NO-USER-MODIFICATION USAGE dSAOperation"),
    ("1.3.6.1.1.16.4", "entryUUID",
     "EQUALITY UUIDMatch ORDERING UUIDOrderingMatch SYNTAX 1.3.6.1.1.16.1 " + _DIRECTORY),
    ("1.3.6.1.1.20", "entryDN", _DN + " " + _DIRECTORY),
    ("2.5.18.9", "hasSubordinates", "EQUALITY booleanMatch SYNTAX " + _SYNTAX + "7 " + _DIRECTORY),
    ("2.5.18.10", "subschemaSubentry", _DN + " " + _DIRECTORY),
    ("2.5.21.9", "structuralObjectClass", _OID + " " + _DIRECTORY),
    ("2.5.18.6", "subtreeSpecification", "SYNTAX " + _SYNTAX + "45 SINGLE-VALUE USAGE directoryOperation"),
    ("2.5.21.5", "attributeTypes", _FIRST + "3 USAGE directoryOperation"),
    ("2.5.21.6", "objectClasses", _FIRST + "37 USAGE directoryOperation"),
    ("1.3.6.1.4.1.1466.101.120.5", "namingContexts", _DN + " USAGE dSAOperation"),
    ("1.3.6.1.4.1.1466.101.120.7", "supportedExtension", "SYNTAX " + _SYNTAX + "38 USAGE dSAOperation"),
    ("1.3.6.1.4.1.1466.101.120.13", "supportedControl", "SYNTAX " + _SYNTAX + "38 USAGE dSAOperation"),
    ("1.3.6.1.4.1.1466.101.120.15", "supportedLDAPVersion", "SYNTAX " + _SYNTAX + "27 USAGE dSAOperation"),
    ("1.3.6.1.4.1.4203.1.3.5", "supportedFeatures", _OID + " USAGE dSAOperation"),
]

_CONTACT = ("x121Address $ registeredAddress $ destinationIndicator $ preferredDeliveryMethod $ "
            "telexNumber $ teletexTerminalIdentifier $ telephoneNumber $ internationalISDNNumber $ "
            "facsimileTelephoneNumber $ street $ postOfficeBox $ postalCode $ postalAddress $ "
            "physicalDeliveryOfficeName")
_ORG = ("MAY ( userPassword $ searchGuide $ seeAlso $ businessCategory $ " + _CONTACT +
        " $ st $ l $ description )")
_CLASSES = [
    ("2.5.6.0", "top", "ABSTRACT MUST objectClass"),
    ("1.3.6.1.4.1.4203.1.4.1", "OpenLDAProotDSE LDAProotDSE", "SUP top STRUCTURAL MAY cn"),
    ("1.3.6.1.4.1.1466.101.120.111", "extensibleObject", "SUP top AUXILIARY"),
    ("2.5.17.0", "subentry", "SUP top STRUCTURAL MUST ( cn $ subtreeSpecification )"),
    ("2.5.20.1", "subschema", "AUXILIARY MAY ( dITStructureRules $ nameForms $ dITContentRules $ "
     "objectClasses $ attributeTypes $ matchingRules $ matchingRuleUse )"),
    ("1.3.6.1.4.1.1466.344", "dcObject", "SUP top AUXILIARY MUST dc"),
    ("2.5.6.4", "organization", "SUP top STRUCTURAL MUST o " + _ORG),
    ("2.5.6.5", "organizationalUnit", "SUP top STRUCTURAL MUST ou " + _ORG),
    ("2.5.6.6", "person", "SUP top STRUCTURAL MUST ( sn $ cn ) "
     "MAY ( userPassword $ telephoneNumber $ seeAlso $ description )"),
    ("2.5.6.7", "organizationalPerson", "SUP person STRUCTURAL MAY ( title $ " + _CONTACT + " $ ou $ st $ l )"),
    ("2.16.840.1.113730.3.2.2", "inetOrgPerson", "SUP organizationalPerson STRUCTURAL "
     "MAY ( audio $ businessCategory $ carLicense $ departmentNumber $ displayName $ employeeNumber $ "
     "employeeType $ givenName $ homePhone $ homePostalAddress $ initials $ jpegPhoto $ labeledURI $ "
     "mail $ manager $ mobile $ o $ pager $ photo $ roomNumber $ secretary $ uid $ userCertificate $ "
     "x500uniqueIdentifier $ preferredLanguage $ userSMIMECertificate $ userPKCS12 )"),
    ("2.5.6.9", "groupOfNames", "SUP top STRUCTURAL MUST ( member $ cn ) "
     "MAY ( businessCategory $ seeAlso $ owner $ ou $ o $ description )"),
    ("1.3.6.1.1.1.2.0", "posixAccount", "SUP top AUXILIARY MUST ( cn $ uid $ uidNumber $ gidNumber $ "
     "homeDirectory ) MAY ( userPassword $ loginShell $ gecos $ description )"),
    ("1.3.6.1.1.1.2.2", "posixGroup", "SUP top STRUCTURAL MUST ( cn $ gidNumber ) "
     "MAY ( userPassword $ memberUid $ description )"),
]


def _description(oid, names, rules):
    name = " ".join(f"'{n}'" for n in names.split())
    if " " in names:
        name = f"( {name} )"
    return f"( {oid} NAME {name} {rules} )"


def _aliases(rows):
    return {key.lower(): names.split()[0] for oid, names, _ in rows for key in [oid, *names.split()]}


ATTRIBUTES = _aliases(_ATTRIBUTES)
CLASSES = _aliases(_CLASSES)
# 기존 장비용 AD 호환 별칭은 루트에서만 제공한다.
ATTRIBUTES["defaultnamingcontext"] = "defaultNamingContext"
OPERATIONAL = {names.split()[0] for _, names, rules in _ATTRIBUTES if " USAGE " in rules}
OPERATIONAL.add("defaultNamingContext")
RULES = {names.split()[0]: rules for _, names, rules in _ATTRIBUTES}
SUPERIOR = {name: rules[4:] for name, rules in RULES.items() if rules.startswith("SUP ")}
SCHEMA_ATTRS = {
    "objectClass": ["top", "subentry", "subschema", "extensibleObject"],
    "cn": ["Subschema"],
    "subtreeSpecification": ["{}"],
    "objectClasses": [_description(*row) for row in _CLASSES],
    "attributeTypes": [_description(*row) for row in _ATTRIBUTES],
}
