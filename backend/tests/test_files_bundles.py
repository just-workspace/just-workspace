"""묶음 파일(app/files/bundles.py) — 판정, 작업의 수명, 재시작 후 이어서 만들기, 다운로드 권한, 제한, 만료와 정리.

DB 는 SQLite, 저장소는 tmp_path 를 사용한다. 실시간 이벤트와 알림은 기록만 하는 함수로 대체한다(Redis 없음).
"""

from __future__ import annotations

import contextlib
import json
import os
import struct
import threading
import time
import zipfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI, HTTPException
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import AuditLog, Base, FileShare, User
from app.files import activity as act
from app.files import bundle_zip as bz
from app.files import bundles as bs
from app.files import bundles_router as br
from app.files import router as fr
from app.files import service as fs
from app.files.bundle_models import FileBundleJob
from tests.duo_fakes import clear_settings, duo_env, make_user, web  # noqa: F401 — duo_env 는 fixture


# ─── 공통 준비 ───


@pytest.fixture()
async def env(tmp_path: Path, monkeypatch):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'db.sqlite'}", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _act_session():
        return factory()

    storage = tmp_path / "storage"
    monkeypatch.setattr(act, "_session", _act_session)
    monkeypatch.setattr(fr.settings, "storage_root", str(storage))
    monkeypatch.setattr(fs, "STORAGE_ROOT", storage)
    monkeypatch.setattr(fs, "VERSIONS_ROOT", storage / ".versions")
    fs._dir_cache.clear()
    monkeypatch.setattr(bs, "session", lambda: factory())
    monkeypatch.setattr(bs, "WORKER_ID", "test-worker")
    monkeypatch.setitem(bs._state, "shutting_down", False)
    monkeypatch.setattr(bs, "disk_free", lambda _p: 10 ** 15)
    monkeypatch.setattr(bs, "ESTIMATE_MAX_SECONDS", 60)
    events: list[dict] = []
    notes: list[dict] = []

    async def _emit(job):
        events.append(bs.view(job))

    async def _notify(db, job):
        notes.append({"status": job.status, "name": job.name})

    monkeypatch.setattr(bs, "_emit", _emit)
    monkeypatch.setattr(bs, "_notify", _notify)

    async with factory() as db:
        for uid in ("alice", "bob"):
            db.add(User(id=uid, username=uid, email=f"{uid}@x", password_hash="x", display_name=uid.title()))
        await db.commit()
        alice = await db.get(User, "alice")
        bob = await db.get(User, "bob")
        home = storage / "users" / "alice"
        (home / "사진" / "여름 휴가").mkdir(parents=True)
        (home / "사진" / "여름 휴가" / "바다.jpg").write_bytes(os.urandom(300_000))
        (home / "사진" / "메모.txt").write_text("안녕하세요\n" * 100, encoding="utf-8")
        (home / "문서").mkdir()
        (home / "문서" / "보고서.pdf").write_bytes(b"%PDF-1.4 " + os.urandom(50_000))
        (home / "img.png").write_bytes(b"\x89PNG" + os.urandom(1000))
        bob_home = storage / "users" / "bob"
        (bob_home / "공유폴더").mkdir(parents=True)
        (bob_home / "공유폴더" / "b.txt").write_text("bob", encoding="utf-8")
        yield SimpleNamespace(db=db, factory=factory, alice=alice, bob=bob, root=storage, home=home,
                              events=events, notes=notes)
    await engine.dispose()


async def _set(env, key: str, value: str):
    from app.admin.settings import set_setting

    await set_setting(env.db, key, value)


async def _run_once(env) -> str:
    jid = await bs.claim_next()
    assert jid
    await bs.run_job(jid)
    return jid


async def _job(env, jid: str) -> FileBundleJob:
    async with env.factory() as db:
        return await db.get(FileBundleJob, jid)


async def _audits(env, action: str) -> list[AuditLog]:
    async with env.factory() as db:
        return (await db.execute(select(AuditLog).where(AuditLog.action == action))).scalars().all()


