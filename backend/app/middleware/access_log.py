"""Access logging middleware — captures all /api/ requests with async batch insert."""

import asyncio
import ipaddress
import logging
import time
import uuid
from collections import deque
from datetime import datetime, timedelta, timezone

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

from app.auth.sessions import client_ip
from app.db.session import async_session
from app.db.models import AccessLog
from app.middleware.ua_parser import parse_user_agent

logger = logging.getLogger(__name__)

# Paths to skip logging
_SKIP_PREFIXES = ("/api/health", "/api/docs", "/api/openapi", "/api/internal/git/gate")  # 관문은 /git/ 요청마다 호출된다

# Path prefix → service name mapping
_SERVICE_MAP = [
    ("/api/mail", "mail"),
    ("/api/calendar", "calendar"),
    ("/api/contacts", "contacts"),
    ("/api/files", "files"),
    ("/api/meetings", "meetings"),
    ("/api/git", "git"),
    ("/api/chat", "chat"),
    ("/api/lab", "lab"),
    ("/api/dashboard", "dashboard"),
    ("/api/admin", "admin"),
    ("/api/auth", "auth"),
    ("/api/services", "services"),
]

# Buffer for batch insertion
_buffer: deque[dict] = deque()
_BATCH_SIZE = 50
_FLUSH_INTERVAL = 5  # seconds
_flusher_running = False


def _is_private_ip(ip: str) -> bool:
    """Return True for RFC-1918, loopback, and other private/reserved IPs."""
    try:
        return ipaddress.ip_address(ip).is_private
    except ValueError:
        return False


def _classify_service(path: str) -> str | None:
    for prefix, name in _SERVICE_MAP:
        if path.startswith(prefix):
            return name
    return None


def _extract_user_id(request: Request) -> str | None:
    """Extract user_id from workspace_session cookie without DB lookup."""
    from itsdangerous import URLSafeTimedSerializer, BadSignature
    from app.config import get_settings

    # 이 요청에서 방금 로그인한 경우(app.auth.router._session_response) — 쿠키는 응답에만 존재한다
    just_logged_in = (request.scope.get("state") or {}).get("login_user_id")
    if just_logged_in:
        return str(just_logged_in)
    cookie = request.cookies.get("ws_session")
    if not cookie:
        return None
    try:
        settings = get_settings()
        s = URLSafeTimedSerializer(settings.secret_key)
        # 세션 서명 상한과 동일하게 적용(과거 7일 — "로그인 기억"으로 더 오래 사용하는 사용자가 익명으로 기록됐다)
        from app.auth.deps import SESSION_MAX_AGE
        data = s.loads(cookie, max_age=SESSION_MAX_AGE)
        return data.get("user_id") if isinstance(data, dict) else None
    except (BadSignature, Exception):
        return None


class AccessLogMiddleware(BaseHTTPMiddleware):
    async def dispatch(self, request: Request, call_next) -> Response:
        path = request.url.path
        if not path.startswith("/api/") or any(path.startswith(s) for s in _SKIP_PREFIXES):
            return await call_next(request)

        start = time.monotonic()
        response = await call_next(request)
        elapsed_ms = int((time.monotonic() - start) * 1000)

        # 실제 클라이언트 IP — 헤더를 직접 읽지 않는다(신뢰 경계는 ws-nginx realip + uvicorn
        # --forwarded-allow-ips 가 보장한다). 규칙은 auth.sessions.client_ip 하나로 통일.
        ip = client_ip(request)

        ua = request.headers.get("user-agent", "")
        browser, os_name, device = parse_user_agent(ua)
        user_id = _extract_user_id(request)
        service = _classify_service(path)

        _buffer.append({
            "id": str(uuid.uuid4()),
            "ip_address": ip or "unknown",
            "method": request.method,
            "path": path[:2048],
            "status_code": response.status_code,
            "response_time_ms": elapsed_ms,
            "user_agent": ua[:512] if ua else None,
            "browser": browser,
            "os": os_name,
            "device": device,
            "user_id": user_id,
            "service": service,
            "request_id": (request.scope.get("state") or {}).get("request_id"),
            "created_at": datetime.now(timezone.utc),
        })

        # Flush immediately if batch full
        if len(_buffer) >= _BATCH_SIZE:
            asyncio.create_task(_flush_buffer())

        return response


