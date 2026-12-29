"""ws-sso 테스트 공통 준비.

postgres 없이 실행된다: 사용자·그룹 조회(app.identity.get_user_by_id·get_group_names)를
대체 구현으로 교체하고, ws_session 쿠키는 실제와 동일한 itsdangerous 서명으로 생성한다(서명·token_version·
서명 시각 검사 경로를 그대로 거친다).

설정(app.config.settings)은 import 시점에 env 를 읽으므로 app 을 import 하기 전에 env 를 지정한다.
"""

from __future__ import annotations

import datetime as dt
import functools
import json
import os
import sys
import tempfile
import time
from pathlib import Path

import pytest

# /app(WORKDIR) 또는 리포의 sso/ 를 import 경로에 추가한다(패키지 app).
SSO_ROOT = Path(__file__).resolve().parent.parent
if str(SSO_ROOT) not in sys.path:
    sys.path.insert(0, str(SSO_ROOT))

from cryptography import x509  # noqa: E402
from cryptography.hazmat.primitives import hashes, serialization  # noqa: E402
from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
from cryptography.x509.oid import NameOID  # noqa: E402

IDP_BASE = "https://idp.example.test"
IDP_ENTITY = f"{IDP_BASE}/sso/saml/metadata"
SECRET = "test-secret-key-not-for-production"

SP_A = "https://sp-a.example.test/metadata"        # 인증서 有, persistent, IdP 개시 허용, SLO 有
SP_SIGNED = "https://sp-signed.example.test/meta"  # 서명된 요청 필수
SP_B = "https://sp-b.example.test/metadata"        # 인증서 無, emailAddress, IdP 개시 불허, SLO 無

_WORK = Path(tempfile.mkdtemp(prefix="ws-sso-test-"))


def _make_keypair(name: str) -> tuple[Path, Path, str]:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subject = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, name)])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(subject)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(days=1))
        .not_valid_after(now + dt.timedelta(days=30))
        .sign(key, hashes.SHA256())
    )
    key_path = _WORK / f"{name}.key"
    cert_path = _WORK / f"{name}.crt"
    key_path.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    pem = cert.public_bytes(serialization.Encoding.PEM).decode("ascii")
    cert_path.write_text(pem, encoding="ascii")
    return key_path, cert_path, pem


SP_KEYS = {
    SP_A: _make_keypair("sp-a"),
    SP_SIGNED: _make_keypair("sp-signed"),
    SP_B: _make_keypair("sp-b"),  # IdP 에는 등록하지 않는다(서명 없는 SP)
}

SPS_JSON = {
    SP_A: {
        "acs_url": "https://sp-a.example.test/acs",
        "slo_url": "https://sp-a.example.test/slo",
        "cert": SP_KEYS[SP_A][2],
        "name_id_format": "persistent",
        "allow_idp_initiated": True,
        "display_name": "SP <A> & \"test\"",
    },
    SP_SIGNED: {
        "acs_url": "https://sp-signed.example.test/acs",
        "cert": SP_KEYS[SP_SIGNED][2],
        "want_authn_requests_signed": True,
        "name_id_format": "unspecified",
    },
    SP_B: {
        "acs_url": "https://sp-b.example.test/acs",
        "name_id_format": "emailAddress",
    },
}

os.environ["SECRET_KEY"] = SECRET
os.environ["PUBLIC_URL"] = IDP_BASE
os.environ["SSO_DATA_DIR"] = str(_WORK / "idp-data")
os.environ["SAML_SPS_JSON"] = json.dumps(SPS_JSON)
# 접속하지 않는 주소. 비밀번호는 기동 전 비밀값 검사(app/secret_guard.py)의 길이 기준을 충족하는 임의 값이다.
os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://unused:x7Qp2Lm9Vr4Tn8Ks@127.0.0.1:1/unused")

# Windows 로컬 실행 보정: NamedTemporaryFile(delete=True) 는 O_TEMPORARY 로 열리므로 xmlsec1 하위
# 프로세스가 동일 파일을 열 수 없다. 테스트에서만 delete_on_close=False 로 변경한다(컨테이너는 Linux).
if os.name == "nt":
    import saml2.sigver as _sigver

    _sigver.NamedTemporaryFile = functools.partial(tempfile.NamedTemporaryFile, delete_on_close=False)