@contextlib.contextmanager
def _as(user):
    """다운로드 엔드포인트가 직접 호출하는 세션 확인을 대체한다."""
    async def _user(*_a, **_k):
        if user is None:
            raise HTTPException(status_code=401)
        return user
    orig, br.get_current_user = br.get_current_user, _user
    try:
        yield _user
    finally:
        br.get_current_user = orig


@contextlib.asynccontextmanager
async def _client(env, user):
    from app.auth.deps import get_current_user
    from app.db.session import get_db

    app = FastAPI()
    app.include_router(br.router)

    async def _db():
        async with env.factory() as db:
            yield db

    async def _user():
        return await fake()

    app.dependency_overrides[get_db] = _db
    app.dependency_overrides[get_current_user] = _user
    with _as(user) as fake:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
            yield c


# ─── zip 작성기 ───


def _tree(tmp: Path) -> list[tuple[Path, str]]:
    base = tmp / "src"
    (base / "가나 다" / "하위").mkdir(parents=True)
    files = {
        "가나 다/한글 파일.txt": "본문 " * 1000,
        "가나 다/하위/영상.mp4": os.urandom(200_000),
        "가나 다/빈 파일.bin": b"",
        "가나 다/z.txt": "z",
    }
    out = []
    for rel, data in files.items():
        p = base / rel
        if isinstance(data, str):
            p.write_text(data, encoding="utf-8")
        else:
            p.write_bytes(data)
        out.append((p, rel))
    return out


def test_zip_utf8_names_store_and_resume_after_abort(tmp_path):
    items = _tree(tmp_path)
    job = tmp_path / "job"
    abort = threading.Event()

    def stop_after_two():
        for i, it in enumerate(items):
            if i == 2:
                abort.set()           # 세 번째 항목 전에 중단한다
            yield it

    with pytest.raises(bz.Aborted):
        bz.build(job, stop_after_two(), bz.Progress(), abort)
    done, end = bz.load_checkpoint(job)
    assert [e.name for e in done] == ["가나 다/한글 파일.txt", "가나 다/하위/영상.mp4"]
    # 체크포인트 뒤에 기록이 중단된 데이터가 있어도 제거하고 이어서 쓴다
    with open(job / bz.PART_NAME, "ab") as f:
        f.write(b"\x00garbage" * 100)
    prog = bz.Progress()
    final, size, n = bz.build(job, iter(items), prog, threading.Event())
    assert n == 4 and final.name == bz.FINAL_NAME and size == final.stat().st_size
    assert not (job / bz.CKPT_NAME).exists() and not (job / bz.PART_NAME).exists()
    zf = zipfile.ZipFile(final)
    assert zf.testzip() is None
    assert zf.namelist() == [rel for _p, rel in items]
    for info in zf.infolist():
        assert info.flag_bits & 0x0800              # UTF-8 이름 표시
        assert info.compress_type == zipfile.ZIP_STORED
    for p, rel in items:
        assert zf.read(rel) == p.read_bytes()
    assert prog.files == 4


def test_zip_skips_unreadable_and_symlinks(tmp_path):
    items = _tree(tmp_path)
    gone = (tmp_path / "src" / "없는 파일.txt", "없는 파일.txt")
    final, _size, n = bz.build(tmp_path / "j", iter([gone, *items]), bz.Progress(), threading.Event())
    assert n == 4
    assert "없는 파일.txt" not in zipfile.ZipFile(final).namelist()


def test_zip64_records_readable(tmp_path, monkeypatch):
    """ZIP64(4 GiB·65535개 초과)를 작은 파일로 확인한다(기준값만 낮춘다)."""
    monkeypatch.setattr(bz, "_Z64_SIZE", 10)
    monkeypatch.setattr(bz, "_Z64_COUNT", 3)
    items = _tree(tmp_path)
    final, _size, _n = bz.build(tmp_path / "j", iter(items), bz.Progress(), threading.Event())
    raw = final.read_bytes()
    assert struct.pack("<I", 0x06064B50) in raw and struct.pack("<I", 0x07064B50) in raw
    zf = zipfile.ZipFile(final)
    assert zf.testzip() is None
    for p, rel in items:
        assert zf.read(rel) == p.read_bytes()


