"""관리 › 인프라 › 저장소·백업의 구성 요소별 사용량 — 메일·파일·Git·DB·Redis.

  - 파일: backend 에 마운트된 파일 저장소를 du 로 측정한다. 네트워크 저장소의 연결이 끊겼으면 측정하지 않는다.
  - 메일·Git: 해당 컨테이너의 볼륨을 백업과 같은 헬퍼 컨테이너(읽기 전용)에서 측정한다. 설치되지 않은 구역은 제외한다.
  - DB: pg_database_size, Redis: used_memory(메모리 사용량).
측정할 수 없는 항목은 bytes=None 이다(화면에는 "확인할 수 없음").

파일 수가 많으면 du 에 수 분이 소요되어 프록시의 응답 제한 시간을 초과한다. 따라서 요청은 저장된 결과를 즉시 반환하고 측정은
백그라운드에서 수행한다. 결과와 진행 표시는 Redis 에 저장하여 backend 의 모든 워커가 공용하며, 동시에 하나만 측정한다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import time

from sqlalchemy import text

from app.backup import runner as backup_runner
from app.config import get_settings
from app.db.session import async_session
from app.system.storage_status import prober
from app.zones import zone_installed

logger = logging.getLogger(__name__)

RESULT_KEY = "admin:storage_usage"
BUSY_KEY = "admin:storage_usage:busy"
FRESH_SECONDS = 3600            # 이보다 오래된 결과는 화면을 열 때 다시 측정한다
RESULT_TTL = 7 * 86400
DU_TIMEOUT = 1800
BUSY_TTL = 3 * DU_TIMEOUT + 300  # 측정 중 프로세스가 종료되어도 이 시간 후에는 다시 측정할 수 있다

_tasks: set[asyncio.Task] = set()


async def _redis():
    from app.chat.redis_client import get_redis

    return await get_redis()


def _du_kb(out: str) -> int | None:
    try:
        return int(out.split()[0]) * 1024
    except (ValueError, IndexError):
        return None


def _volume_sizes(run: backup_runner.Runner, want: dict[str, str]) -> dict[str, int | None]:
    """{항목: StackConfig 의 볼륨 필드} → {항목: 바이트}. docker 를 사용할 수 없으면 모두 None."""
    try:
        cfg = backup_runner.discover(run).config
    except backup_runner.BackupError as e:
        logger.info("[storage] 볼륨을 측정할 수 없습니다: %s", e)
        return dict.fromkeys(want)
    return {k: backup_runner._du_bytes(run, cfg, source) if (source := getattr(cfg, field)) else None for k, field in want.items()}


async def _files_size(run: backup_runner.Runner) -> int | None:
    if (await prober.check()).get("reason"):
        return None
    # 읽을 수 없는 하위 폴더가 있으면 종료 코드는 1 이지만 합계는 출력된다
    done = await asyncio.to_thread(run.run, ("du", "-sk", get_settings().storage_root), timeout=DU_TIMEOUT)
    return _du_kb(done.out)


async def _db_size() -> int | None:
    try:
        async with async_session() as db:
            return int((await db.execute(text("SELECT pg_database_size(current_database())"))).scalar() or 0)
    except Exception:  # noqa: BLE001 — PostgreSQL 이 아니거나 권한이 없다
        return None


async def _redis_size() -> int | None:
    try:
        used = (await (await _redis()).info("memory")).get("used_memory")
        return int(used) if used is not None else None
    except Exception:  # noqa: BLE001
        return None


async def measure(run: backup_runner.Runner | None = None) -> dict:
    run = run or backup_runner.SubprocessRunner()
    volumes = {k: f for k, zone, f in (("mail", "mail", "mail_data"), ("gitea", "git", "gitea_data")) if zone_installed(zone)}
    sizes = await asyncio.to_thread(_volume_sizes, run, volumes) if volumes else {}
    sizes.update(storage=await _files_size(run), postgres=await _db_size(), redis=await _redis_size())
    order = ("mail", "storage", "gitea", "postgres", "redis")
    return {"components": [{"key": k, "bytes": sizes[k]} for k in order if k in sizes], "measured_at": int(time.time())}


async def _job() -> None:
    try:
        result = await measure()
    except Exception:  # noqa: BLE001
        logger.exception("[storage] 구성 요소별 사용량을 측정하지 못했습니다")
        # 빈 결과도 저장한다. 저장하지 않으면 화면이 진행 상태를 확인할 때마다 측정이 다시 시작된다
        result = {"components": [], "measured_at": int(time.time())}
    try:
        await (await _redis()).set(RESULT_KEY, json.dumps(result), ex=RESULT_TTL)
    finally:
        try:
            await (await _redis()).delete(BUSY_KEY)
        except Exception as e:  # noqa: BLE001 — BUSY_TTL 이 지나면 해제된다
            logger.warning("[storage] 측정의 진행 표시를 해제하지 못했습니다: %s", e)


async def get_usage(*, refresh: bool = False) -> dict:
    """{components, measured_at, measuring}. 아직 측정하지 않았으면 components 는 None, 측정에 실패했으면 빈 목록이다."""
    r = await _redis()
    raw = await r.get(RESULT_KEY)
    result = json.loads(raw) if raw else {"components": None, "measured_at": None}
    age = time.time() - (result["measured_at"] or 0)
    if (refresh or age > FRESH_SECONDS) and await r.set(BUSY_KEY, "1", nx=True, ex=BUSY_TTL):
        task = asyncio.create_task(_job())
        _tasks.add(task)                  # 참조가 없으면 실행 도중 수집될 수 있다
        task.add_done_callback(_tasks.discard)
    return {**result, "measuring": bool(await r.get(BUSY_KEY))}
