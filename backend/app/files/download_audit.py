"""다운로드·열람 감사 기록 — 대량 다운로드(폴더 zip·여러 항목 zip)와 관리자의 개인 영역 열람.

접근 기록(access_logs)은 쿼리·본문을 저장하지 않아 다운로드한 대상을 사후에 확인할 수 없다.

- files.zip.download — 폴더 zip·여러 항목 zip 1회마다 한 행. 경로(최대 50개)·항목 수, 다른 사용자의 영역이면 그 소유자.
  공유받은 항목이면 원 소유자가 보는 파일 활동에도 "zip_download" 를 기록한다.
- files.admin_access — 관리자가 다른 사용자의 개인 영역 파일을 다운로드·미리보기·편집기로 열 때. 같은 관리자·경로·동작은
  DEDUP_SECONDS 안에 한 번만 기록한다(썸네일·이어받기 반복 방지).
- files.admin_list — 관리자가 다른 사용자의 개인 영역 폴더를 열 때. 같은 관리자·대상 사용자는 DEDUP_SECONDS 안에 한 번만
  기록하고, 그 사이 연 폴더 수는 다음 기록에 포함한다.

중복 판정과 폴더 수 집계는 Redis 에 둔다(백엔드 워커 공유). Redis 를 사용할 수 없으면 워커 메모리로 대체하며, 이 경우 같은
열람이 워커 수만큼 기록될 수 있다(누락되지는 않는다). 감사는 최선 노력이다(app/admin/audit.py) — 기록 실패가 다운로드를
차단하지 않는다. 단건 다운로드(/download)는 동기화 클라이언트가 파일마다 호출하므로 관리자 열람 외에는 기록하지 않는다.
"""

from __future__ import annotations

import logging
import time
from typing import Iterable

from app.files import activity as act

logger = logging.getLogger(__name__)

DEDUP_SECONDS = 600
MAX_PATHS = 50
_seen: dict[tuple, float] = {}
_list_counts: dict[tuple, int] = {}


def _ip(request) -> str | None:
    if request is None:
        return None
    try:
        from app.auth.sessions import client_ip
        return client_ip(request) or None
    except Exception:  # noqa: BLE001
        return None


def _gc(now: float) -> None:
    if len(_seen) < 4096:
        return
    for k, t in list(_seen.items()):
        if now - t > DEDUP_SECONDS:
            _seen.pop(k, None)


def _due_local(key: tuple) -> bool:
    """key 를 DEDUP_SECONDS 안에 처음 확인하면 True(기억한다) — 워커 메모리 방식."""
    now = time.monotonic()
    _gc(now)
    last = _seen.get(key)
    if last is not None and now - last < DEDUP_SECONDS:
        return False
    _seen[key] = now
    return True


REDIS_PREFIX = "files:audit:"
REDIS_TIMEOUT = 0.5


async def _redis():
    from app.chat.redis_client import get_redis
    return await get_redis()


def _rkey(kind: str, key: tuple) -> str:
    import hashlib
    raw = "\x1f".join(str(p) for p in key)
    return f"{REDIS_PREFIX}{kind}:{hashlib.sha256(raw.encode('utf-8', 'surrogatepass')).hexdigest()[:40]}"


async def _due(key: tuple) -> bool:
    """key 를 DEDUP_SECONDS 안에 처음 확인하면 True. 워커 간에 공유하도록 Redis SET NX 를 사용한다."""
    import asyncio
    try:
        r = await _redis()
        ok = await asyncio.wait_for(r.set(_rkey("seen", key), "1", nx=True, ex=DEDUP_SECONDS), REDIS_TIMEOUT)
        return bool(ok)
    except Exception:  # noqa: BLE001 — Redis 를 사용할 수 없으면 워커 메모리로 대체한다
        return _due_local(key)


async def _count_list(ck: tuple) -> bool:
    """폴더 열람 1건을 집계한다. Redis 에 집계했으면 True, 메모리에 집계했으면 False."""
    import asyncio
    try:
        r = await _redis()
        k = _rkey("list", ck)
        await asyncio.wait_for(r.incr(k), REDIS_TIMEOUT)
        await asyncio.wait_for(r.expire(k, DEDUP_SECONDS * 6), REDIS_TIMEOUT)
        return True
    except Exception:  # noqa: BLE001
        _list_counts[ck] = _list_counts.get(ck, 0) + 1
        return False