# ─── 판정·만들기 ───


async def test_small_selection_streams_big_goes_job(env):
    r = await bs.plan_or_create(env.db, env.alice, ["my/img.png"], dry_run=True, force_job=False)
    assert r["mode"] == "stream" and r["estimate"]["exact"]
    await _set(env, bs.KEY_THRESHOLD_MB, "1")            # 기준 1 MB, 사진 폴더는 약 0.3 MB
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=True, force_job=False)
    assert r["mode"] == "stream"
    (env.home / "사진" / "큰 파일.mov").write_bytes(b"\0" * (2 * 1024 * 1024))
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진", "my/문서"], dry_run=True, force_job=False)
    assert r["mode"] == "job" and "job" not in r
    assert (await env.db.execute(select(FileBundleJob))).scalars().all() == []


async def test_uncountable_selection_goes_job(env, monkeypatch):
    monkeypatch.setattr(bs, "ESTIMATE_MAX_ENTRIES", 1)
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=True, force_job=False)
    assert r["mode"] == "job" and r["estimate"]["exact"] is False


async def test_create_checks_permission_and_missing(env):
    with pytest.raises(HTTPException) as e:
        await bs.plan_or_create(env.db, env.bob, ["users/alice/사진"], dry_run=False, force_job=True)
    assert e.value.status_code == 403
    with pytest.raises(bs.BundleError) as e2:
        await bs.plan_or_create(env.db, env.alice, ["my/없음"], dry_run=False, force_job=True)
    assert e2.value.status == 404
    with pytest.raises(bs.BundleError) as e3:
        await bs.plan_or_create(env.db, env.alice, [], dry_run=False, force_job=True)
    assert e3.value.status == 400


async def test_limits_fall_back_to_direct_download(env, monkeypatch):
    """작업을 만들 수 없으면 dry_run 은 바로 다운로드(stream)와 사유를 반환한다 — 이전 버전에서 가능하던 다운로드를 거부하지 않는다."""
    monkeypatch.setattr(bs, "ESTIMATE_MAX_ENTRIES", 1)          # 모든 선택을 큰 선택으로 판정
    await _set(env, bs.KEY_MAX_ACTIVE, "1")

    async def plan(user, path):
        return await bs.plan_or_create(env.db, user, [path], dry_run=True)

    first = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=False)
    assert first["job"]["status"] == "queued"
    # 같은 선택은 중복하여 만들지 않고 진행 중인 작업을 반환한다
    again = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=False)
    assert again["job"]["id"] == first["job"]["id"]
    r = await plan(env.alice, "my/문서")
    assert r["mode"] == "stream" and r["reason"] == "active"
    with pytest.raises(bs.BundleError) as e:
        await bs.plan_or_create(env.db, env.alice, ["my/문서"], dry_run=False)
    assert e.value.status == 429
    # 제한은 사용자별로 적용한다
    assert (await plan(env.bob, "my/공유폴더"))["mode"] == "job"
    monkeypatch.setattr(bs, "disk_free", lambda _p: 5 * 1024 ** 3)       # 여유 공간(5GB)을 제외하면 사용할 공간이 없다
    r = await plan(env.bob, "my/공유폴더")
    assert r["mode"] == "stream" and r["reason"] == "space"
    with pytest.raises(bs.BundleError) as e:
        await bs.plan_or_create(env.db, env.bob, ["my/공유폴더"], dry_run=False)
    assert e.value.status == 507


async def test_kept_limit_and_feature_off(env, monkeypatch):
    monkeypatch.setattr(bs, "ESTIMATE_MAX_ENTRIES", 1)
    env.db.add_all([FileBundleJob(user_id="alice", name=f"{i}.zip", status="ready",
                                  expires_at=bs._now() + timedelta(hours=1)) for i in range(bs.MAX_KEPT)])
    await env.db.commit()
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=True)
    assert r["mode"] == "stream" and r["reason"] == "kept"
    await _set(env, bs.KEY_THRESHOLD_MB, "0")
    r = await bs.plan_or_create(env.db, env.bob, ["my/공유폴더"], dry_run=True)
    assert r == {"mode": "stream"}
    with pytest.raises(bs.BundleError):
        await bs.plan_or_create(env.db, env.bob, ["my/공유폴더"], dry_run=False, force_job=True)


