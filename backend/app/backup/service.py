"""관리 화면의 백업 — 기록(BackupRecord)을 저장하며 app/backup/runner.py 를 실행한다.

백업 형식은 단일하다(app/backup/format.py): `BACKUP_ROOT/<시각>-full/` 하위의 manifest.json 과 항목별 파일.
CLI(`python -m app.cli backup create`)·scripts/backup.sh·설치 관리자의 업데이트 전 백업이 동일 형식을 생성한다.

복원은 본 모듈에 없다. backend 가 자신을 중지하고 DB 를 교체할 수는 없으므로, 복원은 backend 외부에서
(`scripts/restore.sh` → `python -m app.cli restore`, 또는 설치 관리자) 수행한다 — docs/data-safety.md.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import select

from app.backup import format as fmt
from app.backup import runner
from app.backup.models import BackupRecord
from app.db.models import SystemSetting

logger = logging.getLogger(__name__)

BACKUP_ROOT = Path(os.getenv("BACKUP_ROOT", "/backups"))

# 파일 저장소의 백업 포함 여부(관리 설정). 로컬 저장소인 경우에만 유효 — NFS 이면 포함하지 않음
SETTING_INCLUDE_FILES = "backup.include_files"

# 보관 기간과 무관하게 유지하는 최근 백업 수. 백업이 계속 실패해도 마지막 정상 백업이 삭제되지 않게 한다
KEEP_RECENT = 3
# 기록을 저장한 직후에는 백업 스레드가 아직 잠금을 획득하지 않았을 수 있다 — 이 시간 이내의 '진행 중' 기록은 판정하지 않는다
RUNNING_GRACE = timedelta(minutes=5)
INTERRUPTED = "서버가 재시작되어 백업이 중단되었습니다"


async def include_files_setting(db) -> bool:
    row = (await db.execute(select(SystemSetting).where(SystemSetting.key == SETTING_INCLUDE_FILES))).scalar_one_or_none()
    return (row.value if row and row.value is not None else "true") == "true"


def _components(result: runner.BackupResult) -> dict[str, str]:
    """기록에 저장할 항목별 결과 — ok / skip: 이유 / fail."""
    comps = {item: "ok" for item in result.manifest.get("items", {})}
    for item, reason in (result.manifest.get("skipped") or {}).items():
        comps[item] = "fail" if reason == "failed" else f"skip: {reason}"
    return comps


async def run_backup(db, *, kind: str = "manual", user_id: str = "") -> BackupRecord:
    """전체 백업 하나를 생성하고 기록을 저장한다. 실패 시 기록에 status="failed" 와 error(사유)를 저장한다."""
    rec = BackupRecord(status="running", kind=kind, path="", created_by=user_id, components="{}")
    db.add(rec)
    await db.commit()
    try:
        include_files = await include_files_setting(db)
        await db.commit()                 # 백업이 끝날 때까지(수 시간) 트랜잭션과 연결을 점유하지 않는다
        result = await asyncio.to_thread(
            runner.create_backup, BACKUP_ROOT, kind=fmt.KIND_FULL, include_files=include_files, log=logger.info,
        )
        rec.path = str(result.path)
        rec.status = result.status
        rec.components = json.dumps(_components(result), ensure_ascii=False)
        rec.size_bytes = result.size_bytes
        rec.error = "; ".join(result.failures)[:2000]
        await db.commit()
        logger.info("[backup] %s status=%s size=%d", result.path.name, rec.status, rec.size_bytes)
    except Exception as e:  # noqa: BLE001 — 사전 검사 거부·DB 덤프 실패 등: 기록에 그대로 저장
        rec.status = "failed"
        rec.error = str(e)[:2000]
        await db.commit()
        if isinstance(e, fmt.BackupError):
            logger.error("[backup] 실패: %s", e)
        else:
            logger.exception("[backup] 실패: %s", e)
    return rec


def verify_record(rec: BackupRecord) -> list[str]:
    """기록이 가리키는 백업의 파일을 manifest 의 해시와 대조한다. 반환값: 문제 목록."""
    if not rec.path or not Path(rec.path).is_dir():
        return ["백업 파일을 찾을 수 없습니다"]
    try:
        return fmt.verify(fmt.open_backup(rec.path))
    except fmt.BackupError as e:
        return [str(e)]


async def list_backups(db) -> list[BackupRecord]:
    rows = (await db.execute(select(BackupRecord).order_by(BackupRecord.created_at.desc()))).scalars().all()
    return list(rows)


async def delete_backup(db, backup_id: str) -> bool:
    rec = await db.get(BackupRecord, backup_id)
    if not rec:
        return False
    try:
        # 기록의 경로가 백업 위치 직하위인 경우에만 삭제(기록이 잘못된 경로를 가리켜도 다른 대상을 삭제하지 않도록 함)
        target = Path(rec.path) if rec.path else None
        if target and target.is_dir() and target.parent.resolve() == BACKUP_ROOT.resolve():
            shutil.rmtree(target, ignore_errors=True)
    except Exception:
        pass
    await db.delete(rec)
    await db.commit()
    return True


def _usable(rec: BackupRecord) -> bool:
    """복원에 사용할 수 있는 기록 — DB 를 포함하고(success·partial) 파일이 남아 있다."""
    return rec.status in ("success", "partial") and bool(rec.path) and Path(rec.path).is_dir()


async def apply_retention(db, days: int) -> int:
    """days 보다 오래된 백업을 삭제한다. 반환값: 삭제 개수.

    완료된 백업(success)과 사용 가능한 백업(partial 포함)의 최근 KEEP_RECENT 개씩은 기간과 무관하게 유지한다. 기간만으로
    삭제하면 백업이 보관 기간 이상 연속으로 실패할 때 마지막 정상 백업까지 삭제된다. 진행 중인 기록은 삭제하지 않는다.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(days=days)
    rows = await list_backups(db)                     # 최신순
    usable = [r for r in rows if _usable(r)]
    keep = {r.id for r in [r for r in usable if r.status == "success"][:KEEP_RECENT] + usable[:KEEP_RECENT]}
    old = (await db.execute(select(BackupRecord.id).where(
        BackupRecord.created_at < cutoff, BackupRecord.status != "running"))).scalars().all()
    n = 0
    for rec_id in old:
        if rec_id not in keep and await delete_backup(db, rec_id):
            n += 1
    return n


