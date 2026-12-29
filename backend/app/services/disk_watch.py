"""서버 디스크의 여유 공간 감시 — 부족하면 관리자에게 알린다.

DB·메일·도커 이미지·백업은 도커 데이터 디스크를 공유한다. 가득 차면 PostgreSQL 의 쓰기가 실패하여 서비스 전체가 중단되지만,
관리 화면은 파일 저장소의 용량만 표시한다. 컨테이너의 루트 파일 시스템은 도커 데이터 디스크 위에 있으므로 "/" 의 여유 공간이 곧 그
디스크의 여유 공간이다. 백업 위치는 다른 디스크일 수 있으므로(BACKUP_VOLUME) 함께 확인한다.
"""
from __future__ import annotations

import asyncio
import logging
import shutil

logger = logging.getLogger(__name__)

GB = 1024 ** 3
MIN_FREE = 5 * GB
MIN_RATIO = 0.05
MAX_FREE = 50 * GB                        # 대용량 디스크에서 비율 기준이 과도하게 커지는 것을 방지한다
ALERT_KEY = "system:disk-low:"
ALERT_INTERVAL = 24 * 3600


def threshold(total: int) -> int:
    """알림 기준 — 5GB 와 전체의 5% 중 큰 값, 최대 50GB. 전체가 작은 디스크는 전체의 20% 를 넘지 않는다."""
    return min(max(MIN_FREE, int(total * MIN_RATIO)), MAX_FREE, int(total * 0.2))


def low_disks(paths: list[tuple[str, str]]) -> list[dict]:
    """여유 공간이 기준보다 작은 디스크 목록. 같은 디스크를 가리키는 경로는 한 번만 확인한다."""
    out: list[dict] = []
    seen: list = []
    for name, path in paths:
        try:
            usage = shutil.disk_usage(path)
        except OSError:
            continue
        # 컨테이너의 루트(overlay)와 볼륨은 장치 번호가 달라 용량으로 비교한다
        if any(usage.total == u.total and abs(usage.free - u.free) < GB // 4 for u in seen):
            continue
        seen.append(usage)
        if usage.free < threshold(usage.total):
            out.append({"name": name, "path": path, "free": usage.free, "total": usage.total})
    return out


async def check() -> int:
    """부족한 디스크를 관리자에게 알린다(디스크별로 하루 한 번). 반환값: 알린 디스크 수."""
    from app.backup.service import BACKUP_ROOT

    found = await asyncio.to_thread(low_disks, [("서버 디스크", "/"), ("백업 위치", str(BACKUP_ROOT))])
    sent = 0
    for disk in found:
        logger.warning("[disk] %s 의 여유 공간 부족: %.1fGB / %.1fGB", disk["name"], disk["free"] / GB, disk["total"] / GB)
        if await _once_a_day(disk["path"]) and await _notify(disk):
            sent += 1
    return sent


async def _once_a_day(path: str) -> bool:
    try:
        from app.chat.redis_client import get_redis

        return bool(await (await get_redis()).set(ALERT_KEY + path, "1", nx=True, ex=ALERT_INTERVAL))
    except Exception:  # noqa: BLE001 — Redis 를 사용할 수 없으면 반복 알림을 막을 수 없으므로 보내지 않는다
        return False


async def _notify(disk: dict) -> int:
    return await _notify_admins(
        f"{disk['name']}의 여유 공간이 부족합니다",
        f"남은 공간 {disk['free'] / GB:.1f}GB(전체 {disk['total'] / GB:.0f}GB). 가득 차면 데이터베이스가 "
        "중단됩니다. 오래된 백업과 사용하지 않는 도커 이미지를 정리하십시오.",
        "/admin/storage",
    )


async def notify_admins_daily(key: str, title: str, body: str, link: str) -> int:
    """같은 key 의 알림을 하루 한 번만 관리자에게 보낸다. 반환값: 알린 관리자 수."""
    return await _notify_admins(title, body, link) if await _once_a_day(key) else 0


async def _notify_admins(title: str, body: str, link: str) -> int:
    from sqlalchemy import select

    from app.db.models import User
    from app.db.session import async_session
    from app.notifications.service import create_notification

    try:
        async with async_session() as db:
            ids = (await db.execute(
                select(User.id).where(User.is_admin == True, User.is_active == True)  # noqa: E712
            )).scalars().all()
            for user_id in ids:
                await create_notification(db, user_id, "system", title, body=body, link=link)
            return len(ids)
    except Exception as e:  # noqa: BLE001
        logger.warning("관리자 알림을 남기지 못했습니다(%s)", type(e).__name__)
        return 0