# ─── 작업 수명 ───


async def test_job_lifecycle_ready_notify_audit(env):
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진", "my/문서", "my/img.png"], dry_run=False,
                                force_job=True)
    jid = r["job"]["id"]
    assert r["job"]["name"] == "사진 외 2개.zip"
    assert await _run_once(env) == jid
    job = await _job(env, jid)
    assert job.status == "ready" and job.claimed_by is None and job.attempts == 1
    assert job.total_files == 4 and job.done_files == 4 and job.size > 0
    assert job.expires_at is not None
    path = bs.job_dir(jid) / bz.FINAL_NAME
    zf = zipfile.ZipFile(path)
    assert sorted(zf.namelist()) == ["img.png", "문서/보고서.pdf", "사진/메모.txt", "사진/여름 휴가/바다.jpg"]
    assert zf.read("사진/메모.txt") == (env.home / "사진" / "메모.txt").read_bytes()
    assert env.notes == [{"status": "ready", "name": "사진 외 2개.zip"}]
    assert any(e["status"] == "ready" and e["download_url"] for e in env.events)
    # 다른 zip 다운로드와 같은 감사 기록에 경로를 남긴다
    rows = await _audits(env, "files.zip.download")
    d = json.loads(rows[0].details)
    assert len(rows) == 1 and d["kind"] == "bundle" and d["bundle_id"] == jid
    assert d["paths"] == ["my/사진", "my/문서", "my/img.png"]
    assert await bs.claim_next() is None


async def test_duplicate_top_names_get_suffix(env):
    (env.home / "문서" / "img.png").write_bytes(b"x")
    r = await bs.plan_or_create(env.db, env.alice, ["my/img.png", "my/문서/img.png"], dry_run=False, force_job=True)
    jid = await _run_once(env)
    assert jid == r["job"]["id"]
    assert sorted(zipfile.ZipFile(bs.job_dir(jid) / bz.FINAL_NAME).namelist()) == ["img (2).png", "img.png"]


async def test_restart_resume_from_checkpoint(env, monkeypatch):
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진", "my/문서", "my/img.png"], dry_run=False, force_job=True)
    jid = r["job"]["id"]
    real_build = bz.build

    def interrupting_build(job_dir, items, progress, abort, **kw):
        def gen():
            for i, it in enumerate(items):
                if i == 2:                   # 두 항목을 기록한 뒤 서버가 종료된다
                    bs._state["shutting_down"] = True
                    abort.set()
                yield it
        return real_build(job_dir, gen(), progress, abort, **kw)

    monkeypatch.setattr(bz, "build", interrupting_build)
    await _run_once(env)
    job = await _job(env, jid)
    assert job.status == "queued" and job.claimed_by is None and job.done_files == 2
    done, _end = bz.load_checkpoint(bs.job_dir(jid))
    assert len(done) == 2

    # 새 프로세스가 같은 작업을 선점하여 체크포인트부터 이어서 쓴다
    bs._state["shutting_down"] = False
    monkeypatch.setattr(bz, "build", real_build)
    resumed: list[int] = []
    real_load = bz.load_checkpoint

    def spy_load(d):
        out = real_load(d)
        resumed.append(len(out[0]))
        return out

    monkeypatch.setattr(bz, "load_checkpoint", spy_load)
    await _run_once(env)
    assert resumed == [2]
    job = await _job(env, jid)
    assert job.status == "ready" and job.attempts == 2 and job.done_files == 4
    zf = zipfile.ZipFile(bs.job_dir(jid) / bz.FINAL_NAME)
    assert zf.testzip() is None and len(zf.namelist()) == 4
    for name in zf.namelist():
        assert zf.read(name) == (env.home / name).read_bytes()


