"""SAML SP 등록부.

출처는 두 곳이다.
  .env          환경 변수 SAML_SPS_JSON. backend 의 OAUTH_CLIENTS_JSON 과 동일한 정적 등록 방식이다
  관리 화면     backend 의 sso_apps 표(관리 › 로그인·보안 › SSO 앱). 읽기 전용으로 조회하며 .env 의 같은 항목보다 우선한다
항목의 형식은 같다. SAML_SPS_JSON 에는 SP entityID 를 키로 하는 JSON 객체를 지정한다. 전체 키는 sso/README.md 참고.

    {
      "https://sp.example.com/saml/metadata": {
        "acs_url": "https://sp.example.com/saml/acs",
        "slo_url": "https://sp.example.com/saml/slo",
        "cert": "-----BEGIN CERTIFICATE-----\\n...\\n-----END CERTIFICATE-----",
        "want_authn_requests_signed": true,
        "name_id_format": "persistent",
        "allow_idp_initiated": false,
        "display_name": "예시 서비스"
      }
    }

등록되지 않은 SP 의 요청은 오류 화면(HTTP 400)으로 종료한다. 요청에 포함된 주소로
리디렉션하지 않는다 — 미등록 SP 로 응답을 전송하면 공개 리디렉터가 된다.

.env 의 설정 오류는 기동 시점에 예외로 처리한다. 잘못된 항목을 오류 표시 없이 건너뛰면 등록한 SP 가
동작하지 않는 원인을 파악할 수 없다. 관리 화면의 항목은 저장할 때 검사하므로, 읽을 수 없는 행은 로그를 남기고 제외한다.
"""

from __future__ import annotations

import dataclasses
import json
import logging
from dataclasses import dataclass
from urllib.parse import urlparse
from xml.sax.saxutils import escape, quoteattr

from cryptography import x509
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.saml import (
    NAMEID_FORMAT_EMAILADDRESS,
    NAMEID_FORMAT_PERSISTENT,
    NAMEID_FORMAT_UNSPECIFIED,
)

NAME_ID_FORMATS = {
    "emailaddress": NAMEID_FORMAT_EMAILADDRESS,
    "persistent": NAMEID_FORMAT_PERSISTENT,
    "unspecified": NAMEID_FORMAT_UNSPECIFIED,
}

# Web Browser SSO 프로파일에서 Response 는 Redirect 바인딩으로 전송할 수 없다(SAML Profiles §4.1.2).
# Artifact 는 지원하지 않는다. 따라서 ACS 바인딩은 HTTP-POST 만 지원한다.
_ACS_BINDINGS = {"http-post": BINDING_HTTP_POST, BINDING_HTTP_POST.lower(): BINDING_HTTP_POST}

# 속성 매핑의 원천 — backend 의 app/auth/sso_apps.py ATTRIBUTE_SOURCES 와 같다
ATTRIBUTE_SOURCES = ("username", "email", "display_name", "first_name", "last_name", "groups")

logger = logging.getLogger(__name__)

_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1"}


class SpConfigError(ValueError):
    pass


