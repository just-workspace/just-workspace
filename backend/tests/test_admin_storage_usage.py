"""관리 › 인프라 › 저장소·백업의 구성 요소별 사용량(app/admin/storage_usage.py) — docker·du·Redis 는 대역을 사용한다."""

import asyncio

import pytest

from app.admin import storage_usage as su
from app.backup.format import BackupError
from app.backup.plan import StackConfig
from app.backup.runner import Completed, Discovery

from .duo_fakes import FakeRedis


class FakeRunner:
    def __init__(self, du="2048\t/storage\n", rc=0):
        self.du, self.rc, self.calls = du, rc, []

    def run(self, argv, *, stdin=None, stdout=None, timeout=600):
        self.calls.append(tuple(argv))
        if argv[0] == "du":
            return Completed(self.rc, self.du)
        return Completed(0, "1024\t/v\n") if argv[:2] == ("docker", "run") else Completed(1)


@pytest.fixture()
def env(monkeypatch):
    redis = FakeRedis()

    async def info(_section):
        return {"used_memory": 4096}

    redis.info = info

    async def _redis():
        return redis

    async def _db():
        return 8192

    class Prober:
        reason = None

        async def check(self):
            return {"reason": self.reason}

    monkeypatch.setattr(su, "_redis", _redis)
    monkeypatch.setattr(su, "_db_size", _db)
    monkeypatch.setattr(su, "prober", Prober())
    monkeypatch.setattr(su, "zone_installed", lambda z: True)
    cfg = StackConfig(helper_image="img", mail_container="ws-mailserver", mail_data="mail-data")
    monkeypatch.setattr(su.backup_runner, "discover", lambda run: Discovery(cfg, {}))
    return redis


def _sizes(result):
    return {c["key"]: c["bytes"] for c in result["components"]}


@pytest.mark.asyncio
async def test_measures_each_component_and_marks_unknown_ones(env):
    run = FakeRunner(rc=1)                # 읽을 수 없는 하위 폴더가 있는 경우
    result = await su.measure(run)
    assert [c["key"] for c in result["components"]] == ["mail", "storage", "gitea", "postgres", "redis"]
    # Git 구역은 설치되어 있으나 컨테이너의 볼륨을 찾을 수 없다
    assert _sizes(result) == {"mail": 1024 * 1024, "storage": 2048 * 1024, "gitea": None, "postgres": 8192, "redis": 4096}
    helper = next(c for c in run.calls if c[0] == "docker")
    assert "mail-data:/v:ro" in helper and "none" in helper


@pytest.mark.asyncio
async def test_zones_docker_and_disconnected_storage(env, monkeypatch):
    monkeypatch.setattr(su, "zone_installed", lambda z: z == "mail")

    def no_docker(run):
        raise BackupError("docker 없음")

    monkeypatch.setattr(su.backup_runner, "discover", no_docker)
    su.prober.reason = "marker_missing"
    run = FakeRunner()
    result = await su.measure(run)
    # 설치되지 않은 구역은 항목에서 제외, docker 를 사용할 수 없으면 확인할 수 없음, 연결이 끊긴 저장소에는 du 를 실행하지 않는다
    assert _sizes(result) == {"mail": None, "storage": None, "postgres": 8192, "redis": 4096}
    assert not run.calls


@pytest.mark.asyncio
async def test_request_returns_immediately_and_only_one_measurement_runs(env, monkeypatch):
    gate, started = asyncio.Event(), []

    async def slow():
        started.append(1)
        await gate.wait()
        return {"components": [{"key": "redis", "bytes": 1}], "measured_at": int(su.time.time())}

    monkeypatch.setattr(su, "measure", slow)
    first = await su.get_usage()
    assert first == {"components": None, "measured_at": None, "measuring": True}
    await asyncio.sleep(0)
    assert (await su.get_usage(refresh=True))["measuring"] and started == [1]
    gate.set()
    await asyncio.gather(*su._tasks)
    done = await su.get_usage()
    assert not done["measuring"] and _sizes(done) == {"redis": 1} and started == [1]
    # 최근 결과가 있으면 요청한 경우에만 다시 측정한다
    assert (await su.get_usage(refresh=True))["measuring"]
    await asyncio.gather(*su._tasks)
    assert started == [1, 1]


@pytest.mark.asyncio
async def test_failed_measurement_is_stored_so_polling_does_not_restart_it(env, monkeypatch):
    calls = []

    async def broken():
        calls.append(1)
        raise RuntimeError("boom")

    monkeypatch.setattr(su, "measure", broken)
    await su.get_usage()
    await asyncio.gather(*su._tasks)
    again = await su.get_usage()
    assert again["components"] == [] and not again["measuring"] and calls == [1]


def test_route_requires_admin():
    from app.admin.router import require_admin
    from app.admin.settings_ext import router

    route = next(r for r in router.routes if r.path == "/api/admin/storage/usage")
    assert require_admin in [d.call for d in route.dependant.dependencies]
