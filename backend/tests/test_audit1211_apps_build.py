"""감사 1211 — 앱 빌드(#127) 재발 방지 테스트. 접속 주소는 http(s) 절대 주소만 허용하고 변경은 감사 기록에 남긴다.

building 상태가 제한 시간을 초과하면 failed 로 변경된다. 진행 중이면 409, 단일 실행 락을 사용한다.
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

from app.apps import router as apps_router
from app.db.models import AuditLog, Base, SystemSetting, User


@pytest.fixture()
async def db():
    eng = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add(User(id="root", username="root", email="r@x.test", password_hash="x", is_admin=True))
        await s.commit()
        yield s
    await eng.dispose()


def _req():
    return Request({"type": "http", "method": "PUT", "path": "/", "query_string": b"", "headers": [],
                    "client": ("10.0.0.1", 1), "server": ("t", 80), "scheme": "http"})


async def _setting(db, key):
    return await db.scalar(select(SystemSetting.value).where(SystemSetting.key == key))


@pytest.mark.asyncio
async def test_non_admin_is_rejected(db):
    u = SimpleNamespace(id="u", is_admin=False)
    for call in (apps_router.build_status(user=u, db=db), apps_router.get_config(user=u, db=db),
                 apps_router.put_config(apps_router.AppConfig(), _req(), user=u, db=db),
                 apps_router.build(_req(), user=u, db=db)):
        with pytest.raises(HTTPException) as e:
            await call
        assert e.value.status_code == 403


@pytest.mark.parametrize("bad", [
    "javascript:alert(1)", "ftp://x.test", "https://", "https://user:pw@x.test", "https://x.test/#frag",
    "https://x.test/a b", "https://x.test/\x01a", "https://x.test:99999",
])
def test_target_url_validation_rejects(bad):
    with pytest.raises(HTTPException) as e:
        apps_router.validate_target_url(bad)
    assert e.value.status_code == 400


def test_target_url_validation_accepts():
    assert apps_router.validate_target_url(" https://ws.example.com/ ") == "https://ws.example.com"
    assert apps_router.validate_target_url("http://10.0.0.5:8080/app") == "http://10.0.0.5:8080/app"
    assert apps_router.validate_target_url("") == ""


@pytest.mark.asyncio
async def test_put_config_audits_changes(db):
    root = await db.get(User, "root")
    await apps_router.put_config(apps_router.AppConfig(target_url="https://ws.example.com", app_name="WS"), _req(),
                                 user=root, db=db)
    assert await _setting(db, "app.target_url") == "https://ws.example.com"
    logs = (await db.execute(select(AuditLog).where(AuditLog.action == "settings.apps.update"))).scalars().all()
    assert len(logs) == 1


@pytest.mark.asyncio
async def test_stale_building_is_recovered(db):
    db.add_all([SystemSetting(key="app.build.status", value="building")])
    await db.commit()
    root = await db.get(User, "root")
    # 시작 시각이 없는(이전 버전의) building — 즉시 failed
    cfg = await apps_router.get_config(user=root, db=db)
    assert cfg["build_status"] == "failed" and cfg["build_error"]
    # 제한 시간 안의 building 은 그대로
    await apps_router._set(db, "app.build.status", "building")
    await apps_router._set(db, "app.build.started", datetime.now(timezone.utc).isoformat())
    await db.commit()
    assert (await apps_router.build_status(user=root, db=db))["status"] == "building"
    old = datetime.now(timezone.utc) - timedelta(seconds=apps_router.STALE_AFTER + 5)
    await apps_router._set(db, "app.build.started", old.isoformat())
    await db.commit()
    assert (await apps_router.build_status(user=root, db=db))["status"] == "failed"


@pytest.mark.asyncio
async def test_build_rejects_concurrent_runs(db, monkeypatch):
    monkeypatch.setenv("JW_HOST_REPO", "/srv/repo")
    root = await db.get(User, "root")
    started = []

    async def lock_ok():
        return True

    def fake_task(coro):
        started.append(coro)
        coro.close()
        return SimpleNamespace()
    monkeypatch.setattr(apps_router, "_try_lock", lock_ok)
    monkeypatch.setattr(apps_router, "_spawn", fake_task)
    res = await apps_router.build(_req(), user=root, db=db)
    assert res["building"] is True and len(started) == 1
    assert await _setting(db, "app.build.status") == "building" and await _setting(db, "app.build.started")
    # 진행 중이면 409
    with pytest.raises(HTTPException) as e:
        await apps_router.build(_req(), user=root, db=db)
    assert e.value.status_code == 409
    # 다른 워커가 락을 보유하고 있어도 409
    await apps_router._set(db, "app.build.status", "success")
    await db.commit()

    async def lock_busy():
        return False
    monkeypatch.setattr(apps_router, "_try_lock", lock_busy)
    with pytest.raises(HTTPException) as e:
        await apps_router.build(_req(), user=root, db=db)
    assert e.value.status_code == 409
    assert len(started) == 1


@pytest.mark.asyncio
async def test_build_releases_lock_when_audit_fails(db, monkeypatch):
    """잠금 획득 후 감사 기록이 실패하면 잠금을 즉시 해제한다(잠금 수명 동안의 409 방지)."""
    monkeypatch.setenv("JW_HOST_REPO", "/srv/repo")
    root = await db.get(User, "root")
    released = []

    async def lock_ok():
        return True

    async def unlock():
        released.append(True)

    async def broken_audit(*a, **k):
        raise RuntimeError("audit down")

    def fake_task(coro):
        coro.close()
        raise AssertionError("작업을 시작하면 안 된다")
    monkeypatch.setattr(apps_router, "_try_lock", lock_ok)
    monkeypatch.setattr(apps_router, "_unlock", unlock)
    monkeypatch.setattr(apps_router, "_spawn", fake_task)
    monkeypatch.setattr(apps_router.audit, "log_action", broken_audit)
    with pytest.raises(RuntimeError):
        await apps_router.build(_req(), user=root, db=db)
    assert released == [True]
    assert await _setting(db, "app.build.status") != "building"
