"""리디렉션 흐름(state)을 시작한 브라우저에 연결한다 — 계정 연결 CSRF 방지.

state 를 서버(서명값)로만 확인하면, 공격자가 시작한 동의 URL 이나 콜백 URL 을 피해자가 여는 것만으로 피해자의 외부 계정이
공격자 계정에 연결된다. 시작 응답에서 state 의 HMAC 을 HttpOnly 쿠키로 설정하고, 콜백에서 쿠키와 state 를 대조한다
(OAuth 2.0 Security BCP, RFC 9700 4.7절). 쿠키는 SameSite=Lax 이므로 제공자에서 복귀하는 최상위 GET 이동에 포함되며,
다른 브라우저에는 존재하지 않는다.

여러 탭에서 동시에 시작해도 앞선 흐름이 유지되도록 쿠키에 최근 MAX_ENTRIES 개를 보관한다.
"""

from __future__ import annotations

import hashlib
import hmac

from app.config import get_settings

MAX_ENTRIES = 4
_COOKIE_PREFIX = "ws_fb_"


def _cookie_name(flow: str) -> str:
    return f"{_COOKIE_PREFIX}{flow}"


def _digest(flow: str, state: str) -> str:
    key = get_settings().secret_key.encode()
    return hmac.new(key, f"flow-binding:{flow}:{state}".encode(), hashlib.sha256).hexdigest()[:32]


def _entries(raw: str | None) -> list[str]:
    return [e for e in (raw or "").split(".") if e][-MAX_ENTRIES:]


def bind(request, response, flow: str, state: str, *, path: str, ttl: int = 600) -> None:
    """시작 응답에 이 state 의 쿠키를 설정한다(기존 항목은 최근 MAX_ENTRIES-1 개까지 유지)."""
    if not state:
        return
    kept = _entries(request.cookies.get(_cookie_name(flow)))[-(MAX_ENTRIES - 1):] + [_digest(flow, state)]
    response.set_cookie(
        _cookie_name(flow), ".".join(kept),
        httponly=True, secure=get_settings().app_url.startswith("https://"),
        samesite="lax", max_age=ttl, path=path,
    )


def verify(request, flow: str, state: str) -> bool:
    """콜백 요청의 쿠키에 이 state 의 HMAC 이 있는지 판정한다(상수 시간 비교)."""
    if not state:
        return False
    want = _digest(flow, state).encode()
    ok = False
    for e in _entries(request.cookies.get(_cookie_name(flow))):
        ok = hmac.compare_digest(e.encode("utf-8", "replace"), want) or ok
    return ok
