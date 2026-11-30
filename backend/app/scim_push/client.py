"""SCIM 2.0 HTTP 클라이언트(RFC 7643 자원 형식, RFC 7644 프로토콜).

- Content-Type·Accept 는 application/scim+json, 인증은 Authorization: Bearer.
- 요청 하나의 제한 시간은 15초, 응답 본문은 1 MiB 까지만 읽는다.
- 리다이렉트는 따르지 않는다(3xx 는 오류). 다른 호스트로 토큰이 건너가는 일을 막는다.
- 429·5xx·연결 오류는 최대 3회까지 물러났다가 다시 시도한다(Retry-After 존중, 30초 상한).
- 고정 IP(pin_ip)가 있으면 그 주소로 직접 접속하고 Host 헤더·TLS SNI 는 원래 이름을 쓴다(인증서 검증도 원래 이름).
- 오류 문구에 토큰이 섞여 나가지 않도록 지운다.
"""
from __future__ import annotations

import asyncio
import json
from typing import Any
from urllib.parse import urlsplit, urlunsplit

import httpx

SCIM_CT = "application/scim+json"
USER_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:User"
GROUP_SCHEMA = "urn:ietf:params:scim:schemas:core:2.0:Group"
PATCH_SCHEMA = "urn:ietf:params:scim:api:messages:2.0:PatchOp"

TIMEOUT = 15.0
MAX_BYTES = 1024 * 1024
MAX_ATTEMPTS = 3
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
MAX_RETRY_AFTER = 30.0
USER_AGENT = "JustWorkspace-SCIM/1.0"

# 테스트가 바꿔 끼운다(물러나기 대기를 없앤다)
_sleep = asyncio.sleep


class ScimError(Exception):
    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


class ScimNotFound(ScimError):
    pass


class ScimConflict(ScimError):
    pass


def _default_transport() -> httpx.AsyncBaseTransport:
    """테스트가 바꿔 끼운다(MockTransport)."""
    return httpx.AsyncHTTPTransport(retries=0)


def filter_eq(attr: str, value: str) -> str:
    """SCIM 필터 `attr eq "value"` — 값은 JSON 문자열 규칙으로 이스케이프한다(RFC 7644 §3.4.2.2)."""
    return f"{attr} eq {json.dumps(value, ensure_ascii=False)}"