from itsdangerous import TimestampSigner, URLSafeTimedSerializer  # noqa: E402

from app import identity  # noqa: E402
from app.identity import Identity, get_db  # noqa: E402
from app.main import app  # noqa: E402

USER = Identity(
    id="11111111-2222-3333-4444-555555555555",
    username="alice",
    display_name="Alice <Kim>",
    email="alice@example.test",
    is_admin=True,
    is_active=True,
)
TOKEN_VERSION = 3


def make_cookie(*, age: int = 0, tv: int = TOKEN_VERSION, **extra) -> str:
    """backend 와 동일한 방식의 ws_session 쿠키. age 초만큼 과거(음수면 미래)에 서명한 것으로 생성한다."""

    class _Signer(TimestampSigner):
        def get_timestamp(self) -> int:
            return int(time.time()) - age

    s = URLSafeTimedSerializer(SECRET, signer=_Signer)
    return s.dumps({"user_id": USER.id, "tv": tv, "sid": "sid-1", **extra})


@pytest.fixture
def registry() -> dict:
    """관리 화면의 등록부와 설정 — rows 는 sso_apps 행, settings 는 system_settings 값, groups 는 사용자의 그룹 id."""
    return {"rows": [], "settings": {}, "groups": set()}


@pytest.fixture(autouse=True)
def _fake_backend(monkeypatch, registry):
    from app import saml_router
    async def fake_get_user_by_id(db, user_id):
        return (USER, TOKEN_VERSION) if user_id == USER.id else None

    async def fake_group_names(db, user_id):
        return ["Admin", "staff", "운영팀"] if user_id == USER.id else []

    async def fake_db():
        yield None

    async def fake_registry(db):
        return registry["rows"]

    async def fake_setting(db, key):
        return registry["settings"].get(key)

    async def fake_group_ids(db, user_id):
        return registry["groups"]

    monkeypatch.setattr(identity, "get_saml_registry", fake_registry)
    monkeypatch.setattr(identity, "get_system_setting", fake_setting)
    monkeypatch.setattr(identity, "get_group_ids", fake_group_ids)
    monkeypatch.setattr(saml_router, "REFRESH_SECONDS", 0)
    saml_router.reset_idp()

    monkeypatch.setattr(identity, "get_user_by_id", fake_get_user_by_id)
    monkeypatch.setattr(identity, "get_group_names", fake_group_names)
    app.dependency_overrides[get_db] = fake_db
    yield
    app.dependency_overrides.clear()


@pytest.fixture
def client():
    from fastapi.testclient import TestClient

    with TestClient(app, base_url=IDP_BASE, follow_redirects=False) as c:
        yield c


def sp_client(entity_id: str, *, sign_requests: bool = False, metadata_xml: str):
    """테스트용 pysaml2 SP."""
    from saml2 import BINDING_HTTP_POST, BINDING_HTTP_REDIRECT
    from saml2.client import Saml2Client
    from saml2.config import SPConfig

    from app.config import settings

    key_path, cert_path, _ = SP_KEYS.get(entity_id) or SP_KEYS[SP_B]
    base = entity_id.rsplit("/", 1)[0]
    conf = {
        "entityid": entity_id,
        "xmlsec_binary": settings.xmlsec_binary or None,
        "key_file": str(key_path),
        "cert_file": str(cert_path),
        "metadata": {"inline": [metadata_xml]},
        "allow_unknown_attributes": True,
        "accepted_time_diff": 60,
        "service": {
            "sp": {
                "endpoints": {
                    "assertion_consumer_service": [(f"{base}/acs", BINDING_HTTP_POST)],
                    "single_logout_service": [
                        (f"{base}/slo", BINDING_HTTP_REDIRECT),
                        (f"{base}/slo", BINDING_HTTP_POST),
                    ],
                },
                "authn_requests_signed": sign_requests,
                "logout_requests_signed": True,
                "want_response_signed": True,
                "want_assertions_signed": True,
                "allow_unsolicited": True,
            }
        },
    }
    cfg = SPConfig()
    cfg.load(conf)
    return Saml2Client(config=cfg)
