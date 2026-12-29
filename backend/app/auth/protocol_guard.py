"""프로토콜 로그인(메일 IMAP·SMTP, LDAP bind)의 보호 장치.

메일서버(dovecot lua)와 ws-ldap 은 사용자 비밀번호를 내부 API(/api/internal/mail-auth,
/api/internal/verify-credentials)로 검증한다. 두 경로는 웹 로그인과 동일한 계정 비밀번호를 받으므로
웹 로그인과 동일한 정책을 적용한다. 적용하지 않으면 정책이 메일·LDAP 포트로 우회된다.

1. 호출 주체와 실제 접속자의 구분
   두 경로의 TCP 상대는 항상 메일서버·ws-ldap 컨테이너이다. 실제 접속 IP 와 로그인 이름은 호출자가
   헤더(CLIENT_IP_HEADER·LOGIN_HEADER)로 전달한다. 헤더는 내부 키를 보유한 호출자에게만 의미가 있다 —
   키 없이 위조한 요청은 401 로 종료되며, 위조한 값은 그 요청의 한도 버킷만 변경한다.

2. 속도 제한 키(rate_limit_key)
   (접속 IP, 로그인 이름) 단위로 집계한다. 컨테이너 IP 하나로 집계하면 전체 사용자가 한도 하나를 공유하여,
   외부에서 분당 수십 회의 실패만 전송해도 정상 사용자 전원의 메일 로그인이 차단된다.
   헤더가 없는 이전 버전의 호출자는 기존과 같이 TCP 상대 IP 로 집계한다.

3. 접속 IP 기준 실패 차단
   메일: 한 IP 에서 auth.protocol_ip_fail_limit 회(기본 20) 실패하면 그 시점부터
   auth.protocol_ip_block_minutes 분 동안 해당 IP 의 메일 로그인을 검증하지 않고 일시 오류로 응답한다.
   LDAP: auth.ldap_ip_fail_limit(기본 0 = 사용 안 함). LDAP 접속 IP 는 대개 여러 사용자를 대리하는 응용
   서버이므로 기본으로 비활성이다. 비밀번호 분사 공격 대비가 필요하면 관리자가 활성화한다.
   브리지 게이트웨이(<망>.1)는 제외한다 — Docker Desktop 등 SNAT 환경에서는 모든 외부 접속이 이 주소 하나로
   표시되므로, 차단하면 전체 사용자의 메일 로그인이 중단된다.

4. 계정 기준 잠금
   웹 로그인과 동일한 security_policy.check_lockout/record_failure 를 사용한다(관리자 정책 auth.lockout_enabled).
   집계 키는 사용자명이므로 웹 실패와 메일·LDAP 실패가 합산된다. IP 키는 사용하지 않는다(ip='') — 3번이 별도로
   집계하며, 응용 서버나 SNAT 주소 하나에 여러 사용자의 실패가 합산되어 전원이 잠기는 것을 방지한다.

5. 내부 주소 예외(trusted)
   workspace 브리지 망(JW_NET_PREFIX, 기본 172.28.0)과 loopback 의 요청은 차단·잠금의 집계·판정에서 제외한다.
   backend 는 웹메일 접속(마스터 사용자)과 시스템 메일 제출을 이 경로로 수행한다. 브리지 게이트웨이는 외부 접속이
   그 주소로 표시될 수 있으므로 예외에 포함하지 않는다.

6. 계정 비밀번호 허용 판정(account_password_permitted)
   2단계 인증 필수 정책 대상이면서 OTP 앱이 없는 계정은 계정 비밀번호를 받지 않는다. 웹은 등록 화면으로
   이동시키나 메일·LDAP 은 그럴 수 없으므로 앱 비밀번호만 허용한다. Duo 적용 대상도 같다 — 메일·LDAP 은 Duo 를 거칠 수
   없으므로, 웹 로그인이 Duo 를 요구하는 계정(app/auth/mfa.py)의 계정 비밀번호를 거부한다. 웹에서 비밀번호 로그인이 차단된
   계정(app/auth/external_idp.local_password_state)도 거부한다.
"""

from __future__ import annotations

import hashlib
import ipaddress
import logging
import os

from slowapi.util import get_remote_address

logger = logging.getLogger(__name__)

CLIENT_IP_HEADER = "X-Auth-Client-IP"
LOGIN_HEADER = "X-Auth-Login"


def client_ip(request) -> str:
    """호출자가 전달한 실제 접속 IP. IP 형식이 아니면 빈 문자열."""
    raw = (request.headers.get(CLIENT_IP_HEADER) or "").strip()
    if not raw:
        return ""
    try:
        addr = ipaddress.ip_address(raw.split("%", 1)[0])
    except ValueError:
        return ""
    return str(getattr(addr, "ipv4_mapped", None) or addr)


def _login(request) -> str:
    return (request.headers.get(LOGIN_HEADER) or "").strip().lower()[:320]


