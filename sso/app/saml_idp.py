"""pysaml2 IdP 서버 래퍼.

XML 서명·검증은 pysaml2(+xmlsec1)에 위임하고 직접 구현하지 않는다. 설정은 코드 내의 dict 로
구성하며, 디스크에 보관하는 것은 생성된 키·인증서뿐이다.

예외: HTTP-Redirect 바인딩의 요청 서명은 XML 서명이 아니라 **쿼리 문자열 원문에 대한 RSA
서명**이다(SAML Bindings §3.4.4.1). pysaml2 는 파싱된 값을 다시 URL 인코딩하여 검증하는데,
SP 마다 인코딩 방식(소문자 %xx, 공백 표기 등)이 상이하여 정상 서명이 거부될 수 있다. 명세는 수신한
원문 그대로 검증하도록 규정하므로 이 부분만 cryptography 로 원문을 검증한다(verify_redirect_query).
"""

from __future__ import annotations

import base64
import copy
import logging
import shutil
from dataclasses import dataclass
from datetime import datetime, timezone
from urllib.parse import unquote_plus

from cryptography import x509
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding, rsa
from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
from saml2.attribute_converter import AttributeConverter
from saml2.config import IdPConfig
from saml2.metadata import entity_descriptor
from saml2.saml import (
    NAME_FORMAT_BASIC,
    NAMEID_FORMAT_EMAILADDRESS,
    NAMEID_FORMAT_PERSISTENT,
    NAMEID_FORMAT_UNSPECIFIED,
    NameID,
)
from saml2.samlp import (
    STATUS_NO_AUTHN_CONTEXT,
    STATUS_PARTIAL_LOGOUT,
    STATUS_REQUESTER,
    STATUS_SUCCESS,
    Status,
    StatusCode,
    StatusMessage,
)
from saml2.server import Server
from saml2.sigver import get_xmlsec_binary
from saml2.xmldsig import DIGEST_SHA256, SIG_RSA_SHA256

from app.authn_context import PPT, requested_from_message
from app.saml_keys import cert_body, ensure_keypair
from app.saml_sps import ServiceProvider

logger = logging.getLogger(__name__)

# 응답 속성. 로컬 이름 = SAML Name = FriendlyName (Basic 이름 형식).
ATTRIBUTE_NAMES = ("uid", "mail", "displayName", "groups")

# 리디렉션 바인딩 서명 알고리즘. SHA-1 은 허용하지 않는다.
_REDIRECT_SIG_HASHES = {
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha256": hashes.SHA256,
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha384": hashes.SHA384,
    "http://www.w3.org/2001/04/xmldsig-more#rsa-sha512": hashes.SHA512,
}


class SamlRequestError(Exception):
    """SP 요청이 유효하지 않음. 메시지는 사용자 화면에 (이스케이프되어) 표시된다."""


class _Server(Server):
    """발급 어설션 보관을 비활성화한 pysaml2 Server.

    기본 Server 는 AssertionIDRequest·AuthnQuery 지원을 위해 발급한 어설션을 모두 메모리에
    누적한다. 본 서비스는 두 기능을 제공하지 않으므로 보관하지 않는다(장기 실행 시 메모리 누수 방지).
    """

    def support_AssertionIDRequest(self):  # noqa: N802 — pysaml2 이름 그대로
        return False

    def support_AuthnQuery(self):  # noqa: N802
        return False


def _attribute_converter(names: tuple) -> AttributeConverter:
    conv = AttributeConverter(NAME_FORMAT_BASIC)
    mapping = {n: n for n in names}
    conv.from_dict({"identifier": NAME_FORMAT_BASIC, "to": mapping, "fro": mapping})
    return conv


@dataclass
class ParsedRequest:
    sp: ServiceProvider
    request_id: str
    force_authn: bool
    message: object  # pysaml2 메시지 인스턴스
    requested_authn: dict | None = None     # RequestedAuthnContext(app/authn_context.py)
    subject: str | None = None              # 요청이 지정한 사용자(Subject 의 NameID)