async def _flush_buffer() -> None:
    """Flush buffered log entries to DB."""
    if not _buffer:
        return
    entries = []
    while _buffer:
        try:
            entries.append(_buffer.popleft())
        except IndexError:
            break
    if not entries:
        return
    try:
        async with async_session() as session:
            session.add_all([AccessLog(**e) for e in entries])
            await session.commit()
    except Exception as e:
        logger.error("Failed to flush %d access logs: %s", len(entries), e)


async def run_log_flusher() -> None:
    """Background task: flush buffer every N seconds."""
    global _flusher_running
    _flusher_running = True
    while _flusher_running:
        await asyncio.sleep(_FLUSH_INTERVAL)
        await _flush_buffer()


# 접속 기록 보관 기간(일). 대한민국의 개인정보의 안전성 확보조치 기준은 접속기록을 최소 1년(5만 명 이상·고유식별정보·
# 민감정보 처리 시 2년) 보관하도록 규정한다. 이전에는 90일로 고정되어 있었다(감사 60).
# 관리 › 로그인·보안 › 로그인 정책에서 선택한다(app/admin/settings_ext.py).
RETENTION_KEY = "logs.access_retention_days"
RETENTION_DEFAULT = 365
RETENTION_CHOICES = (365, 730, 1095, 1825)
_CLEANUP_BATCH = 20000


def retention_days(v) -> int:
    """설정값 → 보관 일수. 선택 항목에 없거나 잘못된 값은 기본값(1년)으로 처리한다."""
    try:
        n = int(str(v).strip())
    except (TypeError, ValueError):
        return RETENTION_DEFAULT
    return n if n in RETENTION_CHOICES else RETENTION_DEFAULT


async def get_retention_days(db) -> int:
    from app.admin.settings import get_setting

    return retention_days(await get_setting(db, RETENTION_KEY))


async def cleanup_once(session) -> int:
    """보관 기간이 지난 접속 기록을 삭제한다. 긴 트랜잭션을 피하기 위해 묶음 단위로 나누어 커밋한다."""
    from sqlalchemy import delete, select

    cutoff = datetime.now(timezone.utc) - timedelta(days=await get_retention_days(session))
    total = 0
    while True:
        batch = select(AccessLog.id).where(AccessLog.created_at < cutoff).limit(_CLEANUP_BATCH)
        n = (await session.execute(
            delete(AccessLog).where(AccessLog.id.in_(batch)).execution_options(synchronize_session=False)
        )).rowcount or 0
        await session.commit()
        total += n
        if n < _CLEANUP_BATCH:
            return total


async def run_log_cleanup() -> None:
    """보관 기간이 지난 접속 기록을 매일 03:00 KST 에 삭제한다."""
    while True:
        # Sleep until next 03:00 KST (UTC+9 = 18:00 UTC)
        now = datetime.now(timezone.utc)
        target_hour = 18  # 03:00 KST = 18:00 UTC
        next_run = now.replace(hour=target_hour, minute=0, second=0, microsecond=0)
        if now.hour >= target_hour:
            next_run = next_run + timedelta(days=1)
        delta = (next_run - now).total_seconds()
        if delta < 60:
            delta = 86400  # avoid tight loop
        await asyncio.sleep(delta)

        try:
            # 워커 8개가 동일 시각에 실행된다 — DELETE 가 8회 중복되면 결과는 동일하나
            # 큰 테이블에서 락 경합만 발생한다. 하나만 실행한다.
            from app.jobs.lock import try_acquire
            if not await try_acquire("access_log:cleanup", ttl=3600):
                continue
            async with async_session() as session:
                n = await cleanup_once(session)
                if n:
                    logger.info("Cleaned up %d old access logs", n)
        except Exception as e:
            logger.error("Log cleanup failed: %s", e)