def rate_limit_key(request) -> str:
    """slowapi 키 — (접속 IP, 로그인 이름). 헤더가 없으면 TCP 상대 IP."""
    ip = client_ip(request)
    login = _login(request)
    if not ip and not login:
        return get_remote_address(request)
    digest = hashlib.sha256(login.encode()).hexdigest()[:16]
    return f"protocol:{ip or get_remote_address(request)}:{digest}"


# ── 내부 주소 ─────────────────────────────────────────────


def _bridge() -> tuple[ipaddress.IPv4Network, ipaddress.IPv4Address]:
    """workspace 브리지 망과 게이트웨이 주소(docker-compose.yml 의 JW_NET_PREFIX)."""
    prefix = (os.environ.get("JW_NET_PREFIX") or "172.28.0").strip()
    try:
        net = ipaddress.IPv4Network(f"{prefix}.0/24")
    except ValueError:
        logger.warning("[protocol-guard] 잘못된 JW_NET_PREFIX 무시: %r", prefix)
        net = ipaddress.IPv4Network("172.28.0.0/24")
    return net, net.network_address + 1


def is_gateway(ip: str) -> bool:
    return ip == str(_bridge()[1])


def trusted(ip: str) -> bool:
    """차단·잠금에서 제외하는 내부 주소 여부(loopback, 브리지 망 − 게이트웨이)."""
    if not ip:
        return False
    try:
        addr = ipaddress.ip_address(ip)
    except ValueError:
        return False
    if addr.is_loopback:
        return True
    net, gateway = _bridge()
    return addr in net and addr != gateway


# ── 접속 IP 기준 실패 차단 ────────────────────────────────

_KINDS = {
    # 종류: (한도 정책 키, Redis 키 접두)
    "mail": ("protocol_ip_fail_limit", "protocol:ipfail:"),
    "ldap": ("ldap_ip_fail_limit", "protocol:ldapfail:"),
}


def _limit(pol: dict, kind: str, ip: str) -> int:
    """이 IP 에 적용할 한도. 0 = 적용 안 함(사용 안 함·IP 미상·내부 주소·게이트웨이)."""
    if not ip or trusted(ip) or is_gateway(ip):
        return 0
    try:
        return max(0, int(pol.get(_KINDS[kind][0]) or 0))
    except (TypeError, ValueError):
        return 0


async def ip_blocked(pol: dict, ip: str, kind: str = "mail") -> int:
    """차단 중이면 남은 초, 아니면 0. Redis 장애 시 0(fail-open)."""
    limit = _limit(pol, kind, ip)
    if not limit:
        return 0
    from app.auth import security_policy

    key = _KINDS[kind][1] + ip
    try:
        r = await security_policy._redis()
        if int(await r.get(key) or 0) >= limit:
            return max(1, int(await r.ttl(key) or 1))
    except Exception as e:  # noqa: BLE001
        logger.debug("[protocol-guard] check failed (fail-open): %s", e)
    return 0


async def record_ip_failure(pol: dict, ip: str, kind: str = "mail") -> None:
    """실패 1회를 집계한다. 한도에 도달하면 만료를 차단 시간 전체로 재설정한다."""
    limit = _limit(pol, kind, ip)
    if not limit:
        return
    from app.auth import security_policy

    ttl = int(pol.get("protocol_ip_block_minutes") or 15) * 60
    key = _KINDS[kind][1] + ip
    try:
        r = await security_policy._redis()
        n = int(await r.incr(key))
        if n == 1 or n >= limit or int(await r.ttl(key) or -1) < 0:
            await r.expire(key, ttl)
        if n == limit:
            logger.warning("[protocol-guard] %s 로그인 실패 %d회 — IP %s 를 %d분 차단", kind, limit, ip, ttl // 60)
    except Exception as e:  # noqa: BLE001
        logger.debug("[protocol-guard] record failed: %s", e)


# ── 계정 비밀번호 허용 판정 ───────────────────────────────


async def account_password_permitted(db, pol: dict, user) -> bool:
    """계정(워크스페이스) 비밀번호로 프로토콜 로그인을 허용하는지 여부. 앱 비밀번호는 이 판정과 무관하다.

    Duo 필수(mode=required): 거부한다. Duo 에 연결할 수 없고 OTP 앱이 있으면 웹과 같이 비밀번호와 OTP 를 허용한다. 장애 시 정책이
    '통과'이더라도 OTP 앱이 없는 계정은 거부한다.
    Duo 선택(mode=optional): OTP 앱이 있으면 OTP 로 허용한다. 없으면 본인이 Duo 를 선택한 경우에만 거부한다.
    """
    from app.auth import duo, external_idp, security_policy

    if await external_idp.local_password_state(db, user) == "blocked":
        return False
    if security_policy.totp_setup_required(pol, user):
        return False
    cfg = await duo.get_config(db, reveal=True)
    if not await duo.applies(db, user, cfg):
        return True
    if cfg["mode"] == "required":
        return bool(user.totp_secret) and not await duo.healthy(cfg)
    return bool(user.totp_secret) or user.mfa_method != "duo"