class SamlIdp:
    def __init__(
        self,
        *,
        entity_id: str,
        base_url: str,
        data_dir: str,
        xmlsec_binary: str,
        sps: dict[str, ServiceProvider],
    ) -> None:
        self.entity_id = entity_id
        self.sps = sps
        self.sso_url = f"{base_url}/sso/saml/sso"
        self.slo_url = f"{base_url}/sso/saml/slo"
        self.key_file, self.cert_file = ensure_keypair(data_dir, base_url)
        self.cert_body = cert_body(self.cert_file)
        self.xmlsec_binary = (
            xmlsec_binary or shutil.which("xmlsec1") or get_xmlsec_binary(["/usr/bin", "/usr/local/bin"])
        )

        base_conf = self._config_dict()
        # 서명 필수 여부(want_authn_requests_signed)는 pysaml2 에서 서버 전역 설정이다.
        # SP 별로 다르게 적용하기 위해 서명 강제 인스턴스와 비강제 인스턴스를 별도로 둔다.
        self._lenient = self._build(base_conf, require_signed=False)
        self._strict = self._build(base_conf, require_signed=True)
        # pysaml2 는 등록되지 않은 이름의 속성을 다른 형식으로 전송한다. 속성 매핑을 사용하는 SP 를 위해 이름 묶음마다 별도의 서버를
        # 처음 사용할 때 생성한다
        self._base_conf = base_conf
        self._mapped: dict[tuple, _Server] = {}

    # ── 구성 ───────────────────────────────────────────────

    def _config_dict(self) -> dict:
        return {
            "entityid": self.entity_id,
            "xmlsec_binary": self.xmlsec_binary,
            "key_file": str(self.key_file),
            "cert_file": str(self.cert_file),
            "metadata": {"inline": [sp.metadata_xml() for sp in self.sps.values()]},
            "accepted_time_diff": 60,
            "allow_unknown_attributes": True,
            "signing_algorithm": SIG_RSA_SHA256,
            "digest_algorithm": DIGEST_SHA256,
            "service": {
                "idp": {
                    "name": "just-workspace",
                    "endpoints": {
                        "single_sign_on_service": [
                            (self.sso_url, BINDING_HTTP_REDIRECT),
                            (self.sso_url, BINDING_HTTP_POST),
                        ],
                        "single_logout_service": [
                            (self.slo_url, BINDING_HTTP_REDIRECT),
                            (self.slo_url, BINDING_HTTP_POST),
                        ],
                    },
                    "name_id_format": [
                        NAMEID_FORMAT_PERSISTENT,
                        NAMEID_FORMAT_EMAILADDRESS,
                        NAMEID_FORMAT_UNSPECIFIED,
                    ],
                    "want_authn_requests_signed": False,
                    "sign_response": True,
                    "sign_assertion": True,
                    "policy": {
                        "default": {
                            "lifetime": {"minutes": 5},
                            "attribute_restrictions": None,
                            "name_form": NAME_FORMAT_BASIC,
                        }
                    },
                }
            },
        }

    def _build(self, base_conf: dict, *, require_signed: bool, names: tuple = ATTRIBUTE_NAMES) -> _Server:
        conf = copy.deepcopy(base_conf)
        conf["service"]["idp"]["want_authn_requests_signed"] = require_signed
        cfg = IdPConfig()
        cfg.load(conf)
        cfg.attribute_converters = [_attribute_converter(names)]
        return _Server(config=cfg)

    def _server_for(self, attributes: dict[str, list[str]]) -> _Server:
        names = tuple(sorted(attributes))
        if set(names) <= set(ATTRIBUTE_NAMES):
            return self._lenient
        if names not in self._mapped:
            self._mapped[names] = self._build(self._base_conf, require_signed=False, names=names)
        return self._mapped[names]

    # ── 메타데이터 ─────────────────────────────────────────

    def metadata_xml(self) -> str:
        ed = entity_descriptor(self._lenient.config)
        # pysaml2 는 xmlsec1 이 지원하는 알고리즘 전체(SHA-1·DSA 포함)를 algsupport 확장으로 공표한다.
        # 실제로 허용하지 않는 알고리즘을 공표하지 않도록 제거한다(서명은 RSA-SHA256 고정).
        ed.extensions = None
        return '<?xml version="1.0" encoding="UTF-8"?>\n' + ed.to_string().decode("utf-8")

    # ── 요청 해석 ──────────────────────────────────────────

    def _parse(self, kind: str, binding: str, saml_msg: str, relay_state: str | None,
               *, sigalg: str | None, raw_query: bytes | None):
        """AuthnRequest/LogoutRequest 를 해석하고 SP·서명을 확인한다. (sp, pysaml2 요청)을 반환한다."""
        func = "parse_authn_request" if kind == "authn" else "parse_logout_request"

        # 1차: 서명을 강제하지 않고 읽어 발신 SP 를 식별한다. 이 시점의 Issuer 는 아직 신뢰하지
        # 않으며, SP 의 서명 정책을 선택하는 용도로만 사용한다.
        try:
            req = getattr(self._lenient, func)(saml_msg, binding)
        except Exception as exc:  # noqa: BLE001 — pysaml2 는 다양한 예외를 발생시킨다
            logger.info("SAML %s 요청 해석 실패: %s", kind, type(exc).__name__)
            raise SamlRequestError("SAML 요청을 해석할 수 없습니다") from exc
        if req is None or req.message is None:
            raise SamlRequestError("SAML 요청을 해석할 수 없습니다")

        issuer = getattr(getattr(req.message, "issuer", None), "text", None)
        issuer = (issuer or "").strip()
        sp = self.sps.get(issuer)
        if sp is None:
            logger.info("SAML 요청 거부: 미등록 SP issuer=%r", issuer[:200])
            raise SamlRequestError("등록되지 않은 서비스(SP)의 요청입니다")

        # 서명 정책:
        # - AuthnRequest 는 SP 설정(want_authn_requests_signed)을 따른다.
        # - LogoutRequest 는 SP 인증서가 등록되어 있으면 항상 서명을 요구한다(SAML Profiles §4.4.4.1:
        #   프런트 채널 LogoutRequest 는 서명해야 한다). 인증서가 없으면 검증 수단이 없으므로 허용한다.
        # - 서명이 포함되어 있고 인증서가 등록되어 있으면, 서명을 요구하지 않는 SP 라도 검증한다.
        if kind == "authn":
            must_sign = sp.want_authn_requests_signed
        else:
            must_sign = bool(sp.cert_pem)

        if binding == BINDING_HTTP_REDIRECT:
            has_sig = raw_query is not None and sigalg is not None
            if must_sign or (has_sig and sp.cert_pem):
                if not has_sig:
                    raise SamlRequestError("서명되지 않은 요청입니다(이 서비스는 서명된 요청만 받습니다)")
                if not verify_redirect_query(raw_query, "SAMLRequest", sp.cert_pem):
                    raise SamlRequestError("요청 서명을 검증할 수 없습니다")
        else:
            if must_sign:
                try:
                    req = getattr(self._strict, func)(saml_msg, binding)
                except Exception as exc:  # noqa: BLE001
                    logger.info("SAML %s 서명 검증 실패 sp=%s: %s", kind, sp.entity_id, type(exc).__name__)
                    raise SamlRequestError("요청 서명을 검증할 수 없습니다") from exc
                if req is None or req.message is None:
                    raise SamlRequestError("요청 서명을 검증할 수 없습니다")
            # 비강제 경로에서도 문서에 서명이 있으면 pysaml2 가 1차 해석 시 검증한다
            # (인증서가 없으면 실패하므로 1차에서 이미 거부된다).
        return sp, req

    def parse_authn_request(self, binding: str, saml_msg: str, relay_state: str | None,
                            *, sigalg: str | None = None, raw_query: bytes | None = None) -> ParsedRequest:
        sp, req = self._parse("authn", binding, saml_msg, relay_state, sigalg=sigalg, raw_query=raw_query)
        msg = req.message

        acs = getattr(msg, "assertion_consumer_service_url", None)
        if acs and acs != sp.acs_url:
            logger.info("SAML 요청 거부: ACS 불일치 sp=%s", sp.entity_id)
            raise SamlRequestError("요청의 응답 주소(ACS)가 등록된 주소와 다릅니다")
        idx = getattr(msg, "assertion_consumer_service_index", None)
        if idx not in (None, "", "0"):
            raise SamlRequestError("요청의 응답 주소 색인(ACS index)이 등록된 값과 다릅니다")
        pb = getattr(msg, "protocol_binding", None)
        if pb and pb != sp.acs_binding:
            raise SamlRequestError("요청한 응답 바인딩을 지원하지 않습니다(HTTP-POST 만 지원)")

        force = str(getattr(msg, "force_authn", "") or "").strip().lower() in ("true", "1")
        subject = getattr(getattr(getattr(msg, "subject", None), "name_id", None), "text", None)
        return ParsedRequest(sp=sp, request_id=msg.id, force_authn=force, message=msg,
                             requested_authn=requested_from_message(msg), subject=(subject or "").strip() or None)

    def parse_logout_request(self, binding: str, saml_msg: str, relay_state: str | None,
                             *, sigalg: str | None = None, raw_query: bytes | None = None):
        sp, req = self._parse("logout", binding, saml_msg, relay_state, sigalg=sigalg, raw_query=raw_query)
        return sp, req.message

    # ── 응답 생성 ──────────────────────────────────────────

    def create_authn_response(
        self,
        sp: ServiceProvider,
        *,
        in_response_to: str | None,
        name_id_value: str,
        attributes: dict[str, list[str]],
        authn_instant: datetime,
        class_ref: str = PPT,
    ) -> str:
        """서명된 Response(어설션 서명 + 응답 서명) XML 을 base64 로 반환한다."""
        resp = self._server_for(attributes).create_authn_response(
            identity=attributes,
            in_response_to=in_response_to,
            destination=sp.acs_url,
            sp_entity_id=sp.entity_id,
            name_id=self._name_id(sp, name_id_value),
            authn={
                "class_ref": class_ref,
                "authn_instant": int(authn_instant.astimezone(timezone.utc).timestamp()),
            },
            sign_response=True,
            sign_assertion=True,
            sign_alg=SIG_RSA_SHA256,
            digest_alg=DIGEST_SHA256,
        )
        return base64.b64encode(str(resp).encode("utf-8")).decode("ascii")

    def _name_id(self, sp: ServiceProvider, value: str) -> NameID:
        if sp.name_id_format == NAMEID_FORMAT_PERSISTENT:
            return NameID(format=sp.name_id_format, name_qualifier=self.entity_id, sp_name_qualifier=sp.entity_id, text=value)
        return NameID(format=sp.name_id_format, text=value)

    def create_no_authn_context(self, sp: ServiceProvider, in_response_to: str | None) -> str:
        """요구된 인증 등급을 충족할 수 없음을 알리는 서명된 응답(어설션 없음). base64."""
        status = Status(
            status_code=StatusCode(value=STATUS_REQUESTER, status_code=StatusCode(value=STATUS_NO_AUTHN_CONTEXT)),
            status_message=StatusMessage(text="requested authentication context is not available"),
        )
        # 공개 메서드(create_error_response)는 1차 코드를 Responder 로 고정하므로 사용하지 않는다
        resp = self._lenient._response(  # noqa: SLF001
            in_response_to, sp.acs_url, status, None, True, sign_alg=SIG_RSA_SHA256, digest_alg=DIGEST_SHA256,
        )
        return base64.b64encode(str(resp).encode("utf-8")).decode("ascii")

    def create_logout_request(self, sp: ServiceProvider, name_id_value: str) -> str:
        """SP 의 slo_url 로 전송할 서명된 LogoutRequest 의 HTTP-Redirect 주소."""
        _id, req = self._lenient.create_logout_request(
            sp.slo_url, self.entity_id, name_id=self._name_id(sp, name_id_value),
            reason="urn:oasis:names:tc:SAML:2.0:logout:user", sign=False,
        )
        info = self._lenient.apply_binding(BINDING_HTTP_REDIRECT, str(req), sp.slo_url, "", sign=True, sigalg=SIG_RSA_SHA256)
        return dict(info["headers"])["Location"]

    def create_logout_response(self, sp: ServiceProvider, request_msg, binding: str,
                               relay_state: str | None, *, full: bool = False) -> dict:
        """LogoutResponse 를 생성한다.

        워크스페이스 세션을 종료하지 않았으면(full=False) Success 에 2차 코드 PartialLogout 을 추가한다.

        반환: {"binding": ..., "url": ..., "saml": base64 (POST) | None, "location": (Redirect)}
        """
        second = None if full else StatusCode(value=STATUS_PARTIAL_LOGOUT)
        status = Status(status_code=StatusCode(value=STATUS_SUCCESS, status_code=second))
        if binding == BINDING_HTTP_REDIRECT:
            xml = self._lenient.create_logout_response(request_msg, [binding], status=status, sign=False)
            info = self._lenient.apply_binding(
                BINDING_HTTP_REDIRECT, str(xml), sp.slo_url, relay_state or "",
                response=True, sign=True, sigalg=SIG_RSA_SHA256,
            )
            location = dict(info["headers"])["Location"]
            return {"binding": binding, "url": sp.slo_url, "location": location, "saml": None}
        xml = self._lenient.create_logout_response(
            request_msg, [binding], status=status, sign=True, sign_alg=SIG_RSA_SHA256, digest_alg=DIGEST_SHA256,
        )
        return {
            "binding": binding,
            "url": sp.slo_url,
            "location": None,
            "saml": base64.b64encode(str(xml).encode("utf-8")).decode("ascii"),
        }


