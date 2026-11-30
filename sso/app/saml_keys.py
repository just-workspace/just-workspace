"""SAML IdP 서명 키·인증서.

최초 기동 시 RSA 2048 키와 자체 서명 X.509 인증서(유효기간 10년)를 SSO_DATA_DIR 에
생성하고, 이후에는 그대로 재사용한다. 기동할 때마다 키를 새로 생성하면 SP 에 등록된
인증서와 일치하지 않게 되어 모든 SP 의 로그인이 중단된다.

SAML 에서 IdP 인증서는 신뢰 사슬이 아니라 **메타데이터로 교환한 공개키 고정**에 사용된다.
따라서 공인 CA 인증서가 필요하지 않으며, 대부분의 SP 는 유효기간도 검사하지 않는다.
키 교체는 파일을 삭제하고 재기동한 후 각 SP 에 새 메타데이터를 재등록하는 절차로 수행한다.
"""

from __future__ import annotations

import datetime as dt
import logging
import os
from pathlib import Path
from urllib.parse import urlparse

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID

logger = logging.getLogger(__name__)

KEY_FILE = "saml-idp.key"
CERT_FILE = "saml-idp.crt"
CERT_VALID_DAYS = 3650


def _write_private(path: Path, data: bytes) -> None:
    """개인키를 0600 으로 기록한다. 임시 파일을 생성한 후 교체하여 일부만 기록된 파일을 남기지 않는다."""
    tmp = path.with_name(path.name + ".tmp")
    try:
        tmp.unlink()
    except FileNotFoundError:
        pass
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as f:
        f.write(data)
    os.replace(tmp, path)
    _restrict(path)


def _restrict(path: Path) -> None:
    try:
        os.chmod(path, 0o600)
    except OSError:  # Windows 등 권한 비트를 지원하지 않는 환경
        pass


def _build_cert(key: rsa.RSAPrivateKey, common_name: str) -> bytes:
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name[:64] or "ws-sso")])
    now = dt.datetime.now(dt.timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=CERT_VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.KeyUsage(
                digital_signature=True, content_commitment=False, key_encipherment=False,
                data_encipherment=False, key_agreement=False, key_cert_sign=False,
                crl_sign=False, encipher_only=False, decipher_only=False,
            ),
            critical=True,
        )
        .sign(key, hashes.SHA256())
    )
    return cert.public_bytes(serialization.Encoding.PEM)


def ensure_keypair(data_dir: str | Path, public_url: str) -> tuple[Path, Path]:
    """키·인증서 경로를 반환한다. 없으면 생성한다.

    - 키가 없으면 키와 인증서를 모두 새로 생성한다(인증서만 남은 경우도 덮어쓴다).
    - 키는 있고 인증서만 없으면 기존 키로 인증서를 재생성한다(공개키는 변경되지 않는다).
    """
    base = Path(data_dir)
    base.mkdir(parents=True, exist_ok=True)
    key_path = base / KEY_FILE
    cert_path = base / CERT_FILE
    common_name = urlparse(public_url).hostname or "ws-sso"

    if key_path.exists():
        _restrict(key_path)
        key = serialization.load_pem_private_key(key_path.read_bytes(), password=None)
        if not isinstance(key, rsa.RSAPrivateKey):
            raise RuntimeError(f"{key_path} 는 RSA 개인키가 아닙니다")
        if not cert_path.exists():
            logger.warning("SAML 인증서가 없어 기존 키로 다시 생성합니다: %s", cert_path)
            cert_path.write_bytes(_build_cert(key, common_name))
        return key_path, cert_path

    logger.warning("SAML 서명 키가 없어 새로 생성합니다(각 SP 에 메타데이터를 다시 등록해야 합니다): %s", key_path)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    _write_private(
        key_path,
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        ),
    )
    cert_path.write_bytes(_build_cert(key, common_name))
    return key_path, cert_path


def cert_body(cert_path: str | Path) -> str:
    """PEM 에서 머리·꼬리줄을 제거한 base64 본문(메타데이터의 X509Certificate 값)."""
    lines = Path(cert_path).read_text(encoding="ascii").strip().splitlines()
    return "".join(ln for ln in lines if not ln.startswith("-----"))
