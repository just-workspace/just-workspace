"""모듈 게이트 — 경로 접두어 단위로 모듈 비활성화와 그룹 제한을 강제한다(감사 58).

엔드포인트별 데코레이터(require_module)는 채팅·파일·회의 등 데코레이터가 없는 라우터와 플러그인 API 를 보호하지
않는다. 모듈을 비활성화하거나 그룹으로 제한해도 API 를 직접 호출하면 응답하였다(화면 숨김에 그쳤다).
본 미들웨어는 모듈의 api_prefix(내장 BUILTIN_MODULES·플러그인 manifest)와 추가 경로(WebSocket·WOPI·웹훅)를
기준으로 요청마다 판정한다. CalDAV/CardDAV(/dav)는 인증한 사용자를 기준으로 DavApp 안에서 동일한 판정
(check_access)을 호출한다.

판정
  1. 모듈이 비활성 상태이면 403(관리 설정·상태 조회 경로는 예외 — EXEMPT_WHEN_DISABLED).
  2. 모듈이 제한되어 있으면(app/groups/service.py) 요청자가 허용 그룹의 구성원이거나 관리자인 경우에만 허용한다.
     요청자를 알 수 없는 요청(공개 공유 링크·웹훅 등)은 1번만 적용한다 — 인증이 필요한 엔드포인트는 자체 인증에서
     401 로 응답한다.

요청자는 엔드포인트 인증(app/auth/deps.py · app/auth/ws_auth.py)이 선택하는 것과 **동일한 토큰**으로 식별한다.
쿠키 해석이나 토큰 우선순위가 다르면 게이트는 신원을 알 수 없다고 판정하고 엔드포인트는 인증에 성공하여 그룹 제한이
우회된다. 따라서 헤더를 별도로 해석하지 않고 Starlette 의 해석 결과를 그대로 사용한다.

상태(활성 여부·제한 여부·허용 그룹)는 워커별로 CACHE_TTL 초 동안 유지한다. 이 워커에서 변경한 값은 invalidate() 로
즉시 반영하고, 다른 워커는 캐시 수명 이내에 반영한다. 엔드포인트의 require_module 은 계속 DB 를 직접 조회한다(이중 판정).
상태를 조회하지 못하면 차단하지 않는다(가용성 — 각 엔드포인트의 판정은 그대로 적용된다).
"""

from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass, field

from starlette.requests import HTTPConnection
from starlette.responses import JSONResponse

logger = logging.getLogger(__name__)

CACHE_TTL = 5.0
# 이보다 오래된 캐시로 거부하게 되면 다시 조회한 뒤 판정한다
_RECHECK_AGE = 0.2
# 거부 시 재조회의 최소 간격(워커 단위). 비활성 모듈을 화면이 반복 조회해도 DB 조회가 요청마다 발생하지 않게 한다.
RECHECK_MIN_INTERVAL = 1.0

# api_prefix 밖에 있거나 다른 모듈에 속하는 경로. 모듈 id 가 None 이면 게이트를 적용하지 않는다.
# /ws/chat 은 포함하지 않는다 — 채팅 전용이 아니라 알림·승인 배지·AI 작업 이벤트를 모든 화면에 전달하는
# 공용 실시간 소켓이다. 채팅 모듈의 판정은 app/realtime/socket.py 가 이벤트·동작 단위로 수행한다.
EXTRA_PREFIXES: list[tuple[str, str | None]] = [
    ("/api/webhooks", "chat"),
    ("/ws/wiki/collab", "wiki"),
    ("/api/wopi", "files"),
    # 채팅 화면의 채널 통화 상태 조회 — 회의 모듈이 아니라 채팅 모듈을 따른다
    ("/api/meetings/channel-calls", "chat"),
    # LiveKit 서버가 전송하는 웹훅 — 서명으로 인증하며, 채팅 통화·음성 채널 상태도 함께 갱신한다
    ("/api/meetings/livekit/webhook", None),
    # 격리 브라우저 전용 출처의 로그인 경로 — 워크스페이스 세션이 아닌 자체 세션을 사용하며 모듈 상태를 직접 판정하여
    # 안내 화면으로 응답한다(app/rbi/site.py)
    ("/api/rbi/site", None),
]

# 채팅 접두어 아래에 있으나 다른 화면이 공용으로 사용하는 경로(정확히 일치) — 본인 상태 표시(상단 메뉴), 접속 상태,
# 사용자 목록(할 일의 담당자 선택). 채팅 모듈을 비활성화해도 이 기능들은 유지한다.
SHARED_PATHS = frozenset({
    "/api/chat/me/status", "/api/chat/presence", "/api/chat/users",
})

