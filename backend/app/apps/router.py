"""앱(모바일 APK) 브랜드 빌드 — 본 워크스페이스 URL을 server.url로 내장한 APK 자동 생성.

빌드는 backend가 docker(소켓)로 jw-android-builder 이미지를 실행해 수행. 산출물은
ws-storage-data 볼륨의 /storage/apps/workspace-android.apk → 기존 /api/apps/android 로 배포.
"""
import asyncio
import os
import re
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth.deps import get_current_user
from app.auth.sessions import client_ip
from app.config import get_settings
from app.db.models import SystemSetting, User
from app.db.session import async_session, get_db

router = APIRouter(prefix="/api/admin/apps", tags=["apps-build"])
settings = get_settings()

# 빌드 1회의 상한(초). 이보다 오래 building 이면 중단된 것으로 판정한다(백엔드 교체·재시작으로 작업이 소실된 경우)
BUILD_TIMEOUT = 900
STALE_AFTER = BUILD_TIMEOUT + 60
# 단일 실행 락(Redis, app/jobs/lock.py) — 워커 8개 중 하나만 실행하며, 백엔드가 재시작되어도 TTL 동안은 다시 시작하지 않는다
LOCK_NAME = "apps:build"
# 호스트의 빌드 컨테이너 이름 — 같은 이름이 이미 실행 중이면 docker 가 새 실행을 거부한다(재시작 후의 중복 방지)
BUILD_CONTAINER = "jw-android-build"

_CTRL_RE = re.compile(r"[\x00-\x1f\x7f]")


def _admin(user: User) -> None:
    if not getattr(user, "is_admin", False):
        raise HTTPException(status_code=403, detail="관리자만 가능합니다")


async def _get(db, key: str, default: str = "") -> str:
    r = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    s = r.scalar_one_or_none()
    return s.value if s and s.value is not None else default


async def _set(db, key: str, value: str) -> None:
    r = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    s = r.scalar_one_or_none()
    if s:
        s.value = value
    else:
        db.add(SystemSetting(key=key, value=value))


def _parse_iso(v: str) -> datetime | None:
    try:
        d = datetime.fromisoformat(v)
    except (TypeError, ValueError):
        return None
    return d if d.tzinfo else d.replace(tzinfo=timezone.utc)


async def _build_state(db) -> dict:
    """빌드 상태. building 이나 시작 시각이 없거나 STALE_AFTER 를 초과했으면 failed 로 변경하여 저장한다."""
    status = await _get(db, "app.build.status", "idle")
    started = await _get(db, "app.build.started")
    if status == "building":
        st = _parse_iso(started)
        if st is None or datetime.now(timezone.utc) - st > timedelta(seconds=STALE_AFTER):
            status = "failed"
            await _set(db, "app.build.status", "failed")
            await _set(db, "app.build.error", "빌드가 제한 시간 안에 완료되지 않아 중단된 것으로 처리했습니다(빌드 중 백엔드 재시작 등). 다시 빌드하십시오.")
            await _set(db, "app.build.finished", datetime.now(timezone.utc).isoformat())
            await db.commit()
    return {
        "status": status,
        "started": started,
        "finished": await _get(db, "app.build.finished"),
        "error": await _get(db, "app.build.error"),
    }


def validate_target_url(raw: str) -> str:
    """APK 에 내장할 접속 주소 — http(s) 절대 주소만 허용한다. 사용자 정보·공백·제어 문자·프래그먼트는 거부한다."""
    v = (raw or "").strip()
    if not v:
        return ""
    if len(v) > 500 or _CTRL_RE.search(v) or " " in v:
        raise HTTPException(status_code=400, detail="접속 주소 형식이 올바르지 않습니다")
    try:
        u = urlsplit(v)
        _ = u.port  # 잘못된 포트면 ValueError
    except ValueError:
        raise HTTPException(status_code=400, detail="접속 주소 형식이 올바르지 않습니다") from None
    if u.scheme not in ("http", "https") or not u.hostname or u.username or u.password or u.fragment:
        raise HTTPException(status_code=400, detail="접속 주소는 http(s)://호스트 형식이어야 합니다")
    return v.rstrip("/")


