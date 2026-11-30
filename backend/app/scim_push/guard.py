"""SCIM 대상 기본 주소 검사 — SSRF 방지.

규칙:
  * https 만 허용한다. 예외로 http://localhost·127.0.0.1·[::1] 은 시험용으로 허용하되, 루프백이므로
    SCIM_ALLOW_INTERNAL_TARGETS 가 켜져 있어야 통과한다.
  * 주소 안 계정정보(user:pass@)·쿼리·조각은 거부한다.
  * SCIM_ALLOW_INTERNAL_TARGETS 가 꺼져 있으면(기본) 내부 이름(점 없는 이름·.local·.internal 등)과
    사설·루프백·링크로컬·예약 대역으로 풀리는 이름을 거부한다. 판정은 app.mcp.filetools.safe_fetch 의
    blocked_reason·resolve_public 을 그대로 쓴다(이름 해석 결과 중 하나라도 막히면 거부).
  * 검사한 주소로 직접 접속하도록 고정 IP 를 돌려준다(DNS 재바인딩 대응). 내부 허용 시에는 고정하지 않는다.
"""
from __future__ import annotations

import ipaddress
from urllib.parse import urlsplit, urlunsplit

from app.config import get_settings
from app.mcp.filetools import safe_fetch

_LOCAL_HTTP_HOSTS = ("localhost", "127.0.0.1", "::1")


class TargetUrlError(ValueError):
    """기본 주소가 규칙에 맞지 않는다. 메시지는 관리자에게 그대로 보인다."""


def allow_internal() -> bool:
    return bool(get_settings().scim_allow_internal_targets)


def normalize_base_url(url: str) -> tuple[str, str, int, str]:
    """형식 검사 후 (정규화한 주소, 호스트, 포트, 스킴). 끝의 / 는 뗀다."""
    if not isinstance(url, str) or not url.strip():
        raise TargetUrlError("기본 주소가 비었습니다")
    url = url.strip()
    if len(url) > 500:
        raise TargetUrlError("기본 주소가 너무 깁니다(500자 이하)")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as e:
        raise TargetUrlError(f"기본 주소 형식이 잘못되었습니다: {e}") from None
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").rstrip(".").lower()
    if not host:
        raise TargetUrlError("기본 주소에 호스트가 없습니다")
    if parts.username is not None or parts.password is not None or "@" in (parts.netloc or ""):
        raise TargetUrlError("기본 주소 안에 계정 정보를 넣을 수 없습니다")
    if parts.query or parts.fragment:
        raise TargetUrlError("기본 주소에는 쿼리·조각(#)을 넣을 수 없습니다")
    if scheme == "http":
        if host not in _LOCAL_HTTP_HOSTS:
            raise TargetUrlError("https 주소만 쓸 수 있습니다(http 는 localhost 시험용만 허용)")
    elif scheme != "https":
        raise TargetUrlError("https 주소만 쓸 수 있습니다")
    port = port or (443 if scheme == "https" else 80)
    path = (parts.path or "").rstrip("/")
    netloc = parts.netloc
    return urlunsplit((scheme, netloc, path, "", "")), host, port, scheme


async def check_target(url: str) -> tuple[str, str | None]:
    """(정규화한 주소, 고정 IP 또는 None). 규칙 위반은 TargetUrlError.

    내부 허용이 꺼져 있으면 이름을 풀어 모든 주소가 공인인지 확인하고 첫 주소를 고정 IP 로 돌려준다.
    """
    norm, host, port, _scheme = normalize_base_url(url)
    if allow_internal():
        return norm, None
    try:
        ipaddress.ip_address(host)
        is_ip = True
    except ValueError:
        is_ip = False
    if not is_ip:
        if host in safe_fetch._BLOCKED_NAMES or host.endswith(safe_fetch._BLOCKED_SUFFIXES) or "." not in host:
            raise TargetUrlError(f"내부 이름은 SCIM 대상으로 쓸 수 없습니다({host}) — SCIM_ALLOW_INTERNAL_TARGETS 참고")
    else:
        reason = safe_fetch.blocked_reason(host)
        if reason:
            raise TargetUrlError(f"내부망 주소는 SCIM 대상으로 쓸 수 없습니다({host}: {reason}) — SCIM_ALLOW_INTERNAL_TARGETS 참고")
    try:
        addrs = await safe_fetch.resolve_public(host, port)
    except safe_fetch.FetchError as e:
        raise TargetUrlError(e.message) from None
    return norm, addrs[0]
