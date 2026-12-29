"""묶음 파일 — 큰 선택 항목의 zip 을 서버에서 먼저 만든 뒤, 이어받기가 가능한 주소로 다운로드한다.

여러 항목의 다운로드는 zip 을 전송하면서 만들므로(app/files/router.py) 연결이 끊기면 처음부터 다시 받아야 한다. 길이를 미리 알 수
없고 같은 내용을 다시 만든다는 보장도 없기 때문이다. 큰 선택은 다음 절차로 처리한다.

1. 화면이 `POST /api/files/bundles {paths, dry_run}` 로 처리 방식을 조회한다. 크기가 기준(관리자 설정, 기본 2GB) 이하이면
   `mode=stream` — 이전과 같이 바로 다운로드한다. 기준을 넘거나 항목이 많아 크기를 바로 셀 수 없으면 `mode=job` 이다.
   저장 공간이나 작업 수의 제한으로 작업을 만들 수 없으면 `mode=stream` 과 사유(reason)를 반환한다 — 다운로드 자체가 거부되지
   않게 한다.
2. 작업 행(file_bundle_jobs)을 추가한다. 워커마다 실행되는 루프가 조건부 UPDATE 로 하나를 선점하여 저장소의
   `.bundles/<id>/` 에 zip 을 만든다. 권한은 이 시점에 다시 확인한다.
3. 작업 중에는 하트비트와 진행률을 행에 기록한다. 서버가 종료되면 작업을 대기 상태로 되돌리고, 그러지 못한 경우에는 하트비트가
   STALE_S 동안 갱신되지 않은 작업을 다른 워커가 인계받는다. 체크포인트(bundle_zip)가 있으므로 완료한 항목 다음부터 이어서 쓴다.
4. 완료되면 알림과 실시간 이벤트(files.bundle)를 보낸다. 다운로드는 Range·If-Range·ETag 를 지원한다. 다운로드할 때마다 공유받은
   항목의 권한을 다시 확인하며, 공유가 해제되었으면 거부한다.
5. 정리 루프(한 워커)가 만료된 zip 과 오래된 행을 삭제한다.

경로는 다른 zip 다운로드와 같이 감사 기록 files.zip.download(kind=bundle)에 남긴다. 다운로드는 files.bundle.download 로 남긴다.
"""

from __future__ import annotations

import asyncio
import errno
import hashlib
import hmac
import json
import logging
import os
import secrets
import shutil
import socket
import threading
import time
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterator

from fastapi import HTTPException
from sqlalchemy import and_, delete, func, or_, select, update

from app.files import bundle_zip as bz
from app.files.bundle_models import FileBundleJob

logger = logging.getLogger(__name__)

EVENT = "files.bundle"
BUNDLES_DIRNAME = ".bundles"
MANIFEST = "items.json"          # [[가상 경로, zip 루트의 이름], …] — 실제로 포함한 항목

# 관리자 설정(system_settings) 키와 기본값
KEY_THRESHOLD_MB = "files.bundle_threshold_mb"
KEY_TTL_HOURS = "files.bundle_ttl_hours"
KEY_MAX_ACTIVE = "files.bundle_max_active_per_user"
KEY_DISK_MARGIN_GB = "files.bundle_disk_margin_gb"
DEFAULT_THRESHOLD_MB = 2048
DEFAULT_TTL_HOURS = 24
DEFAULT_MAX_ACTIVE = 2
DEFAULT_DISK_MARGIN_GB = 5

MAX_KEPT = 5                     # 사용자 한 명이 보관할 수 있는 완성된 묶음 파일 수
MAX_PATHS = 10_000
MAX_GLOBAL_BUILDS = 2            # 서버 전체의 동시 작성 수
MAX_ATTEMPTS = 5                 # 작업 하나를 시작할 수 있는 횟수(재시작 후 이어서 만든 횟수 포함)
POLL_S = 5.0
HEARTBEAT_S = 3.0
STALE_S = 45.0
ESTIMATE_MAX_ENTRIES = 20_000    # 요청 처리 중 크기를 셀 때의 상한. 넘으면 작업으로 처리한다
ESTIMATE_MAX_SECONDS = 1.5
LINK_TTL = timedelta(hours=4)    # 서명 링크의 유효 시간(묶음 파일의 만료를 넘지 않는다)
KEEP_ROWS = timedelta(days=7)    # 종료된 행(만료·실패·취소)의 보관 기간
STUCK_AFTER = timedelta(days=2)
ORPHAN_AFTER_S = 3600            # 행이 없는 폴더를 삭제하기까지의 시간
CLEANUP_INTERVAL_S = 300
CLEANUP_LOCK = "files:bundles:cleanup"
ACTIVE = ("queued", "running")
# 실패 사유(행의 error). 문구는 화면의 번역 파일에 있다(files.bundle.errors.*)
ERRORS = ("no_space", "no_access", "account", "retries", "timeout", "io")