class AppConfig(BaseModel):
    target_url: str | None = None
    app_name: str | None = None


@router.get("/config")
async def get_config(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    st = await _build_state(db)
    return {
        "target_url": await _get(db, "app.target_url") or settings.app_url,
        "app_name": await _get(db, "app.app_name", "Just Workspace"),
        "build_status": st["status"],  # idle|building|success|failed
        "build_started": st["started"],
        "build_finished": st["finished"],
        "build_error": st["error"],
        "builder_ready": bool(os.getenv("JW_HOST_REPO")),
    }


@router.put("/config")
async def put_config(body: AppConfig, request: Request, user: User = Depends(get_current_user),
                     db: AsyncSession = Depends(get_db)):
    _admin(user)
    changed: dict = {}
    if body.target_url is not None:
        url = validate_target_url(body.target_url)
        old = await _get(db, "app.target_url")
        if url != old:
            await _set(db, "app.target_url", url)
            changed["target_url"] = {"from": old, "to": url}
    if body.app_name is not None:
        name = body.app_name.strip() or "Just Workspace"
        if len(name) > 60 or _CTRL_RE.search(name):
            raise HTTPException(status_code=400, detail="앱 이름은 제어 문자 없이 60자 이하여야 합니다")
        old = await _get(db, "app.app_name", "Just Workspace")
        if name != old:
            await _set(db, "app.app_name", name)
            changed["app_name"] = {"from": old, "to": name}
    if changed:
        await audit.log_action(db, user.id, "settings.apps.update", "settings", "apps", changed,
                               client_ip(request) or None)
    return {"ok": True}


async def _try_lock() -> bool:
    from app.jobs.lock import try_acquire
    return await try_acquire(LOCK_NAME, ttl=STALE_AFTER)


async def _unlock() -> None:
    from app.jobs.lock import release
    await release(LOCK_NAME)


_tasks: set = set()


def _spawn(coro):
    """빌드 작업을 시작한다(참조를 유지하여 GC 로 수거되지 않도록 한다)."""
    t = asyncio.create_task(coro)
    _tasks.add(t)
    t.add_done_callback(_tasks.discard)
    return t


async def _stop_build(proc) -> None:
    """시간 초과 — docker CLI 와 호스트의 빌드 컨테이너를 함께 종료한다(남으면 다음 빌드가 이름 충돌로 거부된다)."""
    try:
        if proc is not None and proc.returncode is None:
            proc.kill()
    except ProcessLookupError:
        pass
    try:
        p = await asyncio.create_subprocess_exec("docker", "rm", "-f", BUILD_CONTAINER,
                                                 stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(p.wait(), timeout=30)
    except Exception:  # noqa: BLE001
        pass


@router.post("/build", status_code=202)
async def build(request: Request, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    repo = os.getenv("JW_HOST_REPO")
    if not repo:
        raise HTTPException(status_code=400, detail="JW_HOST_REPO 미설정 — compose에 호스트 리포 경로를 지정하십시오")
    if (await _build_state(db))["status"] == "building":
        raise HTTPException(status_code=409, detail="이미 빌드가 진행 중입니다")
    if not await _try_lock():
        raise HTTPException(status_code=409, detail="다른 빌드가 진행 중이거나 빌드 잠금을 획득하지 못했습니다. 잠시 후 다시 시도하십시오")
    try:
        url = (await _get(db, "app.target_url") or settings.app_url).rstrip("/")
        app_name = await _get(db, "app.app_name", "Just Workspace")
        # 상태는 응답 전에 기록한다 — 화면이 즉시 다시 조회해도 building 이며, 다른 요청은 위 검사에서 409 가 된다
        await _set(db, "app.build.status", "building")
        await _set(db, "app.build.started", datetime.now(timezone.utc).isoformat())
        await _set(db, "app.build.error", "")
        await audit.log_action(db, user.id, "apps.build", "settings", "apps",
                               {"target_url": url, "app_name": app_name}, client_ip(request) or None)
    except BaseException:
        # 작업을 시작하기 전에 실패하면 잠금을 즉시 해제한다(남으면 잠금 수명 동안 빌드가 409 로 거부된다)
        try:
            await db.rollback()
        finally:
            await _unlock()
        raise

    async def _job():
        # 빌드 스크립트는 이미지에 내장된 사본이 아닌 리포의 것을 사용한다(코드와 함께 갱신되도록).
        # 서명 키는 별도 볼륨에 영구 보관한다 — 변경 시 설치된 앱이 갱신 설치를 거부한다.
        cmd = [
            "docker", "run", "--rm", "--name", BUILD_CONTAINER,
            "-v", f"{repo}/apps/mobile:/src:ro",
            "-v", f"{os.getenv('STORAGE_VOLUME') or 'ws-storage-data'}:/out",
            "-v", "jw-android-signing:/signing",
            "-e", f"WS_URL={url}",
            "-e", f"APP_NAME={app_name}",
            "-e", f"APP_ID={os.getenv('ANDROID_APP_ID', '')}",
            "--entrypoint", "sh",
            "jw-android-builder", "/src/builder-build.sh",
        ]
        proc = None
        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.STDOUT)
            out, _ = await asyncio.wait_for(proc.communicate(), timeout=BUILD_TIMEOUT)
            tail = (out or b"").decode("utf-8", "replace")[-800:]
            ok = proc.returncode == 0 and "BUILD_OK" in tail
            async with async_session() as bdb:
                await _set(bdb, "app.build.status", "success" if ok else "failed")
                await _set(bdb, "app.build.finished", datetime.now(timezone.utc).isoformat())
                if not ok:
                    await _set(bdb, "app.build.error", tail[-500:])
                await bdb.commit()
        except Exception as e:  # noqa: BLE001
            if isinstance(e, asyncio.TimeoutError):
                await _stop_build(proc)
                e = RuntimeError(f"빌드가 {BUILD_TIMEOUT}초 안에 완료되지 않아 중단했습니다")
            async with async_session() as bdb:
                await _set(bdb, "app.build.status", "failed")
                await _set(bdb, "app.build.finished", datetime.now(timezone.utc).isoformat())
                await _set(bdb, "app.build.error", str(e)[:500])
                await bdb.commit()
        finally:
            await _unlock()

    _spawn(_job())
    return {"ok": True, "building": True, "target_url": url}


@router.get("/build")
async def build_status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    _admin(user)
    return await _build_state(db)


# ─── 배포 산출물(관리 › 앱 빌드 "빌드" 목록) ───
_ARTIFACTS = (
    # platform, 파일명(storage_root/apps/), 공개 다운로드 주소
    ("android", "workspace-android.apk", "/api/apps/android"),
    ("desktop", "workspace-desktop-setup.exe", "/api/apps/desktop"),
)


def _artifact_info(platform: str, filename: str, url: str) -> dict:
    from pathlib import Path

    p = Path(settings.storage_root) / "apps" / filename
    if not p.is_file():
        return {"platform": platform, "available": False, "size_bytes": 0, "modified_at": None, "download_url": url}
    st = p.stat()
    return {
        "platform": platform,
        "available": True,
        "size_bytes": st.st_size,
        "modified_at": datetime.fromtimestamp(st.st_mtime, tz=timezone.utc).isoformat(),
        "download_url": url,
    }


@router.get("/artifacts")
async def artifacts(user: User = Depends(get_current_user)):
    """현재 배포 중인 앱 파일(존재 시 크기·수정 시각). iOS 빌드는 미지원."""
    _admin(user)
    return {"artifacts": [_artifact_info(*a) for a in _ARTIFACTS]}