async def _take_list_count(ck: tuple, in_redis: bool) -> int:
    """직전 기록 이후 집계한 폴더 수를 반환하고 0 으로 초기화한다."""
    import asyncio
    local = _list_counts.pop(ck, 0)
    if not in_redis:
        return max(local, 1)
    try:
        r = await _redis()
        k = _rkey("list", ck)
        async with r.pipeline(transaction=True) as p:
            p.get(k)
            p.delete(k)
            v, _ = await asyncio.wait_for(p.execute(), REDIS_TIMEOUT)
        return max(int(v or 0) + local, 1)
    except Exception:  # noqa: BLE001
        return max(local, 1)


def admin_target(user, a) -> str | None:
    """관리자가 다른 사용자의 개인 영역(users/<id>/..)에 접근했으면 그 사용자 id."""
    vp = (getattr(a, "vp", "") or "").strip("/")
    if not getattr(user, "is_admin", False) or not vp.startswith("users/"):
        return None
    owner = getattr(a, "owner_id", None)
    if not owner or owner == user.id:
        return None
    return owner


async def _log(db, actor_id: str, action: str, resource_id: str | None, details: dict, ip: str | None) -> None:
    try:
        from app.admin import audit
        await audit.log_action(db, actor_id, action, "file", resource_id, details, ip)
    except Exception:  # noqa: BLE001 — 감사는 최선 노력
        logger.exception("[files] 감사 기록 실패: %s", action)


async def record(db, user, action: str, accs: Iterable, request=None, extra: dict | None = None) -> None:
    """대량 다운로드 1회를 감사에 기록한다. accs 는 acc.resolve 결과(Access) 목록."""
    accs = list(accs)
    paths = [a.vp for a in accs]
    owners = sorted({a.owner_id for a in accs if getattr(a, "owner_id", None) and a.owner_id != user.id})
    details: dict = {"paths": paths[:MAX_PATHS], "count": len(paths), **(extra or {})}
    if len(paths) > MAX_PATHS:
        details["truncated"] = True
    if owners:
        details["owners"] = owners[:20]
    if any(getattr(a, "via_share", False) for a in accs):
        details["via_share"] = True
    if any(admin_target(user, a) for a in accs):
        details["admin_access"] = True
    await _log(db, user.id, action, owners[0] if len(owners) == 1 else None, details, _ip(request))
    # 공유받은 항목·팀 공유 폴더는 해당 항목의 활동 기록에도 남겨 소유자·구성원이 확인할 수 있게 한다
    for a in accs:
        key = getattr(a, "key", None)
        vp = (getattr(a, "vp", "") or "").strip("/")
        if key and (getattr(a, "via_share", False) or vp == "shared" or vp.startswith("shared/")):
            await act.record(key, user.id, "zip_download", {"count": len(paths)})


async def record_admin_access(db, user, a, what: str, request=None) -> None:
    """관리자의 다른 사용자 개인 영역 파일 열람·다운로드(건별, 동일 대상은 DEDUP_SECONDS 안에 한 번)."""
    target = admin_target(user, a)
    if not target:
        return
    if not await _due(("access", user.id, a.vp, what)):
        return
    await _log(db, user.id, "files.admin_access", target, {"path": a.vp, "action": what}, _ip(request))


async def record_admin_list(db, user, vp: str, request=None) -> None:
    """관리자의 다른 사용자 개인 영역 폴더 탐색 — 대상 사용자별로 DEDUP_SECONDS 에 한 번, 그 사이의 폴더 수를 포함한다."""
    vp = (vp or "").strip("/")
    if not getattr(user, "is_admin", False) or not vp.startswith("users/"):
        return
    parts = vp.split("/", 2)
    if len(parts) < 2 or not parts[1] or parts[1] == user.id:
        return
    target = parts[1]
    ck = (user.id, target)
    in_redis = await _count_list(ck)
    if not await _due(("list", user.id, target)):
        return
    folders = await _take_list_count(ck, in_redis)
    await _log(db, user.id, "files.admin_list", target, {"path": vp, "folders_since_last": folders}, _ip(request))