async def recover(db) -> int:
    """서버 재시작으로 중단된 백업을 정리한다 — 불완전한 폴더를 삭제하고, 중지된 Git 을 다시 시작하고, 기록을 실패로 변경한다.

    기동 시와 예약 검사마다 호출한다. 여러 워커가 동시에 호출해도 파일 잠금으로 한 번만 처리된다. 반환값: 변경한 기록 수.
    """
    await asyncio.to_thread(runner.recover_interrupted, BACKUP_ROOT, log=logger.warning)
    stale = (await db.execute(select(BackupRecord).where(
        BackupRecord.status == "running", BackupRecord.created_at < datetime.now(timezone.utc) - RUNNING_GRACE,
    ))).scalars().all()
    if not stale or await asyncio.to_thread(runner.full_backup_running, BACKUP_ROOT):
        return 0
    for rec in stale:
        rec.status, rec.error = "failed", INTERRUPTED
    await db.commit()
    return len(stale)


async def run_scheduled(db, retention_days: int) -> BackupRecord:
    """예약 백업 한 번 — 생성 후 보관 기간을 적용하고, 완료되지 않았으면 관리자에게 알린다."""
    rec = await run_backup(db, kind="scheduled")
    if rec.status != "failed":            # 실패한 날에는 삭제하지 않는다
        removed = await apply_retention(db, retention_days)
        if removed:
            logger.info("[backup] retention removed %d", removed)
    if rec.status != "success":
        await notify_admins(db, rec)
    return rec


async def notify_admins(db, rec: BackupRecord) -> int:
    """예약 백업의 실패·일부 실패를 관리자에게 알린다. 알리지 못해도 백업 결과에는 영향이 없다."""
    try:
        from app.db.models import User
        from app.notifications.service import create_notification

        title = "예약 백업에 실패했습니다" if rec.status == "failed" else "예약 백업의 일부 항목이 저장되지 않았습니다"
        body = (rec.error or "")[:500]
        ids = (await db.execute(
            select(User.id).where(User.is_admin == True, User.is_active == True)  # noqa: E712
        )).scalars().all()
        for user_id in ids:
            await create_notification(db, user_id, "system", title, body=body, link="/admin/storage#backup")
        return len(ids)
    except Exception as e:  # noqa: BLE001
        logger.warning("[backup] 관리자 알림을 남기지 못했습니다(%s)", type(e).__name__)
        return 0
