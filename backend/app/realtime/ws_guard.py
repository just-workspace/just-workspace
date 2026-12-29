"""열린 WebSocket 의 신원 재검사·회수.

문제
----
WebSocket 은 핸드셰이크 시 1회만 인증한다. 이후 계정이 정지되거나(is_active=False), 비밀번호
변경·강제 로그아웃으로 token_version 이 증가하거나, 세션(sid)이 폐기되어도 이미 열린 소켓은 유지되어
소속 채널의 메시지를 계속 수신·송신할 수 있다(실시간 소켓 /ws/chat, 위키 공동편집 /ws/wiki/collab).

장치
----
1. 접속 신원(identity) — 핸드셰이크에 사용한 토큰의 종류·sid·tv 를 소켓마다 보관한다
   (app.auth.ws_auth.authenticate_ws_identity).
2. 즉시 회수 — 세션 폐기 함수(app.auth.sessions)가 Redis 채널 ``ws:revoke`` 로 통지한다.
   워커마다 하나씩 실행되는 구독 태스크가 해당 사용자(또는 sid)의 로컬 소켓을 재검사하고,
   유효하지 않으면 4001 로 닫는다. 동일 사용자라도 유효한 소켓(비밀번호를 변경한 기기가 새 세션으로
   재접속한 소켓 등)은 닫지 않는다.
3. 주기 재검사 — 통지가 유실되거나(Redis 장애) DB 만 변경된 경우를 위해 연결 중
   ``RECHECK_SECONDS`` 마다 동일한 검사를 수행한다.

판정(still_valid)
-----------------
- 사용자가 없거나 비활성 → 무효
- 토큰의 tv 가 현재 token_version 과 다름 → 무효(tv 클레임이 없는 옛 OAuth 토큰은 건너뛴다)
- 세션 신원: sid 레지스트리에 레코드가 없음 → 무효, 유휴 로그아웃 정책 초과 → 무효
  (Redis 장애는 REST 와 같이 fail-open)
  유휴 판정의 기준인 last_seen 은 REST 요청뿐 아니라 소켓을 통한 사용자 활동(채팅 전송·읽음·반응·입력 중,
  위키 문서 변경)으로도 갱신한다(note_activity). ping·프레즌스(awareness)처럼 사용자가 자리에 없어도
  오가는 프레임은 활동으로 간주하지 않는다.
- OAuth 신원: jti 가 폐기 목록(RFC 7009)에 있음 → 무효. 액세스 토큰의 만료 시각은 검사하지 않는다 —
  데스크톱 셸은 접속 후 토큰을 갱신해도 소켓을 재연결하지 않으며, 갱신 체인의 회수는 tv·리프레시
  토큰 폐기가 담당한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Awaitable, Callable

from app.chat.redis_client import get_redis

logger = logging.getLogger(__name__)

REVOKE_CHANNEL = "ws:revoke"
CLOSE_REVOKED = 4001
RECHECK_SECONDS = 30


@dataclass(eq=False)
class Guarded:
    """보호 대상 소켓 하나."""
    identity: dict
    close: Callable[[int, str], Awaitable[None]]
    closed: bool = False
    last_activity_touch: float = 0.0
    _lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def user_id(self) -> str:
        return str(self.identity.get("user_id") or "")

    @property
    def sid(self) -> str | None:
        return self.identity.get("sid")


# 이 워커에 연결된 보호 대상 — user_id → {Guarded}
_local: dict[str, set[Guarded]] = {}
_listener: asyncio.Task | None = None


# ── 판정 ─────────────────────────────────────────────────


async def still_valid(identity: dict, db=None) -> bool:
    """접속 신원의 현재 유효 여부. DB 장애는 예외로 전파한다(호출자가 다음 주기에 재검사한다)."""
    if db is None:
        from app.db.session import async_session
        async with async_session() as session:
            return await still_valid(identity, session)
    from sqlalchemy import select

    from app.db.models import User

    uid = identity.get("user_id")
    if not uid:
        return False
    row = (await db.execute(
        select(User.is_active, User.token_version).where(User.id == uid)
    )).first()
    if not row or not row[0]:
        return False
    tv = identity.get("tv")
    kind = identity.get("kind")
    if kind == "session":
        if tv != row[1]:
            return False
    elif tv is not None and tv != (row[1] or 0):
        return False

    if kind == "session":
        sid = identity.get("sid")
        if not sid:
            return False
        from app.auth import sessions as sess_mod
        try:
            rec = await sess_mod.get_session(sid)
        except Exception:  # noqa: BLE001 — Redis 장애 시 REST 와 동일하게 통과
            return True
        if rec is None:
            return False
        from app.auth import security_policy
        try:
            pol = await security_policy.get_policy_cached()
        except Exception:  # noqa: BLE001
            return True
        if security_policy.idle_expired(pol, rec):
            return False
        return True
    if kind == "oauth":
        payload = identity.get("payload") or {"jti": identity.get("jti")}
        from app.auth import oauth_provider as oauth
        if await oauth.access_token_denied(payload):
            return False
        return True
    return False


async def _recheck(g: Guarded) -> bool:
    """g 를 재검사하고 무효이면 닫는다. 닫았으면 True. DB 장애 시에는 닫지 않는다."""
    if g.closed:
        return True
    async with g._lock:
        if g.closed:
            return True
        try:
            ok = await still_valid(g.identity)
        except Exception as e:  # noqa: BLE001
            logger.debug("[ws_guard] 재검사 실패(다음 주기에 재시도): %s", e)
            return False
        if ok:
            return False
        g.closed = True
    try:
        await g.close(CLOSE_REVOKED, "Session revoked")
    except Exception:  # noqa: BLE001
        pass
    logger.info("[ws_guard] 회수된 신원의 소켓을 닫음 user=%s kind=%s", g.user_id, g.identity.get("kind"))
    return True


# 소켓 활동으로 세션 last_seen 을 갱신하는 최소 간격(초). touch_session 자체도 간격 이내이면 생략하나,
# 메시지마다 Redis 를 조회하지 않도록 소켓 측에서도 제한한다.
ACTIVITY_TOUCH_SECONDS = 60


async def note_activity(g: Guarded | None, now: float | None = None) -> bool:
    """사용자 활동 1회를 세션 last_seen 에 반영한다(세션 신원 한정). 반영을 시도했으면 True.

    이미 폐기된 세션(레코드 없음)과 유휴 시간이 지난 세션은 갱신하지 않는다. Redis 장애는 무시한다.
    """
    if g is None or g.closed or g.identity.get("kind") != "session":
        return False
    sid = g.sid
    if not sid:
        return False
    import time as _time
    t = _time.monotonic() if now is None else now
    if g.last_activity_touch and t - g.last_activity_touch < ACTIVITY_TOUCH_SECONDS:
        return False
    g.last_activity_touch = t
    from app.auth import sessions as sess_mod
    try:
        rec = await sess_mod.get_session(sid)
        from app.auth import security_policy
        if not rec or security_policy.idle_expired(await security_policy.get_policy_cached(), rec):
            return False
        await sess_mod.touch_session(sid, rec, str(rec.get("ip") or ""))
    except Exception as e:  # noqa: BLE001
        logger.debug("[ws_guard] 활동 반영 실패: %s", e)
        return False
    return True


# ── 등록 ─────────────────────────────────────────────────


async def register(identity: dict, close: Callable[[int, str], Awaitable[None]]) -> Guarded:
    """소켓을 보호 대상으로 등록한다. close(code, reason) 는 해당 소켓을 닫는 함수이다."""
    g = Guarded(identity=identity, close=close)
    _local.setdefault(g.user_id, set()).add(g)
    _ensure_listener()
    return g


def unregister(g: Guarded | None) -> None:
    if g is None:
        return
    g.closed = True
    s = _local.get(g.user_id)
    if s is not None:
        s.discard(g)
        if not s:
            _local.pop(g.user_id, None)


async def watch(g: Guarded, interval: float | None = None) -> None:
    """연결 중 주기 재검사. 닫으면 종료한다(태스크로 실행하고 연결 종료 시 cancel)."""
    every = RECHECK_SECONDS if interval is None else interval
    try:
        while not g.closed:
            await asyncio.sleep(every)
            if await _recheck(g):
                return
    except asyncio.CancelledError:
        pass


def local_count(user_id: str | None = None) -> int:
    if user_id is None:
        return sum(len(s) for s in _local.values())
    return len(_local.get(user_id, ()))


# ── 회수 알림 ─────────────────────────────────────────────


async def publish_revoke(user_id: str | None = None, sid: str | None = None, everyone: bool = False) -> None:
    """세션 폐기를 모든 워커에 통지한다. 실패해도 예외를 전파하지 않는다(주기 재검사가 보완한다)."""
    msg = {"everyone": True} if everyone else {"user_id": user_id, "sid": sid}
    try:
        r = await get_redis()
        await r.publish(REVOKE_CHANNEL, json.dumps(msg))
    except Exception as e:  # noqa: BLE001
        logger.debug("[ws_guard] 회수 알림 발행 실패: %s", e)
    # 동일 워커의 소켓은 구독 왕복을 기다리지 않고 즉시 재검사한다
    await handle_revoke(msg)


def _targets(msg: dict) -> list[Guarded]:
    if msg.get("everyone"):
        return [g for s in list(_local.values()) for g in list(s)]
    uid = msg.get("user_id")
    sid = msg.get("sid")
    if uid:
        cands = list(_local.get(str(uid), ()))
    elif sid:
        cands = [g for s in list(_local.values()) for g in list(s)]
    else:
        return []
    if sid:
        # 특정 세션 폐기 — 해당 sid 의 소켓만 대상이다. OAuth 신원(sid 없음)은 세션 폐기와 무관하다
        cands = [g for g in cands if g.sid == sid]
    return cands


async def handle_revoke(msg: dict) -> int:
    """통지 1건 처리 — 대상 소켓을 재검사하여 무효한 것을 닫는다. 반환: 닫은 수."""
    targets = [g for g in _targets(msg) if not g.closed]
    if not targets:
        return 0
    done = await asyncio.gather(*[_recheck(g) for g in targets], return_exceptions=True)
    return sum(1 for d in done if d is True)


def _ensure_listener() -> None:
    global _listener
    if _listener is None or _listener.done():
        try:
            _listener = asyncio.get_running_loop().create_task(_listen())
        except RuntimeError:
            _listener = None


async def _listen() -> None:
    """워커당 하나 — ws:revoke 를 구독한다. 끊기면 재접속한다(그 사이는 주기 재검사가 담당한다)."""
    while True:
        pubsub = None
        try:
            r = await get_redis()
            pubsub = r.pubsub()
            await pubsub.subscribe(REVOKE_CHANNEL)
            while True:
                if not _local:
                    # 보호 대상이 없으면 조회 간격을 늘린다(구독은 유지)
                    await asyncio.sleep(1)
                msg = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if not msg or msg.get("type") != "message":
                    continue
                try:
                    data = json.loads(msg["data"])
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict):
                    await handle_revoke(data)
        except asyncio.CancelledError:
            break
        except Exception as e:  # noqa: BLE001
            logger.warning("[ws_guard] 회수 구독 오류(5초 뒤 재시도): %s", e)
            await asyncio.sleep(5)
        finally:
            if pubsub is not None:
                try:
                    await pubsub.unsubscribe()
                    await pubsub.aclose()
                except Exception:  # noqa: BLE001
                    pass
