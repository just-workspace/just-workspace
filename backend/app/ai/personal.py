"""개인 AI 제공자 전용 접속 대상 검증과 주소 고정."""

import asyncio
import ipaddress
import re
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from app.mcp.filetools import safe_fetch

INVALID = "허용되지 않은 개인 AI 제공자 주소입니다"
FAILED = "개인 AI 제공자 요청에 실패했습니다"


def _authority(host: str, port: int) -> str:
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def normalize_allowlist(values: list[str]) -> list[str]:
    result = set()
    for raw in values:
        value = raw.strip().lower()
        try:
            parts = urlsplit("//" + value)
            host, port = parts.hostname, parts.port
            if (not host or not port or value != _authority(host, port)
                    or not re.fullmatch(r"[a-z0-9.:-]+", host)):
                raise ValueError
        except ValueError:
            raise ValueError("개인 AI 허용 목록은 호스트와 포트를 정확히 지정해야 합니다") from None
        result.add(value)
    return sorted(result)


@dataclass(frozen=True)
class Target:
    scheme: str
    host: str
    port: int
    ip: str | None

    async def pin(self, request: httpx.Request) -> None:
        url = request.url
        if (url.scheme, url.host, url.port or (443 if url.scheme == "https" else 80)) != (
            self.scheme, self.host, self.port
        ):
            raise ValueError(INVALID)
        # 기본 상용 제공자도 실제 호출 시에는 공인 주소만 사용한다.
        ip = self.ip or (await safe_fetch.resolve_public(self.host, self.port))[0]
        request.url = url.copy_with(host=ip)  # Host 헤더는 원래 URL 로 이미 설정되어 있다.
        request.extensions["sni_hostname"] = self.host


async def validate(base: str, allowed: list[str], *, builtin: bool = False) -> Target:
    try:
        p = urlsplit(base)
        host = p.hostname
        if (not host or len(base) > 2048 or p.scheme not in ("http", "https")
                or p.port == 0 or p.netloc.endswith(":") or p.username is not None
                or not re.fullmatch(r"[a-z0-9.:-]+", host) or host.endswith(".")
                or any(c in base for c in "?#\\%") or any(ord(c) <= 32 for c in base)
                or not re.fullmatch(r"(?:/[A-Za-z0-9._~-]+)*/?", p.path)
                or any(part in (".", "..") for part in p.path.split("/"))):
            raise ValueError
        port = p.port or (443 if p.scheme == "https" else 80)
        if _authority(host, port) in allowed:
            # 관리자 예외도 접속 대상은 한 번만 결정한다.
            ips = await asyncio.wait_for(safe_fetch._lookup(host, port), 5)
        else:
            safe_fetch.check_url(base)
            if builtin:
                return Target(p.scheme, host, port, None)
            ips = await safe_fetch.resolve_public(host, port)
        return Target(p.scheme, host, port, str(ipaddress.ip_address(ips[0])))
    except (ValueError, IndexError, OSError, safe_fetch.FetchError):
        raise ValueError(INVALID) from None