WORKER_ID = f"{socket.gethostname()}:{os.getpid()}:{secrets.token_hex(3)}"

_kick = asyncio.Event()
_state: dict = {"job_id": None, "abort": None, "task": None, "shutting_down": False}


class BundleError(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def session():
    """DB 세션 — 시험에서 교체한다."""
    from app.db.session import async_session

    return async_session()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def bundles_root() -> Path:
    from app.files import service as fs

    return Path(fs.STORAGE_ROOT) / BUNDLES_DIRNAME


def job_dir(job_id: str) -> Path:
    uuid.UUID(job_id)              # 형식 확인 — 경로 조작 차단
    return bundles_root() / job_id


def _remove_dir(job_id: str) -> None:
    try:
        d = job_dir(job_id)
    except ValueError:
        return
    if d.is_dir() and d.parent == bundles_root():
        shutil.rmtree(d, ignore_errors=True)


# ─── 설정 ───


# 관리자 입력 범위: 필드 → (키, 기본값, 최소, 최대, 이름). 기준 크기 0 은 사용 안 함
ADMIN_LIMITS = {
    "bundle_threshold_mb": (KEY_THRESHOLD_MB, DEFAULT_THRESHOLD_MB, 0, 1024 * 1024, "묶음 파일 기준 크기(MB)"),
    "bundle_ttl_hours": (KEY_TTL_HOURS, DEFAULT_TTL_HOURS, 1, 24 * 14, "묶음 파일 보관 시간"),
    "bundle_max_active_per_user": (KEY_MAX_ACTIVE, DEFAULT_MAX_ACTIVE, 1, 20, "사용자당 동시 묶음 작업 수"),
    "bundle_disk_margin_gb": (KEY_DISK_MARGIN_GB, DEFAULT_DISK_MARGIN_GB, 0, 100_000, "묶음 파일의 디스크 여유 공간(GB)"),
}


async def admin_values(db) -> dict[str, int]:
    from app.admin.settings import get_settings_by_prefix

    vals = await get_settings_by_prefix(db, "files.bundle_")
    out = {}
    for field, (key, default, lo, hi, _label) in ADMIN_LIMITS.items():
        try:
            n = int(vals[key]) if vals.get(key) not in (None, "") else default
        except (TypeError, ValueError):
            n = default
        out[field] = max(lo, min(hi, n))
    return out


async def load_policy(db) -> dict:
    v = await admin_values(db)
    return {
        "threshold_bytes": v["bundle_threshold_mb"] * 1024 ** 2,
        "ttl": timedelta(hours=v["bundle_ttl_hours"]),
        "max_active": v["bundle_max_active_per_user"],
        "margin_bytes": v["bundle_disk_margin_gb"] * 1024 ** 3,
    }


# ─── 항목 순회 ───


def walk_files(top: Path) -> Iterator[Path]:
    """top 아래의 일반 파일을 폴더마다 이름순으로 반환한다. 링크는 따라가지 않고, 목록에서 숨기는 이름은 제외한다."""
    from app.files.service import is_hidden_name

    try:
        with os.scandir(top) as it:
            ents = sorted(it, key=lambda e: e.name)
    except OSError:
        return
    for e in ents:
        if is_hidden_name(e.name):
            continue
        try:
            if e.is_dir(follow_symlinks=False):
                yield from walk_files(Path(e.path))
            elif e.is_file(follow_symlinks=False):
                yield Path(e.path)
        except OSError:
            continue


def iter_entries(roots: list[tuple[Path, str]]) -> Iterator[tuple[Path, str]]:
    """(원본, zip 안의 이름). 폴더는 하위 구조를 유지한다."""
    for real, top in roots:
        try:
            if real.is_symlink():
                continue
            if real.is_file():
                yield real, top
            elif real.is_dir():
                for p in walk_files(real):
                    yield p, f"{top}/{p.relative_to(real).as_posix()}"
        except OSError:
            continue


def estimate(reals: list[Path], *, max_entries: int | None = None,
             max_seconds: float | None = None) -> tuple[int, int, bool]:
    """(바이트, 파일 수, 끝까지 세었는지). 상한을 넘으면 그때까지의 값과 False."""
    max_entries = ESTIMATE_MAX_ENTRIES if max_entries is None else max_entries
    max_seconds = ESTIMATE_MAX_SECONDS if max_seconds is None else max_seconds
    total = files = 0
    deadline = time.monotonic() + max_seconds
    for i, (p, _arc) in enumerate(iter_entries([(r, r.name) for r in reals])):
        try:
            total += p.stat(follow_symlinks=False).st_size
            files += 1
        except OSError:
            pass
        if i + 1 >= max_entries or (i % 256 == 0 and time.monotonic() > deadline):
            return total, files, False
    return total, files, True


def count_all(roots: list[tuple[Path, str]], abort: threading.Event | None = None) -> tuple[int, int]:
    """작업을 시작할 때의 정확한 총량(진행률과 필요한 공간의 계산에 사용)."""
    total = files = 0
    for p, arc in iter_entries(roots):
        if abort is not None and abort.is_set():
            raise bz.Aborted()
        try:
            sz = p.stat(follow_symlinks=False).st_size
        except OSError:
            continue
        total += sz
        files += 1
    return total, files


def bundle_name(reals: list[Path]) -> str:
    first = (reals[0].name if reals else "") or "files"
    if len(reals) == 1:
        base = first
    else:
        base = f"{first} 외 {len(reals) - 1}개"
    base = "".join(c for c in base if c not in '\\/:*?"<>|' and ord(c) >= 32).strip() or "files"
    return f"{base[:120]}.zip"


# ─── 응답 ───


def download_path(job_id: str) -> str:
    return f"/api/files/bundles/{job_id}/download"


def view(job: FileBundleJob) -> dict:
    total = job.total_bytes or 0
    pct = 100 if job.status == "ready" else (min(99, int(job.done_bytes * 100 / total)) if total else 0)
    return {
        "id": job.id,
        "name": job.name,
        "status": job.status,
        "error": job.error,
        "total_bytes": job.total_bytes,
        "total_files": job.total_files,
        "done_bytes": job.done_bytes or 0,
        "done_files": job.done_files or 0,
        "skipped": job.skipped or 0,
        "size": job.size,
        "percent": pct,
        "item_count": len(_paths(job)),
        "created_at": _aware(job.created_at),
        "finished_at": _aware(job.finished_at),
        "expires_at": _aware(job.expires_at),
        "download_url": download_path(job.id) if job.status == "ready" else None,
    }


def _paths(job: FileBundleJob) -> list[str]:
    try:
        v = json.loads(job.paths or "[]")
        return [x for x in v if isinstance(x, str)]
    except ValueError:
        return []


async def _emit(job: FileBundleJob) -> None:
    try:
        from app.realtime.events import emit_to_user

        await emit_to_user(job.user_id, {"type": EVENT, "job": view(job)})
    except Exception:  # noqa: BLE001 — 실시간 전송에 실패해도 화면이 주기적으로 조회한다
        logger.debug("[bundles] emit failed", exc_info=True)


def _fmt_size(n: int | None) -> str:
    v = float(n or 0)
    for u in ("B", "KB", "MB", "GB", "TB"):
        if v < 1024 or u == "TB":
            return f"{v:.0f} {u}" if u == "B" else f"{v:.1f} {u}"
        v /= 1024
    return f"{v:.1f} TB"


async def _notify(db, job: FileBundleJob) -> None:
    try:
        from app.notifications.service import create_notification

        if job.status == "ready":
            exp = _aware(job.expires_at)
            hours = max(1, round((exp - _now()).total_seconds() / 3600)) if exp else DEFAULT_TTL_HOURS
            body = f"{job.name} · {_fmt_size(job.size)} · {hours}시간 후 삭제"
            if job.skipped:
                body += f" · 제외된 항목 {job.skipped}개"
            title = "묶음 파일이 준비되었습니다"
        else:
            title, body = "묶음 파일을 만들지 못했습니다", job.name
        await create_notification(db, job.user_id, "system", title=title, body=body, link="/files?bundles=1")
    except Exception:  # noqa: BLE001
        logger.debug("[bundles] notify failed", exc_info=True)


# ─── 제한 ───


def disk_free(path: Path) -> int:
    p = path
    while not p.exists() and p != p.parent:
        p = p.parent
    return shutil.disk_usage(p).free


async def _reserved_by_others(db, exclude_id: str | None) -> int:
    """진행 중인 다른 작업이 앞으로 기록할 바이트(총량을 모르면 0)."""
    rows = (await db.execute(
        select(FileBundleJob.id, FileBundleJob.total_bytes, FileBundleJob.done_bytes)
        .where(FileBundleJob.status.in_(ACTIVE))
    )).all()
    return sum(max(0, (t or 0) - (d or 0)) for i, t, d in rows if i != exclude_id)


async def _limit_reason(db, user_id: str, policy: dict, need: int | None) -> str | None:
    """새 작업을 만들 수 없는 사유: active(동시 작업 수) | kept(보관 수) | space(저장 공간). 만들 수 있으면 None."""
    counts = dict(row._tuple() for row in (await db.execute(
        select(FileBundleJob.status, func.count()).where(FileBundleJob.user_id == user_id)
        .group_by(FileBundleJob.status))).all())
    active = sum(counts.get(s, 0) for s in ACTIVE)
    if active >= policy["max_active"]:
        return "active"
    if active + counts.get("ready", 0) >= MAX_KEPT:
        return "kept"
    free = await asyncio.to_thread(disk_free, bundles_root())
    if free - await _reserved_by_others(db, None) < (need or 0) + policy["margin_bytes"]:
        return "space"
    return None


def _limit_error(reason: str, policy: dict) -> BundleError:
    if reason == "active":
        return BundleError(429, f"묶음 파일은 동시에 {policy['max_active']}개까지 만들 수 있습니다. 진행 중인 작업이 끝난 뒤 다시 시도하십시오")
    if reason == "kept":
        return BundleError(429, f"묶음 파일은 {MAX_KEPT}개까지 보관할 수 있습니다. 기존 묶음 파일을 삭제한 뒤 다시 시도하십시오")
    return BundleError(507, "저장 공간이 부족하여 묶음 파일을 만들 수 없습니다. 항목을 나누어 다운로드하거나 관리자에게 문의하십시오")


# ─── 요청 ───


async def plan_or_create(db, user, paths: list[str], *, dry_run: bool, force_job: bool = False,
                         request=None) -> dict:
    """선택을 바로 다운로드할지(mode=stream) 작업으로 만들지(mode=job) 판정한다. dry_run 이 아니면 작업을 만든다."""
    from app.files import access as acc
    from app.files import download_audit

    clean = list(dict.fromkeys(p for p in ((x or "").strip().strip("/") for x in paths) if p))
    if not clean:
        raise BundleError(400, "다운로드할 항목을 선택하십시오")
    if len(clean) > MAX_PATHS:
        if dry_run:
            return {"mode": "stream", "reason": "paths"}
        raise BundleError(400, f"한 번에 {MAX_PATHS:,}개까지 선택할 수 있습니다")
    policy = await load_policy(db)
    if not policy["threshold_bytes"]:
        if dry_run:
            return {"mode": "stream"}
        raise BundleError(409, "묶음 파일을 사용하지 않는 서버입니다")
    accs = []
    for vp in clean:
        a = await acc.resolve(db, user, vp, "view")       # 403·404 는 그대로 전달한다
        if not a.real.exists():
            raise BundleError(404, f"항목을 찾을 수 없습니다: {vp.rsplit('/', 1)[-1]}")
        accs.append(a)
    reals = [a.real for a in accs]

    total, files, exact = await asyncio.to_thread(estimate, reals)
    big = (not exact) or total > policy["threshold_bytes"]
    est = {"bytes": total, "files": files, "exact": exact, "threshold_bytes": policy["threshold_bytes"]}
    if not big and not force_job:
        return {"mode": "stream", "estimate": est}

    encoded = json.dumps(clean, ensure_ascii=False)
    same = (await db.execute(
        select(FileBundleJob).where(FileBundleJob.user_id == user.id, FileBundleJob.status.in_(ACTIVE),
                                    FileBundleJob.paths == encoded).limit(1))).scalar_one_or_none()
    if same is not None:                      # 같은 선택을 이미 만들고 있다 — 중복해서 만들지 않는다
        return {"mode": "job", "estimate": est, "job": view(same)}
    # 헤더를 포함한 크기. 바로 셀 수 없으면 작업을 시작할 때 정확한 총량으로 다시 확인한다
    reason = await _limit_reason(db, user.id, policy, total + files * 400)
    if dry_run:
        return {"mode": "stream", "reason": reason, "estimate": est} if reason else {"mode": "job", "estimate": est}
    if reason:
        raise _limit_error(reason, policy)

    job = FileBundleJob(id=str(uuid.uuid4()), user_id=user.id, name=bundle_name(reals), paths=encoded, status="queued",
                        total_bytes=total if exact else None, total_files=files if exact else None, created_at=_now())
    db.add(job)
    await db.commit()
    await download_audit.record(db, user, "files.zip.download", accs, request,
                                extra={"kind": "bundle", "bundle_id": job.id})
    _kick.set()
    await _emit(job)
    return {"mode": "job", "estimate": est, "job": view(job)}


async def list_jobs(db, user_id: str) -> list[dict]:
    rows = (await db.execute(
        select(FileBundleJob).where(FileBundleJob.user_id == user_id)
        .order_by(FileBundleJob.created_at.desc()).limit(30)
    )).scalars().all()
    return [view(j) for j in rows]


async def get_owned(db, user_id: str, job_id: str) -> FileBundleJob:
    job = await db.get(FileBundleJob, job_id)
    if job is None or job.user_id != user_id:
        raise BundleError(404, "묶음 파일을 찾을 수 없습니다")
    return job


async def cancel_or_remove(db, user, job_id: str) -> dict:
    """진행 중이면 취소하고, 종료되었으면 행과 파일을 삭제한다."""
    job = await get_owned(db, user.id, job_id)
    prev = job.status
    if prev in ACTIVE:
        job.status, job.finished_at, job.claimed_by = "canceled", _now(), None
        await db.commit()
        if prev == "queued":
            await asyncio.to_thread(_remove_dir, job.id)
        # running 이면 작업 중인 워커가 하트비트에서 확인하고 중단한 뒤 삭제한다
        await _emit(job)
        return {"ok": True, "status": "canceled"}
    await asyncio.to_thread(_remove_dir, job.id)
    await db.delete(job)
    await db.commit()
    return {"ok": True, "status": "removed"}


# ─── 다운로드 권한 ───


def _sig(job: FileBundleJob, owner, exp: int) -> str:
    from app.config import get_settings

    key = (get_settings().secret_key or "").encode()
    msg = f"files-bundle|{job.id}|{job.user_id}|{owner.token_version or 0}|{exp}"
    return hmac.new(key, msg.encode(), hashlib.sha256).hexdigest()[:40]


def signed_link(job: FileBundleJob, owner) -> dict:
    """로그인하지 않고 다운로드할 수 있는 주소(다운로드 관리자, 쿠키를 사용하지 않는 앱). 비밀번호를 변경하거나 모든 세션을 종료하면
    무효가 된다."""
    exp_dt = min(_now() + LINK_TTL, _aware(job.expires_at) or (_now() + LINK_TTL))
    exp = int(exp_dt.timestamp())
    return {"url": f"{download_path(job.id)}?exp={exp}&sig={_sig(job, owner, exp)}",
            "expires_at": datetime.fromtimestamp(exp, tz=timezone.utc)}


def check_sig(job: FileBundleJob, owner, exp: object, sig: object) -> bool:
    try:
        exp_i = int(exp)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return False
    if not isinstance(sig, str) or not sig.isascii() or exp_i < int(time.time()):
        return False
    return hmac.compare_digest(sig, _sig(job, owner, exp_i))


def _saved_items(d: Path) -> list[tuple[str, str]] | None:
    """작업 폴더에 저장한 (가상 경로, zip 루트의 이름) 목록. 없거나 읽을 수 없으면 None."""
    try:
        return [(str(vp), str(name)) for vp, name in json.loads((d / MANIFEST).read_text(encoding="utf-8"))]
    except (OSError, ValueError, TypeError):
        return None


async def still_permitted(db, user, job: FileBundleJob) -> bool:
    """묶음 파일에 포함된 항목을 지금도 열람할 수 있는지 확인한다. 본인 영역(my/)과, 만들 때 권한이 없어 제외한 항목은 확인하지 않는다."""
    from app.files import access as acc

    saved = await asyncio.to_thread(_saved_items, job_dir(job.id))
    shares: set[str] = set()
    for vp in [vp for vp, _n in saved] if saved is not None else _paths(job):
        if vp == "my" or vp.startswith("my/"):
            continue
        parsed = acc.parse_shared(vp)
        if parsed:
            if parsed[0] in shares:
                continue
            if await acc.accessible_share(db, parsed[0], user) is None:
                return False
            shares.add(parsed[0])
            continue
        try:
            await acc.resolve(db, user, vp, "view")
        except HTTPException:
            return False
    return True


def ready_file(job: FileBundleJob) -> Path:
    if job.status in ACTIVE:
        raise BundleError(409, "묶음 파일이 아직 준비되지 않았습니다")
    exp = _aware(job.expires_at)
    f = job_dir(job.id) / bz.FINAL_NAME
    if job.status != "ready" or (exp and exp < _now()) or not f.is_file():
        raise BundleError(410, "묶음 파일이 만료되었거나 삭제되었습니다. 파일 화면에서 다시 다운로드하십시오")
    return f


# ─── 실행 ───


async def claim_next() -> str | None:
    """대기 중이거나 하트비트가 중단된 작업 하나를 조건부 UPDATE 로 선점하고 id 를 반환한다."""
    now = _now()
    stale = now - timedelta(seconds=STALE_S)
    claimable = or_(
        FileBundleJob.status == "queued",
        and_(FileBundleJob.status == "running",
             or_(FileBundleJob.heartbeat_at.is_(None), FileBundleJob.heartbeat_at < stale)),
    )
    async with session() as db:
        live = (await db.execute(
            select(func.count()).select_from(FileBundleJob)
            .where(FileBundleJob.status == "running", FileBundleJob.heartbeat_at >= stale)
        )).scalar() or 0
        if live >= MAX_GLOBAL_BUILDS:
            return None
        ids = (await db.execute(
            select(FileBundleJob.id).where(claimable).order_by(FileBundleJob.created_at).limit(5)
        )).scalars().all()
        for jid in ids:
            res = await db.execute(
                update(FileBundleJob).where(FileBundleJob.id == jid, claimable).values(
                    status="running", claimed_by=WORKER_ID, heartbeat_at=now,
                    attempts=FileBundleJob.attempts + 1,
                    started_at=func.coalesce(FileBundleJob.started_at, now),
                ).execution_options(synchronize_session=False)
            )
            if res.rowcount == 1:
                await db.commit()
                return jid
        await db.commit()
    return None


async def _finish(job_id: str, **values) -> FileBundleJob | None:
    """이 워커가 선점한 작업만 종료 상태로 변경한다. 취소되었거나 다른 워커가 인계받았으면 None."""
    async with session() as db:
        res = await db.execute(
            update(FileBundleJob).where(FileBundleJob.id == job_id, FileBundleJob.claimed_by == WORKER_ID,
                                        FileBundleJob.status == "running")
            .values(claimed_by=None, **values).execution_options(synchronize_session=False)
        )
        await db.commit()
        if res.rowcount != 1:
            return None
        job = await db.get(FileBundleJob, job_id)
        if job is not None and job.status in ("ready", "failed"):
            await _emit(job)
            await _notify(db, job)
        return job


async def _fail(job_id: str, error: str) -> None:
    # 다른 워커가 인계받은 작업의 파일을 삭제하지 않도록 행을 먼저 변경한다
    if await _finish(job_id, status="failed", error=error, finished_at=_now()) is not None:
        await asyncio.to_thread(_remove_dir, job_id)


async def _heartbeat_until(fut, job_id: str, abort: threading.Event, progress: bz.Progress | None = None,
                           skipped: int = 0, margin: int = 0) -> str | None:
    """스레드 작업(fut)이 끝날 때까지 하트비트와 진행률을 기록한다.

    중단시킨 경우 사유를 반환한다: lost(취소되었거나 다른 워커가 인계받음), space(남은 공간이 여유 공간의 절반 미만).
    """
    why = None
    while not fut.done():
        await asyncio.wait({fut}, timeout=HEARTBEAT_S)
        vals: dict = {"heartbeat_at": _now()}
        if progress is not None:
            vals.update(done_bytes=progress.bytes, done_files=progress.files, skipped=skipped + progress.skipped)
        async with session() as db:
            res = await db.execute(
                update(FileBundleJob).where(FileBundleJob.id == job_id, FileBundleJob.claimed_by == WORKER_ID,
                                            FileBundleJob.status == "running")
                .values(**vals).execution_options(synchronize_session=False)
            )
            await db.commit()
            if res.rowcount != 1 and not abort.is_set():
                why = "lost"
                abort.set()
            if progress is not None and not fut.done() and not abort.is_set():
                if margin and await asyncio.to_thread(disk_free, bundles_root()) < margin // 2:
                    why = "space"
                    abort.set()
                    continue
                j = await db.get(FileBundleJob, job_id)
                if j is not None:
                    await _emit(j)
    return why


def _manifest(d: Path, items: list[tuple[str, Path]]) -> list[tuple[Path, str]]:
    """항목마다 zip 루트에서 사용할 이름을 정한다. 이어서 만들 때는 처음에 정한 이름을 그대로 사용한다.

    권한 변경이나 삭제로 항목의 구성이 바뀌었으면 처음부터 다시 만든다. 그대로 이어서 쓰면 권한을 잃은 항목이 zip 에 남고,
    이름이 다시 배정되어 다른 파일을 이미 포함한 것으로 잘못 판정한다.
    """
    from app.files.router import _top_names

    vps = [vp for vp, _r in items]
    with bz.exclusive(d):              # 인계 직후에는 이전 워커가 아직 작성 중일 수 있다. 그 워커의 파일을 삭제하지 않는다
        saved = _saved_items(d)
        if saved is not None and [vp for vp, _n in saved] == vps:
            return [(real, name) for (_vp, real), (_v, name) in zip(items, saved)]
        for f in (bz.CKPT_NAME, bz.PART_NAME, bz.FINAL_NAME, MANIFEST):
            (d / f).unlink(missing_ok=True)
        names = _top_names([r for _vp, r in items])
        (d / MANIFEST).write_text(json.dumps(list(zip(vps, names)), ensure_ascii=False), encoding="utf-8")
        return [(real, name) for (_vp, real), name in zip(items, names)]


async def run_job(job_id: str) -> None:
    """선점한 작업 하나를 만든다."""
    abort = threading.Event()
    _state.update(job_id=job_id, abort=abort)
    progress = bz.Progress()
    try:
        await _run(job_id, abort, progress)
    except bz.Aborted:
        if _state["shutting_down"]:
            # 서버 종료 — 체크포인트를 유지하고 대기 상태로 되돌린다. 새 프로세스가 이어서 만든다
            async with session() as db:
                await db.execute(update(FileBundleJob).where(
                    FileBundleJob.id == job_id, FileBundleJob.claimed_by == WORKER_ID,
                    FileBundleJob.status == "running").values(
                    status="queued", claimed_by=None, done_bytes=progress.bytes, done_files=progress.files,
                ).execution_options(synchronize_session=False))
                await db.commit()
    except asyncio.CancelledError:
        abort.set()
        raise
    except Exception:  # noqa: BLE001
        logger.exception("[bundles] job %s crashed", job_id)
        await _fail(job_id, "io")
    finally:
        _state.update(job_id=None, abort=None)
    async with session() as db:
        j = await db.get(FileBundleJob, job_id)
    if j is None or j.status == "canceled":
        await asyncio.to_thread(_remove_dir, job_id)


async def _run(job_id: str, abort: threading.Event, progress: bz.Progress) -> None:
    from app.db.models import User
    from app.files import access as acc

    async with session() as db:
        job = await db.get(FileBundleJob, job_id)
        if job is None or job.claimed_by != WORKER_ID:
            return
        if job.attempts > MAX_ATTEMPTS:
            return await _fail(job_id, "retries")
        user = await db.get(User, job.user_id)
        if user is None or not user.is_active:
            return await _fail(job_id, "account")
        items: list[tuple[str, Path]] = []
        paths = _paths(job)
        for vp in paths:
            try:
                a = await acc.resolve(db, user, vp, "view")     # 현재 권한으로 다시 확인한다
            except HTTPException:
                continue
            if a.real.exists():
                items.append((vp, a.real))
        skipped = len(paths) - len(items)
        if not items:
            return await _fail(job_id, "no_access")
        policy = await load_policy(db)
    margin = policy["margin_bytes"]

    d = job_dir(job_id)
    roots = await asyncio.to_thread(_manifest, d, items)
    counting = asyncio.ensure_future(asyncio.to_thread(count_all, roots, abort))
    await _heartbeat_until(counting, job_id, abort)
    total, files = counting.result()          # 중단되었으면 Aborted
    have = (d / bz.PART_NAME).stat().st_size if (d / bz.PART_NAME).is_file() else 0
    need = max(0, total - have) + files * 400 + 1024 * 1024
    async with session() as db:
        free = await asyncio.to_thread(disk_free, bundles_root())
        if free - await _reserved_by_others(db, job_id) < need + margin:
            return await _fail(job_id, "no_space")
        await db.execute(update(FileBundleJob).where(FileBundleJob.id == job_id, FileBundleJob.claimed_by == WORKER_ID)
                         .values(total_bytes=total, total_files=files, skipped=skipped, heartbeat_at=_now())
                         .execution_options(synchronize_session=False))
        await db.commit()

    build = asyncio.ensure_future(asyncio.to_thread(bz.build, d, iter_entries(roots), progress, abort))
    why = await _heartbeat_until(build, job_id, abort, progress, skipped, margin)
    try:
        _path, size, n = build.result()
    except bz.Aborted:
        if why == "space":
            return await _fail(job_id, "no_space")
        raise
    except OSError as e:
        logger.warning("[bundles] build failed %s: %s", job_id, e)
        return await _fail(job_id, "no_space" if e.errno == errno.ENOSPC else "io")
    now = _now()
    await _finish(job_id, status="ready", size=size, done_bytes=progress.bytes, done_files=n, total_files=n,
                  skipped=skipped + progress.skipped, finished_at=now, expires_at=now + policy["ttl"], error=None)


async def run_runner() -> None:
    """워커마다 하나씩 실행하며, 한 번에 작업 하나를 처리한다."""
    await asyncio.sleep(3 + (os.getpid() % 7))     # 여러 워커가 동시에 조회하지 않게 한다
    while not _state["shutting_down"]:
        try:
            jid = await claim_next()
            if jid:
                task = asyncio.ensure_future(run_job(jid))
                _state["task"] = task
                try:
                    await asyncio.shield(task)
                finally:
                    _state["task"] = None
                continue
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("[bundles] runner tick failed")
        _kick.clear()
        try:
            await asyncio.wait_for(_kick.wait(), timeout=POLL_S)
        except asyncio.TimeoutError:
            pass


async def shutdown(timeout: float = 4.0) -> None:
    """서버를 종료할 때 진행 중인 작업을 중단하고 대기 상태로 되돌린다(체크포인트 유지)."""
    _state["shutting_down"] = True
    ab = _state.get("abort")
    task = _state.get("task")
    if ab is not None:
        ab.set()
    if task is not None and not task.done():
        try:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)
        except Exception:  # noqa: BLE001
            pass