@dataclass(frozen=True)
class ServiceProvider:
    entity_id: str
    acs_url: str
    acs_binding: str
    slo_url: str | None
    cert_pem: str | None
    want_authn_requests_signed: bool
    name_id_format: str
    allow_idp_initiated: bool
    display_name: str
    # 추가로 전송할 속성 ((이름, 원천), …). 이름이 같은 기본 속성은 이 값으로 대체한다
    attribute_map: tuple = ()
    # 2단계 인증을 거친 세션에 사용할 인증 등급(app/authn_context.py)
    mfa_authn_context: str | None = None
    # 알 수 없는 인증 등급만 요구하는 요청을 거부한다
    strict_authn_context: bool = False
    # 요청이 지정한 사용자(login_hint·Subject)와 로그인된 사용자가 다르면 다시 로그인하게 한다
    honor_login_hint: bool = False
    # 아래는 관리 화면에 등록한 SP 에만 적용된다. 접근 허용 그룹은 그룹 id 이며 "admin" 은 관리자를 의미한다
    registered: bool = False
    allowed_groups: tuple = ()

    @property
    def cert_body(self) -> str | None:
        if not self.cert_pem:
            return None
        return "".join(
            ln.strip() for ln in self.cert_pem.strip().splitlines() if ln.strip() and not ln.startswith("-----")
        )

    def metadata_xml(self) -> str:
        """pysaml2 에 전달할 SP 메타데이터. 등록부 값으로 구성하며 외부에서 수신하지 않는다."""
        ns = 'xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#"'
        parts = [
            f"<md:EntityDescriptor {ns} entityID={quoteattr(self.entity_id)}>",
            '<md:SPSSODescriptor protocolSupportEnumeration="urn:oasis:names:tc:SAML:2.0:protocol"'
            f' AuthnRequestsSigned="{"true" if self.want_authn_requests_signed else "false"}"'
            ' WantAssertionsSigned="true">',
        ]
        if self.cert_body:
            parts.append(
                '<md:KeyDescriptor use="signing"><ds:KeyInfo><ds:X509Data><ds:X509Certificate>'
                f"{escape(self.cert_body)}"
                "</ds:X509Certificate></ds:X509Data></ds:KeyInfo></md:KeyDescriptor>"
            )
        if self.slo_url:
            for binding in (BINDING_HTTP_REDIRECT, BINDING_HTTP_POST):
                parts.append(
                    f'<md:SingleLogoutService Binding="{binding}" Location={quoteattr(self.slo_url)}/>'
                )
        parts.append(f"<md:NameIDFormat>{escape(self.name_id_format)}</md:NameIDFormat>")
        parts.append(
            f'<md:AssertionConsumerService index="0" isDefault="true" Binding="{self.acs_binding}"'
            f" Location={quoteattr(self.acs_url)}/>"
        )
        parts.append("</md:SPSSODescriptor></md:EntityDescriptor>")
        return "".join(parts)


def _check_url(value, field: str, entity_id: str) -> str:
    if not isinstance(value, str) or not value:
        raise SpConfigError(f"SP {entity_id!r}: {field} 가 비어 있거나 문자열이 아닙니다")
    u = urlparse(value)
    if u.scheme == "https" and u.hostname:
        pass
    elif u.scheme == "http" and u.hostname in _LOCAL_HOSTS:
        pass  # 로컬 개발용 SP 만 평문 허용
    else:
        raise SpConfigError(f"SP {entity_id!r}: {field} 는 https 주소여야 합니다(http 는 localhost 만 허용)")
    if u.fragment:
        raise SpConfigError(f"SP {entity_id!r}: {field} 에 # 조각을 둘 수 없습니다")
    return value


def _check_bool(value, field: str, entity_id: str, default: bool) -> bool:
    if value is None:
        return default
    if not isinstance(value, bool):
        raise SpConfigError(f"SP {entity_id!r}: {field} 는 true/false 여야 합니다")
    return value


def _parse_one(entity_id: str, cfg) -> ServiceProvider:
    if not isinstance(cfg, dict):
        raise SpConfigError(f"SP {entity_id!r}: 값은 JSON 객체여야 합니다")

    acs_url = _check_url(cfg.get("acs_url"), "acs_url", entity_id)

    raw_binding = str(cfg.get("acs_binding") or "HTTP-POST").strip().lower()
    acs_binding = _ACS_BINDINGS.get(raw_binding)
    if not acs_binding:
        raise SpConfigError(f"SP {entity_id!r}: acs_binding 은 HTTP-POST 만 지원합니다")

    slo_url = cfg.get("slo_url")
    slo_url = _check_url(slo_url, "slo_url", entity_id) if slo_url else None

    cert_pem = cfg.get("cert") or None
    if cert_pem is not None:
        if not isinstance(cert_pem, str):
            raise SpConfigError(f"SP {entity_id!r}: cert 는 PEM 문자열이어야 합니다")
        if "BEGIN CERTIFICATE" not in cert_pem:
            # 본문만 기재한 경우도 허용한다(메타데이터에서 복사하면 통상 이 형태가 된다).
            body = "".join(cert_pem.split())
            cert_pem = "-----BEGIN CERTIFICATE-----\n" + body + "\n-----END CERTIFICATE-----\n"
        try:
            x509.load_pem_x509_certificate(cert_pem.encode("ascii"))
        except Exception as exc:  # noqa: BLE001 — 형식 오류의 종류를 구분하지 않는다
            raise SpConfigError(f"SP {entity_id!r}: cert 를 X.509 PEM 으로 읽을 수 없습니다") from exc

    want_signed = _check_bool(cfg.get("want_authn_requests_signed"), "want_authn_requests_signed", entity_id, False)
    if want_signed and not cert_pem:
        raise SpConfigError(f"SP {entity_id!r}: want_authn_requests_signed 에는 cert 가 필요합니다")

    nid_key = str(cfg.get("name_id_format") or "persistent").strip().lower()
    name_id_format = NAME_ID_FORMATS.get(nid_key)
    if not name_id_format:
        # URN 전체를 기재한 경우
        name_id_format = next((v for v in NAME_ID_FORMATS.values() if v.lower() == nid_key), None)
    if not name_id_format:
        raise SpConfigError(
            f"SP {entity_id!r}: name_id_format 은 emailAddress·persistent·unspecified 중 하나여야 합니다"
        )

    display_name = cfg.get("display_name") or entity_id
    if not isinstance(display_name, str):
        raise SpConfigError(f"SP {entity_id!r}: display_name 은 문자열이어야 합니다")

    return ServiceProvider(
        entity_id=entity_id,
        acs_url=acs_url,
        acs_binding=acs_binding,
        slo_url=slo_url,
        cert_pem=cert_pem,
        want_authn_requests_signed=want_signed,
        name_id_format=name_id_format,
        allow_idp_initiated=_check_bool(cfg.get("allow_idp_initiated"), "allow_idp_initiated", entity_id, False),
        display_name=display_name,
        attribute_map=_check_attribute_map(cfg.get("attribute_map"), entity_id),
        mfa_authn_context=_check_class_ref(cfg.get("mfa_authn_context"), entity_id),
        strict_authn_context=_check_bool(cfg.get("strict_authn_context"), "strict_authn_context", entity_id, False),
        honor_login_hint=_check_bool(cfg.get("honor_login_hint"), "honor_login_hint", entity_id, False),
    )