async def test_resume_starts_over_when_items_changed(env, monkeypatch):
    """중단된 사이에 항목이 바뀌면 처음부터 만든다 — 권한을 잃은 항목이 남거나, 바뀐 이름 때문에 다른 파일이 빠지지 않게 한다."""
    (env.home / "문서" / "img.png").write_bytes(b"second")
    share = FileShare(owner_id="bob", file_path="my/공유폴더", shared_with_user_id="alice", role="view", can_write=False)
    env.db.add(share)
    await env.db.commit()
    await bs.plan_or_create(env.db, env.alice, [f"shared-with-me/{share.id}", "my/img.png", "my/문서/img.png"],
                            dry_run=False, force_job=True)
    real_build = bz.build

    def interrupted(job_dir, items, progress, abort, **kw):
        def gen():
            for i, it in enumerate(items):
                if i == 2:
                    bs._state["shutting_down"] = True
                    abort.set()
                yield it
        return real_build(job_dir, gen(), progress, abort, **kw)

    monkeypatch.setattr(bz, "build", interrupted)
    jid = await _run_once(env)
    assert [e.name for e in bz.load_checkpoint(bs.job_dir(jid))[0]] == ["공유폴더/b.txt", "img.png"]
    bs._state["shutting_down"] = False
    monkeypatch.setattr(bz, "build", real_build)
    await env.db.delete(share)
    (env.home / "img.png").unlink()
    await env.db.commit()
    await _run_once(env)
    zf = zipfile.ZipFile(bs.job_dir(jid) / bz.FINAL_NAME)
    assert zf.namelist() == ["img.png"] and zf.read("img.png") == b"second"
    assert (await _job(env, jid)).skipped == 2


@pytest.mark.skipif(os.name == "nt", reason="flock 은 Linux 에서만 사용한다")
def test_two_writers_never_share_a_directory(tmp_path):
    d = tmp_path / "job"
    d.mkdir()
    (d / bz.PART_NAME).write_bytes(b"writing")
    with bz.exclusive(d):
        with pytest.raises(bz.Aborted):
            bz.build(d, iter([]), bz.Progress(), threading.Event())
        with pytest.raises(bz.Aborted):                  # 인계받은 워커가 작성 중인 파일을 삭제하지 않는다
            bs._manifest(d, [("my/a", tmp_path / "a")])
        assert (d / bz.PART_NAME).read_bytes() == b"writing"
    assert bz.build(d, iter([]), bz.Progress(), threading.Event())[2] == 0


async def test_build_stops_when_space_runs_low(env, monkeypatch):
    """작성 중에 다른 쓰기로 공간이 줄면 디스크를 채우기 전에 중단하고 파일을 삭제한다."""
    await bs.plan_or_create(env.db, env.alice, ["my/사진", "my/문서", "my/img.png"], dry_run=False, force_job=True)
    monkeypatch.setattr(bs, "HEARTBEAT_S", 0.05)
    orig = bs.iter_entries

    def slow(roots):
        for it in orig(roots):
            monkeypatch.setattr(bs, "disk_free", lambda _p: 1024)
            time.sleep(0.4)
            yield it

    monkeypatch.setattr(bs, "count_all", lambda roots, abort: (1000, 4))
    monkeypatch.setattr(bs, "iter_entries", slow)
    jid = await _run_once(env)
    job = await _job(env, jid)
    assert job.status == "failed" and job.error == "no_space" and not bs.job_dir(jid).exists()


async def test_hidden_names_are_not_included(env):
    (env.home / ".trash").mkdir()
    (env.home / ".trash" / "deleted.txt").write_text("x")
    await bs.plan_or_create(env.db, env.alice, ["my"], dry_run=False, force_job=True)
    jid = await _run_once(env)
    assert not [n for n in zipfile.ZipFile(bs.job_dir(jid) / bz.FINAL_NAME).namelist() if ".trash" in n]