# 모듈이 비활성 상태여도 허용하는 경로 — 활성화 전에 필요한 관리 설정과, 화면이 활성 여부를 확인하는 상태 조회.
# 관리 설정 경로는 각 핸들러가 관리자 여부를 판정한다.
EXEMPT_WHEN_DISABLED: dict[str, tuple[str, ...]] = {
    "ai": (
        "/api/ai/status", "/api/ai/inline/status",
        "/api/ai/config", "/api/ai/connections", "/api/ai/model-defaults", "/api/ai/governance",
        "/api/ai/probe-models", "/api/ai/models",
    ),
    "mail": ("/api/mail/oauth/config",),
}

# 링크를 아는 누구나 익명으로 사용하는 경로 — 비활성화만 적용하고 그룹 제한은 적용하지 않는다. 적용하면 같은 링크를 로그아웃한
# 상태에서는 열 수 있고 로그인한 상태에서는 열 수 없게 된다. 접근 권한은 링크 자체(비밀번호·만료·횟수)가 판정한다.
PUBLIC_PREFIXES = ("/api/files/shared/", "/api/wopi/shared/", "/api/meetings/join/")

DENY_DISABLED = "이 기능은 비활성화되어 있습니다"
DENY_GROUP = "이 기능에 대한 접근 권한이 없습니다"


@dataclass
class _Snapshot:
    at: float = 0.0
    enabled: dict[str, bool] = field(default_factory=dict)
    flags: dict[str, bool] = field(default_factory=dict)
    grants: dict[str, set[str]] = field(default_factory=dict)
    # (사용자 id, 모듈 id) → 허용 여부. 스냅샷과 수명이 같다.
    users: dict[tuple[str, str], bool] = field(default_factory=dict)

    def restricted(self, module_id: str) -> bool:
        from app.groups.service import effective_restricted

        return effective_restricted(self.flags.get(module_id), self.grants.get(module_id))


_snap = _Snapshot()
_last_recheck = 0.0


def invalidate() -> None:
    global _snap
    _snap = _Snapshot()


def _may_recheck(snap: _Snapshot) -> bool:
    """거부를 최신 상태로 다시 확인할 수 있는지 판정한다 — 캐시가 _RECHECK_AGE 보다 오래되었고, 마지막 재조회 후
    RECHECK_MIN_INTERVAL 이 지난 경우에만. 통과하면 재조회 시각을 기록한다."""
    global _last_recheck
    now = time.monotonic()
    if now - snap.at <= _RECHECK_AGE or now - _last_recheck < RECHECK_MIN_INTERVAL:
        return False
    _last_recheck = now
    return True


def _prefix_table() -> list[tuple[str, str | None]]:
    from app.modules.registry import _all_modules

    table = [(m["api_prefix"].rstrip("/"), m["id"]) for m in _all_modules() if m.get("api_prefix")]
    table += EXTRA_PREFIXES
    # 긴 접두어 우선(/api/plugins/a-b 가 /api/plugins/a 보다 먼저)
    return sorted(table, key=lambda t: len(t[0]), reverse=True)


def module_for_path(path: str) -> str | None:
    if path in SHARED_PATHS:
        return None
    for prefix, mid in _prefix_table():
        if path == prefix or path.startswith(prefix + "/"):
            return mid
    return None


def _exempt(module_id: str, path: str) -> bool:
    return any(path == p or path.startswith(p + "/") for p in EXEMPT_WHEN_DISABLED.get(module_id, ()))


async def _load(db) -> _Snapshot:
    from sqlalchemy import select

    from app.db.models import SystemSetting
    from app.groups import service as gs
    from app.modules.registry import _all_modules

    at = time.monotonic()
    enabled = {m["id"]: bool(m.get("default_enabled", True)) for m in _all_modules()}
    rows = (await db.execute(
        select(SystemSetting.key, SystemSetting.value).where(SystemSetting.key.like("module.%.enabled"))
    )).all()
    for key, value in rows:
        parts = key.split(".")
        if len(parts) == 3:
            try:
                enabled[parts[1]] = bool(json.loads(value))
            except (TypeError, ValueError):
                pass
    return _Snapshot(at=at, enabled=enabled, flags=await gs.restriction_flags(db), grants=await gs.all_grants(db))


async def _fresh(db=None, *, force: bool = False) -> _Snapshot | None:
    """유효한 상태 스냅샷. 조회하지 못하면 None(차단하지 않는다)."""
    global _snap
    snap = _snap
    if not force and snap.at and time.monotonic() - snap.at < CACHE_TTL:
        return snap
    try:
        if db is not None:
            new = await _load(db)
        else:
            from app.db.session import async_session

            async with async_session() as s:
                new = await _load(s)
    except Exception as e:  # noqa: BLE001 — 상태를 조회하지 못하면 차단하지 않는다(엔드포인트 판정은 그대로)
        logger.warning("[module-gate] 상태를 조회하지 못했습니다: %s", type(e).__name__)
        return None
    if _snap is snap:       # 조회 중 invalidate() 된 결과는 보관하지 않는다
        _snap = new
    return new


