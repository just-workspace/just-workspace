"""메일 서버 접속 경계.

두 가지를 한 곳에서 판정한다.

1. 마스터 인증(dovecot master user)은 "사용자 본인의 내장 메일함" 에서만 사용한다.
   판정 근거는 호스트 문자열이 아니라 `_builtin_account()` 가 메모리에서 생성한 객체에 부여한
   표식이다. DB 에서 조회한 계정 레코드나 요청 본문으로 생성한 객체에는 이 표식이 존재하지 않는다.
2. 사용자가 등록하는 외부 메일 계정은 내부망(서비스 이름·사설/루프백/링크로컬 대역)으로
   접속할 수 없다. 등록·수정 시 1회, 실제 접속 직전마다 1회 추가 확인한다(이미 저장된
   레코드·DNS 변경 대비).

사내망 메일 서버(예: 사내 Exchange)를 외부 계정으로 연결해야 하는 설치본은 관리자가
환경변수 `MAIL_PRIVATE_HOST_ALLOWLIST` 에 호스트 이름이나 CIDR 을 쉼표로 구분하여 지정한다.
내장 메일서버 이름은 허용 목록에 있어도 항상 거부한다.
"""
from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import socket
import ssl

from app.chat.link_preview import ip_allowed

# 표식 속성 이름. MailAccount 의 컬럼이 아니므로 DB·요청 본문으로는 생성되지 않는다.
_BUILTIN_MARK = "_jw_builtin_owner_email"

# 컨테이너 내부 서비스 이름(도커 compose 서비스·컨테이너 이름). 점 없는 단일 이름은 원래 거부되지만
# 허용 목록으로도 해제되지 않도록 별도로 정의한다.
_ALWAYS_DENIED = frozenset({
    "mailserver", "ws-mailserver", "mail", "dovecot", "postfix",
})
_INTERNAL_SUFFIXES = (".local", ".localhost", ".internal", ".lan", ".home.arpa", ".docker")


class MailHostRejected(ValueError):
    """외부 메일 계정의 호스트가 내부망을 가리킨다."""


# ── 1. 내장 메일함 마스터 인증 ──

def mark_builtin(account, owner_email: str) -> None:
    """`_builtin_account()` 만 호출한다. 해당 사용자 본인 주소로만 표식을 부여한다."""
    object.__setattr__(account, _BUILTIN_MARK, (owner_email or "").strip().lower())


def is_builtin(account) -> bool:
    """사용자 본인의 내장 메일함 객체인지 여부(마스터 인증 대상)."""
    owner = getattr(account, "__dict__", {}).get(_BUILTIN_MARK)
    if not owner:
        return False
    if not str(getattr(account, "id", "") or "").startswith("builtin-"):
        return False
    username = (getattr(account, "username", "") or "").strip().lower()
    email = (getattr(account, "email", "") or "").strip().lower()
    return username == owner and email == owner


def login_credentials(account, decrypt) -> tuple[str, str, bool]:
    """(로그인 사용자, 비밀번호, 내장 여부). oauth 계정에는 호출하지 않는다.

    내장 메일함이면서 마스터 자격이 설정된 경우에만 `user*master` 로그인을 생성한다.
    그 외에는 계정 레코드에 저장된 사용자 본인의 비밀번호를 사용한다.
    """
    from app.config import get_settings

    s = get_settings()
    if is_builtin(account) and s.dovecot_master_user and s.dovecot_master_password:
        return f"{account.username}*{s.dovecot_master_user}", s.dovecot_master_password, True
    return account.username, decrypt(account.password_encrypted), False


# ── 2. 외부 계정 호스트 검사 ──

def _allowlist() -> tuple[set[str], list]:
    raw = os.environ.get("MAIL_PRIVATE_HOST_ALLOWLIST", "") or ""
    names: set[str] = set()
    nets: list = []
    for item in (x.strip().lower() for x in raw.split(",")):
        if not item:
            continue
        try:
            nets.append(ipaddress.ip_network(item, strict=False))
        except ValueError:
            names.add(item.rstrip("."))
    return names, nets


def _resolve(host: str, port: int) -> list[str]:
    infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    return list(dict.fromkeys(i[4][0] for i in infos))