def _check_attribute_map(value, entity_id: str) -> tuple:
    if not value:
        return ()
    if not isinstance(value, dict) or any(
            not name or len(name) > 256 or any(c in name for c in "<>\"'& \t\r\n") or src not in ATTRIBUTE_SOURCES
            for name, src in value.items()):
        raise SpConfigError(
            f"SP {entity_id!r}: attribute_map 은 {{속성 이름: 원천}} 형식이며 원천은 {'·'.join(ATTRIBUTE_SOURCES)} 중 하나여야 합니다"
        )
    return tuple(value.items())


def _check_class_ref(value, entity_id: str) -> str | None:
    if not value:
        return None
    if not isinstance(value, str) or len(value) > 512 or any(c.isspace() for c in value):
        raise SpConfigError(f"SP {entity_id!r}: mfa_authn_context 는 URI 문자열이어야 합니다")
    return value


def load_sps(raw: str) -> dict[str, ServiceProvider]:
    """SAML_SPS_JSON 을 읽어 등록부를 생성한다. 형식 오류는 SpConfigError."""
    if not raw or not raw.strip():
        return {}
    try:
        data = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise SpConfigError("SAML_SPS_JSON 이 올바른 JSON 이 아닙니다") from exc
    if not isinstance(data, dict):
        raise SpConfigError("SAML_SPS_JSON 은 SP entityID 를 키로 하는 JSON 객체여야 합니다")
    out: dict[str, ServiceProvider] = {}
    for entity_id, cfg in data.items():
        if not isinstance(entity_id, str) or not entity_id.strip() or entity_id != entity_id.strip():
            raise SpConfigError(f"SP entityID {entity_id!r} 가 비어 있거나 앞뒤 공백을 포함합니다")
        out[entity_id] = _parse_one(entity_id, cfg)
    return out


def merge_registry(env: dict[str, ServiceProvider], rows: list[dict]) -> dict[str, ServiceProvider]:
    """.env 의 SP 에 관리 화면의 등록부(sso_apps 행)를 합친다. 끈 행은 같은 entityID 의 .env 항목도 제외한다."""
    out = dict(env)
    for row in rows:
        eid = row["entity_id"]
        out.pop(eid, None)
        if not row["enabled"]:
            continue
        try:
            sp = _parse_one(eid, {**json.loads(row["config"]), "display_name": row["name"]})
            out[eid] = dataclasses.replace(sp, registered=True, allowed_groups=tuple(json.loads(row["allowed_groups"])))
        except (SpConfigError, ValueError, TypeError) as exc:
            logger.error("관리 화면에 등록된 SP 를 읽을 수 없어 제외함: %s", exc)
    return out