# ─── 정리 ───


async def cleanup_once() -> dict:
    now = _now()
    stats = {"expired": 0, "rows": 0, "orphans": 0, "stuck": 0}
    async with session() as db:
        due = (await db.execute(
            select(FileBundleJob).where(FileBundleJob.status == "ready", FileBundleJob.expires_at < now)
        )).scalars().all()
        for j in due:
            await asyncio.to_thread(_remove_dir, j.id)
            j.status = "expired"
            await db.commit()
            stats["expired"] += 1
        stuck = (await db.execute(
            select(FileBundleJob).where(FileBundleJob.status.in_(ACTIVE), FileBundleJob.created_at < now - STUCK_AFTER)
        )).scalars().all()
        for j in stuck:
            await asyncio.to_thread(_remove_dir, j.id)
            j.status, j.error, j.claimed_by, j.finished_at = "failed", "timeout", None, now
            stats["stuck"] += 1
        await db.commit()
        old = (await db.execute(
            select(FileBundleJob.id).where(FileBundleJob.status.in_(("expired", "failed", "canceled")),
                                           FileBundleJob.created_at < now - KEEP_ROWS)
        )).scalars().all()
        for jid in old:
            await asyncio.to_thread(_remove_dir, jid)
        if old:
            await db.execute(delete(FileBundleJob).where(FileBundleJob.id.in_(old)))
            stats["rows"] = len(old)
        await db.commit()
        keep = set((await db.execute(
            select(FileBundleJob.id).where(FileBundleJob.status.in_(("queued", "running", "ready")))
        )).scalars().all())

    def _orphans() -> int:
        root = bundles_root()
        n = 0
        if not root.is_dir():
            return 0
        for e in os.scandir(root):
            if e.name in keep or not e.is_dir(follow_symlinks=False):
                continue
            try:
                if time.time() - e.stat(follow_symlinks=False).st_mtime < ORPHAN_AFTER_S:
                    continue
                uuid.UUID(e.name)
            except (OSError, ValueError):
                continue
            shutil.rmtree(e.path, ignore_errors=True)
            n += 1
        return n

    stats["orphans"] = await asyncio.to_thread(_orphans)
    if any(stats.values()):
        logger.info("[bundles] cleanup %s", stats)
    return stats


async def run_cleanup(interval_seconds: int = CLEANUP_INTERVAL_S) -> None:
    """만료 정리 — 잠금을 획득한 워커 하나만 실행한다(app.jobs.lock)."""
    from app.jobs.lock import run_exclusive

    await asyncio.sleep(90)
    while True:
        try:
            await run_exclusive(CLEANUP_LOCK, max(60, interval_seconds - 30), cleanup_once)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("[bundles] cleanup failed")
        await asyncio.sleep(interval_seconds)