async def test_stale_heartbeat_is_reclaimed(env):
    r = await bs.plan_or_create(env.db, env.alice, ["my/문서"], dry_run=False, force_job=True)
    jid = r["job"]["id"]
    async with env.factory() as db:
        j = await db.get(FileBundleJob, jid)
        j.status, j.claimed_by, j.attempts = "running", "dead-worker", 1
        j.heartbeat_at = bs._now() - timedelta(seconds=bs.STALE_S + 5)
        await db.commit()
    assert await bs.claim_next() == jid
    job = await _job(env, jid)
    assert job.claimed_by == "test-worker" and job.attempts == 2
    # 하트비트가 유효한 작업은 인계받지 않는다
    async with env.factory() as db:
        j = await db.get(FileBundleJob, jid)
        j.claimed_by, j.heartbeat_at = "other", bs._now()
        await db.commit()
    assert await bs.claim_next() is None


async def test_permission_rechecked_at_job_time(env):
    share = FileShare(owner_id="bob", file_path="my/공유폴더", shared_with_user_id="alice", role="view", can_write=False)
    env.db.add(share)
    await env.db.commit()
    r = await bs.plan_or_create(env.db, env.alice, [f"shared-with-me/{share.id}", "my/img.png"], dry_run=False,
                                force_job=True)
    # 작업을 시작하기 전에 공유가 해제되면 해당 항목을 제외한다
    await env.db.delete(share)
    await env.db.commit()
    jid = await _run_once(env)
    assert jid == r["job"]["id"]
    job = await _job(env, jid)
    assert job.status == "ready" and job.skipped == 1
    assert zipfile.ZipFile(bs.job_dir(jid) / bz.FINAL_NAME).namelist() == ["img.png"]
    # 제외한 항목의 공유가 해제된 것은 다운로드를 거부할 이유가 아니다
    async with _client(env, env.alice) as c:
        assert (await c.get(f"/api/files/bundles/{jid}/download")).status_code == 200


async def test_cancel_queued_and_remove_finished(env):
    r = await bs.plan_or_create(env.db, env.alice, ["my/문서"], dry_run=False, force_job=True)
    jid = r["job"]["id"]
    with pytest.raises(bs.BundleError):
        await bs.cancel_or_remove(env.db, env.bob, jid)             # 다른 사용자의 작업
    assert (await bs.cancel_or_remove(env.db, env.alice, jid))["status"] == "canceled"
    assert (await _job(env, jid)).status == "canceled"
    assert await bs.claim_next() is None
    assert (await bs.cancel_or_remove(env.db, env.alice, jid))["status"] == "removed"
    assert await _job(env, jid) is None


async def test_cancel_while_running_stops_and_cleans(env, monkeypatch):
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진", "my/문서", "my/img.png"], dry_run=False, force_job=True)
    jid = r["job"]["id"]
    monkeypatch.setattr(bs, "HEARTBEAT_S", 0.05)
    orig = bs.iter_entries

    def slow(roots):
        for it in orig(roots):
            time.sleep(0.3)
            yield it

    monkeypatch.setattr(bs, "iter_entries", slow)
    claimed = await bs.claim_next()
    import asyncio

    task = asyncio.ensure_future(bs.run_job(claimed))
    await asyncio.sleep(0.2)
    async with env.factory() as db:
        await bs.cancel_or_remove(db, env.alice, jid)
    await asyncio.wait_for(task, 10)
    assert (await _job(env, jid)).status == "canceled"
    assert not bs.job_dir(jid).exists()


# ─── 다운로드 ───


async def _ready(env) -> tuple[str, bytes]:
    r = await bs.plan_or_create(env.db, env.alice, ["my/사진"], dry_run=False, force_job=True)
    jid = await _run_once(env)
    assert jid == r["job"]["id"]
    return jid, (bs.job_dir(jid) / bz.FINAL_NAME).read_bytes()