class ScimClient:
    def __init__(self, base_url: str, token: str, *, pin_ip: str | None = None,
                 transport: httpx.AsyncBaseTransport | None = None, timeout: float = TIMEOUT):
        self.base_url = base_url.rstrip("/")
        self._token = token or ""
        self._pin_ip = pin_ip
        parts = urlsplit(self.base_url)
        self._scheme = parts.scheme
        self._host = (parts.hostname or "").rstrip(".")
        self._port = parts.port
        self._client = httpx.AsyncClient(
            transport=transport or _default_transport(),
            trust_env=False,
            follow_redirects=False,
            timeout=httpx.Timeout(timeout),
        )

    async def __aenter__(self) -> "ScimClient":
        return self

    async def __aexit__(self, *exc) -> None:
        await self.aclose()

    async def aclose(self) -> None:
        await self._client.aclose()

    # ── 저수준 ─────────────────────────────────────────────
    def _url(self, path: str) -> str:
        url = self.base_url + path
        if not self._pin_ip:
            return url
        p = urlsplit(url)
        host = f"[{self._pin_ip}]" if ":" in self._pin_ip else self._pin_ip
        netloc = host + (f":{self._port}" if self._port else "")
        return urlunsplit((p.scheme, netloc, p.path, p.query, ""))

    def _headers(self) -> dict[str, str]:
        h = {
            "Accept": SCIM_CT,
            "Authorization": f"Bearer {self._token}",
            "User-Agent": USER_AGENT,
        }
        if self._pin_ip:
            host = self._host if ":" not in self._host else f"[{self._host}]"
            h["Host"] = host + (f":{self._port}" if self._port else "")
        return h

    def _scrub(self, text: str) -> str:
        if self._token and self._token in text:
            text = text.replace(self._token, "***")
        return text

    async def _send_once(self, method: str, path: str, params: dict | None, body: Any) -> tuple[int, Any, httpx.Headers]:
        headers = self._headers()
        content = None
        if body is not None:
            content = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = SCIM_CT
        ext = {"sni_hostname": self._host} if (self._pin_ip and self._scheme == "https") else {}
        req = self._client.build_request(method, self._url(path), params=params, headers=headers,
                                         content=content, extensions=ext)
        resp = await self._client.send(req, stream=True)
        try:
            buf = bytearray()
            async for chunk in resp.aiter_bytes():
                buf.extend(chunk)
                if len(buf) > MAX_BYTES:
                    raise ScimError(f"{method} {path}: 응답이 너무 큽니다(상한 {MAX_BYTES} bytes)", resp.status_code)
        finally:
            await resp.aclose()
        data: Any = None
        if buf:
            try:
                data = json.loads(bytes(buf).decode("utf-8", errors="replace"))
            except ValueError:
                data = bytes(buf[:300]).decode("utf-8", errors="replace")
        return resp.status_code, data, resp.headers

    def _retry_delay(self, attempt: int, headers: httpx.Headers | None) -> float:
        delay = float(2 ** (attempt - 1))  # 1, 2
        if headers is not None:
            ra = headers.get("retry-after")
            if ra and ra.strip().isdigit():
                delay = float(int(ra.strip()))
        return min(max(delay, 0.0), MAX_RETRY_AFTER)

    async def request(self, method: str, path: str, *, params: dict | None = None, body: Any = None) -> tuple[int, Any]:
        """요청 하나(재시도 포함). 3xx 는 ScimError, 그 밖의 상태는 그대로 돌려준다."""
        last_err: str = ""
        for attempt in range(1, MAX_ATTEMPTS + 1):
            headers = None
            try:
                status, data, headers = await self._send_once(method, path, params, body)
            except ScimError:
                raise
            except httpx.TimeoutException:
                last_err = f"{method} {path}: 응답 시간이 지났습니다({int(TIMEOUT)}초)"
                status, data = None, None
            except httpx.HTTPError as e:
                last_err = self._scrub(f"{method} {path}: 연결 실패 {e.__class__.__name__}: {e}")
                status, data = None, None
            if status is not None:
                if 300 <= status < 400:
                    raise ScimError(f"{method} {path}: 리다이렉트(HTTP {status})는 따르지 않습니다 — 기본 주소를 확인하십시오", status)
                if status not in RETRY_STATUSES:
                    return status, data
                last_err = self.describe(method, path, status, data)
            if attempt < MAX_ATTEMPTS:
                await _sleep(self._retry_delay(attempt, headers))
        raise ScimError(last_err or f"{method} {path}: 실패", None)

    def describe(self, method: str, path: str, status: int, data: Any) -> str:
        detail = ""
        if isinstance(data, dict):
            detail = str(data.get("detail") or data.get("scimType") or "")
        elif isinstance(data, str):
            detail = data
        detail = self._scrub(detail.strip())[:300]
        return f"{method} {path} → HTTP {status}" + (f": {detail}" if detail else "")

    def _fail(self, method: str, path: str, status: int, data: Any) -> ScimError:
        msg = self.describe(method, path, status, data)
        if status == 404:
            return ScimNotFound(msg, status)
        if status == 409:
            return ScimConflict(msg, status)
        return ScimError(msg, status)

    @staticmethod
    def _remote_id(data: Any, method: str, path: str) -> str:
        if isinstance(data, dict) and data.get("id"):
            return str(data["id"])
        raise ScimError(f"{method} {path}: 응답에 id 가 없습니다")

    # ── 조회 ─────────────────────────────────────────────
    async def service_provider_config(self) -> Any:
        status, data = await self.request("GET", "/ServiceProviderConfig")
        if status >= 300:
            raise self._fail("GET", "/ServiceProviderConfig", status, data)
        return data

    async def list_users(self, count: int = 1) -> Any:
        status, data = await self.request("GET", "/Users", params={"count": str(count)})
        if status >= 300:
            raise self._fail("GET", "/Users", status, data)
        return data

    async def _find(self, path: str, attr: str, value: str) -> dict | None:
        """필터로 한 건 찾기. 필터를 지원하지 않는 서버(400·404·501)는 None."""
        status, data = await self.request("GET", path, params={"filter": filter_eq(attr, value), "count": "2"})
        if status in (400, 404, 405, 501):
            return None
        if status >= 300:
            raise self._fail("GET", path, status, data)
        resources = (data or {}).get("Resources") if isinstance(data, dict) else None
        for r in resources or []:
            if isinstance(r, dict) and str(r.get(attr, "")).lower() == value.lower() and r.get("id"):
                return r
        return None

    async def find_user(self, username: str) -> dict | None:
        return await self._find("/Users", "userName", username)

    async def find_group(self, display_name: str) -> dict | None:
        return await self._find("/Groups", "displayName", display_name)

    # ── 사용자 ─────────────────────────────────────────────
    async def create_user(self, payload: dict) -> str:
        status, data = await self.request("POST", "/Users", body=payload)
        if status >= 300:
            raise self._fail("POST", "/Users", status, data)
        return self._remote_id(data, "POST", "/Users")

    async def replace_user(self, remote_id: str, payload: dict) -> None:
        """PUT 으로 전체 교체. 405·501 이면 PATCH replace 로 다시 보낸다."""
        path = f"/Users/{remote_id}"
        status, data = await self.request("PUT", path, body={**payload, "id": remote_id})
        if status in (405, 501):
            value = {k: v for k, v in payload.items() if k != "schemas"}
            body = {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "replace", "value": value}]}
            status, data = await self.request("PATCH", path, body=body)
            if status >= 300:
                raise self._fail("PATCH", path, status, data)
            return
        if status >= 300:
            raise self._fail("PUT", path, status, data)

    async def deactivate_user(self, remote_id: str) -> None:
        path = f"/Users/{remote_id}"
        body = {"schemas": [PATCH_SCHEMA], "Operations": [{"op": "replace", "path": "active", "value": False}]}
        status, data = await self.request("PATCH", path, body=body)
        if status >= 300:
            raise self._fail("PATCH", path, status, data)

    async def delete_user(self, remote_id: str) -> None:
        path = f"/Users/{remote_id}"
        status, data = await self.request("DELETE", path)
        if status >= 300 and status != 404:
            raise self._fail("DELETE", path, status, data)

    # ── 그룹 ─────────────────────────────────────────────
    async def create_group(self, payload: dict) -> str:
        status, data = await self.request("POST", "/Groups", body=payload)
        if status >= 300:
            raise self._fail("POST", "/Groups", status, data)
        return self._remote_id(data, "POST", "/Groups")

    async def update_group(self, remote_id: str, payload: dict) -> None:
        """PATCH 로 displayName·members 교체. 405·501 이면 PUT 으로 전체 교체."""
        path = f"/Groups/{remote_id}"
        body = {"schemas": [PATCH_SCHEMA], "Operations": [
            {"op": "replace", "path": "displayName", "value": payload["displayName"]},
            {"op": "replace", "path": "members", "value": payload.get("members", [])},
        ]}
        status, data = await self.request("PATCH", path, body=body)
        if status in (405, 501):
            status, data = await self.request("PUT", path, body={**payload, "id": remote_id})
            if status >= 300:
                raise self._fail("PUT", path, status, data)
            return
        if status >= 300:
            raise self._fail("PATCH", path, status, data)

    async def delete_group(self, remote_id: str) -> None:
        path = f"/Groups/{remote_id}"
        status, data = await self.request("DELETE", path)
        if status >= 300 and status != 404:
            raise self._fail("DELETE", path, status, data)