async def _user_allowed(db, snap: _Snapshot, user_id: str, module_id: str) -> bool:
    from app.db.models import User
    from app.groups.service import user_group_ids

    cached = snap.users.get((user_id, module_id))
    if cached is not None:
        return cached
    u = await db.get(User, user_id)
    if u is None:
        return True   # 존재하지 않는 사용자 — 엔드포인트 인증이 거부한다(보관하지 않는다)
    ok = bool(u.is_admin) or bool((snap.grants.get(module_id) or set()) & await user_group_ids(db, user_id))
    snap.users[(user_id, module_id)] = ok
    return ok


async def _decide_for(db, snap: _Snapshot, module_id: str, user_id: str | None, path: str) -> str | None:
    if not snap.enabled.get(module_id, True) and not _exempt(module_id, path):
        return DENY_DISABLED
    if user_id and snap.restricted(module_id) and not await _user_allowed(db, snap, user_id, module_id):
        return DENY_GROUP
    return None


async def check_access(db, module_id: str, user_id: str | None, path: str = "") -> str | None:
    """거부 사유(None 이면 허용). db 는 열린 세션이다. 거부는 최신 상태로 한 번 더 확인한다."""
    snap = await _fresh(db)
    if snap is None:
        return None
    reason = await _decide_for(db, snap, module_id, user_id, path)
    if reason is not None and _may_recheck(snap):
        snap = await _fresh(db, force=True)
        reason = await _decide_for(db, snap, module_id, user_id, path) if snap else None
    return reason


# ── 요청자 식별(서명 확인 + 1st-party OAuth) ──

def _token(scope) -> str | None:
    """엔드포인트 인증이 사용하는 것과 동일한 토큰을 선택한다."""
    if scope.get("type") == "websocket":
        from app.auth.ws_auth import _ws_token

        return _ws_token(HTTPConnection(scope))
    # app/auth/deps.py get_current_user — 쿠키 우선, 없으면 Authorization: Bearer
    conn = HTTPConnection(scope)
    token = conn.cookies.get("ws_session")
    if not token:
        auth = conn.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            token = auth[7:].strip()
    return token or None


async def resolve_user_id(scope, db) -> str | None:
    token = _token(scope)
    if not token:
        return None
    from app.auth.deps import _user_from_first_party_oauth, unsign_value

    data = unsign_value(token)
    if isinstance(data, dict) and data.get("user_id") and not data.get("purpose"):
        return str(data["user_id"])
    u = await _user_from_first_party_oauth(db, token)
    return str(u.id) if u else None


async def _decide(scope, snap: _Snapshot, module_id: str, path: str) -> str | None:
    if not snap.enabled.get(module_id, True) and not _exempt(module_id, path):
        return DENY_DISABLED
    if not snap.restricted(module_id) or path.startswith(PUBLIC_PREFIXES):
        return None
    try:
        from app.db.session import async_session

        async with async_session() as db:
            uid = await resolve_user_id(scope, db)
            if uid and not await _user_allowed(db, snap, uid, module_id):
                return DENY_GROUP
    except Exception as e:  # noqa: BLE001
        logger.warning("[module-gate] 그룹 판정 실패(허용): %s", type(e).__name__)
    return None


class ModuleGateMiddleware:
    """순수 ASGI 미들웨어 — http·websocket 모두 적용한다."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope.get("type") not in ("http", "websocket"):
            return await self.app(scope, receive, send)
        path = scope.get("path") or ""
        if not path.startswith(("/api/", "/ws/")):
            return await self.app(scope, receive, send)
        module_id = module_for_path(path)
        snap = await _fresh() if module_id is not None else None
        if snap is None:
            return await self.app(scope, receive, send)

        reason = await _decide(scope, snap, module_id, path)
        if reason is not None and _may_recheck(snap):
            # 거부는 캐시가 아닌 최신 상태로 한 번 더 확인한다 — 다른 워커에서 방금 활성화한 모듈을 차단하지 않는다
            snap = await _fresh(force=True)
            reason = await _decide(scope, snap, module_id, path) if snap else None
        if reason is None:
            return await self.app(scope, receive, send)

        if scope["type"] == "websocket":
            # 연결 요청을 수신한 뒤 수락 전에 닫으면 핸드셰이크가 403 으로 거절된다
            msg = await receive()
            if msg.get("type") == "websocket.connect":
                await send({"type": "websocket.close", "code": 4403, "reason": "module forbidden"})
            return
        resp = JSONResponse({"detail": reason, "module": module_id}, status_code=403)
        await resp(scope, receive, send)
