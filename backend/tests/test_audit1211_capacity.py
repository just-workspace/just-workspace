"""감사 1211 — DB 연결 수(#90)와 서버 디스크 감시(#84)의 재발 방지 시험."""
from __future__ import annotations

from collections import namedtuple

Usage = namedtuple("Usage", "total used free")
GB = 1024 ** 3


# ─── DB 연결 수(#90) ───


def test_connection_pools_fit_max_connections():
    from app.db.session import pool_kwargs, pool_limits

    for workers in range(1, 17):
        size, overflow = pool_limits(workers)
        assert size >= 2 and size + overflow >= 4
        assert workers * (size + overflow) + 10 <= 97, workers
    assert pool_limits(2) == (5, 10)                                  # 소규모 서버는 이전과 동일하다
    assert pool_limits(8, 3, 0) == (3, 0)
    assert pool_kwargs("sqlite+aiosqlite:///") == {}
    assert set(pool_kwargs("postgresql+asyncpg://x")) == {"pool_size", "max_overflow"}


# ─── 디스크 감시(#84) ───


def test_low_disk_detection(monkeypatch):
    from app.services import disk_watch as dw

    usage = {"/": Usage(200 * GB, 0, 4 * GB), "/backups": Usage(200 * GB, 0, 4 * GB), "/other": Usage(1000 * GB, 0, 60 * GB)}
    monkeypatch.setattr(dw.shutil, "disk_usage", lambda p: usage[p])
    assert [d["name"] for d in dw.low_disks([("서버", "/"), ("백업", "/backups"), ("기타", "/other")])] == ["서버"]
    usage["/backups"] = Usage(100 * GB, 0, GB)
    assert [d["name"] for d in dw.low_disks([("서버", "/"), ("백업", "/backups")])] == ["서버", "백업"]
    assert dw.threshold(10 * GB) == 2 * GB and dw.threshold(10_000 * GB) == 50 * GB