async def test_download_full_range_and_if_range(env):
    jid, data = await _ready(env)
    url = f"/api/files/bundles/{jid}/download"
    async with _client(env, env.alice) as c:
        full = await c.get(url)
        assert full.status_code == 200 and full.content == data
        assert full.headers["content-length"] == str(len(data))
        assert full.headers["accept-ranges"] == "bytes"
        assert full.headers["content-type"] == "application/zip"
        assert "filename*=UTF-8''%EC%82%AC%EC%A7%84.zip" in full.headers["content-disposition"]
        etag = full.headers["etag"]

        part = await c.get(url, headers={"Range": "bytes=100-199"})
        assert part.status_code == 206 and part.content == data[100:200]
        assert part.headers["content-range"] == f"bytes 100-199/{len(data)}"

        tail = await c.get(url, headers={"Range": f"bytes={len(data) - 10}-"})
        assert tail.status_code == 206 and tail.content == data[-10:]

        same = await c.get(url, headers={"Range": "bytes=0-9", "If-Range": etag})
        assert same.status_code == 206 and same.content == data[:10]
        changed = await c.get(url, headers={"Range": "bytes=0-9", "If-Range": '"other"'})
        assert changed.status_code == 200 and changed.content == data      # 내용이 다르면 전체를 보낸다

        multi = await c.get(url, headers={"Range": "bytes=0-9,20-29"})
        assert multi.status_code == 206                                     # 여러 구간
        assert multi.headers["content-type"].startswith("multipart/byteranges")
        assert data[:10] in multi.content and data[20:30] in multi.content

        bad = await c.get(url, headers={"Range": f"bytes={len(data) + 10}-"})
        assert bad.status_code == 416

        head = await c.head(url)
        assert head.status_code == 200 and head.headers["content-length"] == str(len(data)) and head.content == b""
    # 처음부터 받는 요청만 기록한다
    rows = await _audits(env, "files.bundle.download")
    assert len(rows) == 3          # 전체 · bytes=0-9(If-Range) · bytes=0-9(If-Range 불일치)
    assert json.loads(rows[0].details)["via"] == "session"
    assert (await _job(env, jid)).downloads == 3


async def test_download_auth_signed_link_and_other_user(env):
    jid, data = await _ready(env)
    url = f"/api/files/bundles/{jid}/download"
    async with _client(env, env.bob) as c:
        assert (await c.get(url)).status_code == 404                # 다른 사용자의 묶음 파일
    async with _client(env, None) as c:
        assert (await c.get(url)).status_code == 401
    async with _client(env, env.alice) as c:
        link = (await c.post(f"/api/files/bundles/{jid}/link")).json()
    assert link["url"].startswith(url + "?exp=")
    async with _client(env, None) as c:                             # 쿠키가 없는 다운로드 관리자
        ok = await c.get(link["url"], headers={"Range": "bytes=5-14"})
        assert ok.status_code == 206 and ok.content == data[5:15]
        assert (await c.get(link["url"].replace("sig=", "sig=0"))).status_code == 404
        exp = int(time.time()) - 10
        expired = f"{url}?exp={exp}&sig={bs._sig(await _job(env, jid), env.alice, exp)}"
        assert (await c.get(expired)).status_code == 404

        async def user(**values):
            async with env.factory() as db:
                u = await db.get(User, "alice")
                for k, v in values.items():
                    setattr(u, k, v)
                await db.commit()

        await user(is_active=False)                                 # 정지된 계정의 링크
        assert (await c.get(link["url"])).status_code == 404
        await user(is_active=True, token_version=1)                 # 비밀번호 변경·모든 세션 종료
        assert (await c.get(link["url"])).status_code == 404
        await user(token_version=0)
        assert (await c.get(link["url"])).status_code == 200


async def test_signed_link_follows_module_restriction(env):
    jid, _data = await _ready(env)
    async with _client(env, env.alice) as c:
        link = (await c.post(f"/api/files/bundles/{jid}/link")).json()["url"]
    from app.groups import service as groups

    async def denied(*_a, **_k):
        return False
    orig, groups.user_can_access = groups.user_can_access, denied
    try:
        async with _client(env, None) as c:
            assert (await c.get(link)).status_code == 404
    finally:
        groups.user_can_access = orig


async def test_download_refused_after_share_is_revoked(env):
    share = FileShare(owner_id="bob", file_path="my/공유폴더", shared_with_user_id="alice", role="view", can_write=False)
    env.db.add(share)
    await env.db.commit()
    await bs.plan_or_create(env.db, env.alice, [f"shared-with-me/{share.id}"], dry_run=False, force_job=True)
    jid = await _run_once(env)
    url = f"/api/files/bundles/{jid}/download"
    async with _client(env, env.alice) as c:
        assert (await c.get(url)).status_code == 200
        link = (await c.post(f"/api/files/bundles/{jid}/link")).json()["url"]
        await env.db.delete(share)
        await env.db.commit()
        assert (await c.get(url)).status_code == 403
        assert (await c.get(link)).status_code == 403