# ── HTTP-Redirect 서명 원문 검증 ─────────────────────────


def _raw_params(raw_query: bytes) -> dict[str, str]:
    """쿼리 문자열을 (디코딩한 키 → 인코딩된 원문 값)으로 분리한다. 중복 키는 거부한다."""
    out: dict[str, str] = {}
    for part in raw_query.decode("ascii", errors="strict").split("&"):
        if not part:
            continue
        key, _, value = part.partition("=")
        name = unquote_plus(key)
        if name in out:
            raise SamlRequestError(f"쿼리 매개변수 {name} 가 중복되었습니다")
        out[name] = value
    return out


def verify_redirect_query(raw_query: bytes, msg_key: str, cert_pem: str | None) -> bool:
    """SAML Bindings §3.4.4.1 에 따라 수신한 쿼리 원문으로 서명을 검증한다.

    서명 대상: "<msg_key>=<원문>[&RelayState=<원문>]&SigAlg=<원문>" (순서 고정).
    """
    if not cert_pem:
        return False
    try:
        params = _raw_params(raw_query)
    except (UnicodeDecodeError, SamlRequestError):
        return False
    if msg_key not in params or "SigAlg" not in params or "Signature" not in params:
        return False
    sigalg = unquote_plus(params["SigAlg"])
    hash_cls = _REDIRECT_SIG_HASHES.get(sigalg)
    if hash_cls is None:
        logger.info("리디렉션 서명 거부: 지원하지 않는 SigAlg=%r", sigalg[:100])
        return False
    signed = f"{msg_key}={params[msg_key]}"
    if "RelayState" in params:
        signed += f"&RelayState={params['RelayState']}"
    signed += f"&SigAlg={params['SigAlg']}"
    try:
        signature = base64.b64decode(unquote_plus(params["Signature"]), validate=False)
        pub = x509.load_pem_x509_certificate(cert_pem.encode("ascii")).public_key()
        if not isinstance(pub, rsa.RSAPublicKey):
            return False
        pub.verify(signature, signed.encode("ascii"), padding.PKCS1v15(), hash_cls())
        return True
    except (InvalidSignature, ValueError):
        return False


def decoded_redirect_params(raw_query: bytes) -> dict[str, str]:
    """서명 검증과 동일한 원문에서 값을 디코딩하여 반환한다(검증 값과 해석 값의 불일치 방지)."""
    return {k: unquote_plus(v) for k, v in _raw_params(raw_query).items()}