def check_external_host(host: str | None, port: int | None) -> str:
    """외부 메일 계정의 접속 허용 호스트 여부 검사. 불허 시 MailHostRejected.

    - 점 없는 단일 이름(도커 서비스명 등)·localhost·내부 접미사 거부
    - DNS 조회 결과 주소가 하나라도 공인 주소가 아니면 거부(허용 목록 예외)
    - 조회되지 않는 이름도 거부

    통과하면 실제 접속에 쓸 숫자 주소를 반환한다 — 접속 시 이름을 다시 풀지 않아 DNS 리바인딩(검사와 접속
    사이에 주소를 바꾸는 공격)을 막는다(SEC-03).
    """
    h = (host or "").strip().lower().rstrip(".")
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    if not h or "%" in h or len(h) > 253 or any(c in h for c in "/\\@ \t\r\n"):
        raise MailHostRejected("invalid")
    if h in _ALWAYS_DENIED:
        raise MailHostRejected("internal")

    names, nets = _allowlist()
    is_ip = True
    try:
        ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        is_ip = False

    if not is_ip:
        if h == "localhost" or "." not in h or h.endswith(_INTERNAL_SUFFIXES):
            if h not in names:
                raise MailHostRejected("internal")
        try:
            ips = _resolve(h, int(port or 0))
        except (socket.gaierror, OSError, UnicodeError):
            raise MailHostRejected("dns")
    else:
        ips = [h]
    if not ips:
        raise MailHostRejected("dns")

    for ip in ips:
        if ip_allowed(ip):
            continue
        if h in names:
            continue
        try:
            addr = ipaddress.ip_address(ip.split("%", 1)[0])
        except ValueError:
            raise MailHostRejected("internal")
        if any(addr in n for n in nets if n.version == addr.version) and not addr.is_loopback \
                and not addr.is_unspecified:
            continue
        raise MailHostRejected("internal")
    return str(ipaddress.ip_address(ips[0]))


async def check_external_host_async(host: str | None, port: int | None) -> str:
    return await asyncio.to_thread(check_external_host, host, port)


async def ensure_account_hosts(account) -> tuple[str, str]:
    """실제 접속 직전 검사 — (수신 주소, 발신 주소)를 반환하며 소켓에는 이 주소를 그대로 넘긴다.
    내장 메일함은 원래 호스트 이름을, 외부 계정은 검사를 통과한 숫자 주소를 돌려준다."""
    return await asyncio.to_thread(ensure_account_hosts_sync, account)


def ensure_account_hosts_sync(account) -> tuple[str, str]:
    if is_builtin(account):
        return account.imap_host, account.smtp_host
    return (check_external_host(account.imap_host, account.imap_port),
            check_external_host(account.smtp_host, account.smtp_port))


def external_tls_context(host: str) -> ssl.SSLContext:
    """숫자 주소로 접속하는 라이브러리에도 원래 인증서 이름을 전달한다. 연결별 컨텍스트만 사용한다."""
    ctx = ssl.create_default_context()
    hostname = host.strip().strip("[]").rstrip(".")
    wrap_bio, wrap_socket = ctx.wrap_bio, ctx.wrap_socket

    def tls_bio(incoming, outgoing, server_side=False, server_hostname=None, **kwargs):
        return wrap_bio(incoming, outgoing, server_side=server_side, server_hostname=hostname, **kwargs)

    def tls_socket(sock, server_side=False, do_handshake_on_connect=True, suppress_ragged_eofs=True,
                   server_hostname=None, **kwargs):
        return wrap_socket(sock, server_side=server_side, do_handshake_on_connect=do_handshake_on_connect,
                           suppress_ragged_eofs=suppress_ragged_eofs, server_hostname=hostname, **kwargs)

    ctx.wrap_bio = tls_bio       # asyncio (IMAP·SMTP, STARTTLS 포함)
    ctx.wrap_socket = tls_socket  # poplib
    return ctx


# 연결 시험 결과 문구 — 상대 서버의 응답 원문(배너·오류 줄)은 사용자에게 돌려주지 않는다.
CONN_AUTH_FAILED = "인증에 실패했습니다(아이디·비밀번호 또는 앱 비밀번호를 확인하십시오)"
CONN_TLS_FAILED = "보안 연결(TLS)에 실패했습니다(인증서·보안 방식을 확인하십시오)"
CONN_TIMEOUT = "서버 응답 시간이 초과되었습니다"
CONN_FAILED = "서버에 연결할 수 없습니다(주소·포트·보안 방식을 확인하십시오)"


def connection_error(exc: Exception) -> str:
    """예외를 분류된 문구로 바꾼다. 원문 예외 문자열은 서버 로그에만 남긴다."""
    import poplib

    import aiosmtplib

    if isinstance(exc, MailHostRejected):
        return REJECT_MESSAGE
    logging.getLogger(__name__).info("mail connection test failed: %s: %.300s", type(exc).__name__, exc)
    if isinstance(exc, ssl.SSLError):
        return CONN_TLS_FAILED
    if isinstance(exc, (TimeoutError, asyncio.TimeoutError, aiosmtplib.SMTPTimeoutError)):
        return CONN_TIMEOUT
    if (isinstance(exc, aiosmtplib.SMTPAuthenticationError)
            or (isinstance(exc, poplib.error_proto) and str(exc).startswith("b'-ERR"))
            or str(exc).startswith("IMAP auth failed")):
        return CONN_AUTH_FAILED
    return CONN_FAILED


REJECT_MESSAGE = "이 메일 서버 주소는 사용할 수 없습니다(내부망 주소는 외부 메일 계정으로 등록할 수 없습니다)"