async def test_download_not_ready_and_list(env):
    r = await bs.plan_or_create(env.db, env.alice, ["my/문서"], dry_run=False, force_job=True)
    jid = r["job"]["id"]
    async with _client(env, env.alice) as c:
        assert (await c.get(f"/api/files/bundles/{jid}/download")).status_code == 409
        lst = (await c.get("/api/files/bundles")).json()["jobs"]
        assert [j["id"] for j in lst] == [jid] and lst[0]["status"] == "queued"
        assert (await c.get("/api/files/bundles/not-a-uuid")).status_code == 404
    async with _client(env, env.bob) as c:
        assert (await c.get("/api/files/bundles")).json()["jobs"] == []


# ─── 정리 ───


async def test_cleanup_expires_files_rows_and_orphans(env):
    jid, _ = await _ready(env)
    async with env.factory() as db:
        j = await db.get(FileBundleJob, jid)
        j.expires_at = bs._now() - timedelta(minutes=1)
        old = FileBundleJob(user_id="alice", name="old.zip", status="failed",
                            created_at=bs._now() - bs.KEEP_ROWS - timedelta(days=1))
        db.add(old)
        await db.commit()
        old_id = old.id
    orphan = bs.bundles_root() / "00000000-0000-4000-8000-000000000000"
    orphan.mkdir(parents=True)
    (orphan / "bundle.zip.part").write_bytes(b"x")
    past = time.time() - bs.ORPHAN_AFTER_S - 10
    os.utime(orphan, (past, past))
    young = bs.bundles_root() / "00000000-0000-4000-8000-000000000001"
    young.mkdir()

    stats = await bs.cleanup_once()
    assert stats["expired"] == 1 and stats["rows"] == 1 and stats["orphans"] == 1
    assert (await _job(env, jid)).status == "expired"
    assert not bs.job_dir(jid).exists()
    assert await _job(env, old_id) is None
    assert not orphan.exists() and young.exists()
    async with _client(env, env.alice) as c:
        assert (await c.get(f"/api/files/bundles/{jid}/download")).status_code == 410


async def test_policy_defaults_and_clamp(env):
    p = await bs.load_policy(env.db)
    assert p["threshold_bytes"] == 2048 * 1024 * 1024 and p["ttl"] == timedelta(hours=24)
    assert p["max_active"] == 2 and p["margin_bytes"] == 5 * 1024 ** 3
    await _set(env, bs.KEY_TTL_HOURS, "99999")
    await _set(env, bs.KEY_MAX_ACTIVE, "abc")
    p = await bs.load_policy(env.db)
    assert p["ttl"] == timedelta(hours=24 * 14) and p["max_active"] == 2
    vals = await bs.admin_values(env.db)
    assert vals["bundle_ttl_hours"] == 336 and vals["bundle_threshold_mb"] == 2048


async def test_admin_settings_roundtrip(client, duo_env):
    """관리 › 워크스페이스 › 일반: 기본값 조회, 저장, 범위 검사."""
    from tests.test_duo_mfa import _login

    await _login(client, await make_user(is_admin=True))
    r = (await client.get("/api/admin/settings/general")).json()
    assert (r["bundle_threshold_mb"], r["bundle_ttl_hours"], r["bundle_max_active_per_user"], r["bundle_disk_margin_gb"]) == (2048, 24, 2, 5)
    try:
        assert (await client.patch("/api/admin/settings/general", json={"bundle_ttl_hours": 48}, headers=web())).status_code == 200
        assert (await client.patch("/api/admin/settings/general", json={"bundle_ttl_hours": 0}, headers=web())).status_code == 400
        assert (await client.get("/api/admin/settings/general")).json()["bundle_ttl_hours"] == 48
    finally:
        await clear_settings(("files.bundle_",))
