"""파일·공유 링크·WOPI 구역 결함 수정 시험.

라우터 함수를 직접 부른다. 저장소 루트는 임시 폴더, DB 는 SQLite.
alice 가 my/docs(a.txt, r.docx)의 원 소유자, bob=보기, erin=공동 소유, root=관리자.
"""

import io
import json
import os
import sys
import types
import zipfile
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

if os.name == "nt" and "resource" not in sys.modules:
    sys.modules["resource"] = types.ModuleType("resource")

from app.db.models import AuditLog, Base, FileActivity, FileShare, ShareLink, User  # noqa: E402
from app.files import activity as act  # noqa: E402
from app.files import download_audit  # noqa: E402
from app.files import router as fr  # noqa: E402
from app.files import service as fs  # noqa: E402
from app.files import trash_meta  # noqa: E402
from app.files.schemas import ShareLinkCreate, ShareUnlockRequest, TrashRestoreRequest  # noqa: E402

USERS = ("alice", "bob", "erin", "root")


class Req:
    """Request 대용 — headers·cookies·body 만 쓴다."""

    def __init__(self, headers=None, cookies=None, body: bytes = b""):
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.cookies = dict(cookies or {})
        self._body = body
        self.method = "GET"
        self.client = None

    async def body(self):
        return self._body


async def _row(env, link) -> ShareLink:
    return (await env.db.execute(select(ShareLink).where(ShareLink.token == link.token))).scalar_one()


async def _status(coro) -> int:
    with pytest.raises(HTTPException) as e:
        await coro
    return e.value.status_code


@pytest.fixture()
async def env(tmp_path: Path, monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    async def _session():
        return factory()

    monkeypatch.setattr(act, "_session", _session)
    monkeypatch.setattr(fr.settings, "storage_root", str(tmp_path))
    monkeypatch.setattr(fs, "STORAGE_ROOT", tmp_path)
    monkeypatch.setattr(fs, "VERSIONS_ROOT", tmp_path / ".versions")
    fs._dir_cache.clear()
    download_audit._seen.clear()
    download_audit._list_counts.clear()

    async def _no_redis():
        raise ConnectionError("시험에서는 Redis 를 쓰지 않는다")
    monkeypatch.setattr(download_audit, "_redis", _no_redis)

    from app.notifications import service as notif

    async def create_notification(db, user_id, type, title, body=None, link=None, **kw):
        return {"id": "1"}

    monkeypatch.setattr(notif, "create_notification", create_notification)

    async with factory() as db:
        for uid in USERS:
            db.add(User(id=uid, username=uid, email=f"{uid}@x", password_hash="x", display_name=uid.title(),
                        is_admin=(uid == "root")))
        await db.commit()
        home = tmp_path / "users" / "alice"
        (home / "docs").mkdir(parents=True)
        (home / "docs" / "a.txt").write_text("hello")
        (home / "docs" / "r.docx").write_bytes(b"DOCX-v1")
        (home / "big.bin").write_bytes(bytes(range(256)) * 64)
        for u in USERS[1:]:
            (tmp_path / "users" / u).mkdir(parents=True)
        users = {u: await db.get(User, u) for u in USERS}
        await fr.share_with_users(body=fr.ShareUserCreate(path="my/docs", user_ids=["bob"], role="view"),
                                  user=users["alice"], db=db)
        await fr.share_with_users(body=fr.ShareUserCreate(path="my/docs", user_ids=["erin"], role="owner"),
                                  user=users["alice"], db=db)
        sids = {r.shared_with_user_id: r.id for r in (await db.execute(select(FileShare))).scalars().all()}
        yield SimpleNamespace(db=db, u=users, sid=sids, root=tmp_path, home=home)
    await engine.dispose()


async def _audit_rows(env, action):
    return (await env.db.execute(select(AuditLog).where(AuditLog.action == action))).scalars().all()


# ─── #12·#33·#130 정지된 사용자가 만든 공개 링크 ───


@pytest.mark.asyncio
async def test_link_of_deactivated_creator_is_closed_and_reopens_on_reactivation(env):
    from app.wopi import share as wshare
    db = env.db
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/docs/a.txt"), user=env.u["alice"], db=db)
    folder = await fr.create_share_link(body=ShareLinkCreate(paths=["my/docs"]), user=env.u["alice"], db=db)
    assert (await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)).status_code == 200

    env.u["alice"].is_active = False
    await db.commit()
    assert await _status(fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)) == 404
    assert await _status(fr.list_shared_link_folder(token=folder.token, request=Req(), sub="", access=None, db=db)) == 404
    assert await _status(fr.unlock_shared(token=link.token, body=ShareUnlockRequest(password="x"), db=db)) == 404
    assert await _status(wshare.shared_info(token=link.token, db=db)) == 404

    env.u["alice"].is_active = True     # 복직하면 링크가 그대로 다시 열린다(지우지 않았다)
    await db.commit()
    assert (await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)).status_code == 200
    assert (await wshare.shared_info(token=link.token, db=db)).name


# ─── #37 Range 요청과 횟수 ───


def _resume_cookie(resp, name: str | None = None) -> str | None:
    name = name or fr.SHARE_RESUME_COOKIE
    for k, v in resp.raw_headers:
        if k.decode().lower() == "set-cookie" and v.decode().startswith(name + "="):
            return v.decode().split(";", 1)[0].split("=", 1)[1]
    return None


async def _count(env, link) -> int:
    row = await env.db.get(ShareLink, link.id)
    await env.db.refresh(row)
    return row.download_count


@pytest.mark.asyncio
async def test_limited_link_resume_with_key_is_not_counted(env):
    db = env.db
    big = env.home / "big.bin"
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/big.bin", one_time=True), user=env.u["alice"], db=db)
    first = await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)
    key = _resume_cookie(first)
    assert key and fr.resume_key_ok(await _row(env, link), key, fr.resume_scope(None, big))
    assert await _count(env, link) == 1
    # 끊긴 뒤 이어받기(키 있음) — 세지 않고 내준다
    for rng in ("bytes=100-", "bytes=100-199"):
        again = await fr.download_shared(token=link.token, request=Req({"Range": rng}, {fr.SHARE_RESUME_COOKIE: key}),
                                         access=None, inline=False, db=db)
        assert again.status_code == 200      # FileResponse(실제 206 은 전송 단계에서 Starlette 가 만든다)
    assert await _count(env, link) == 1
    # 키 없이 구간 요청으로 횟수를 피할 수 없다
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"}), access=None,
                                            inline=False, db=db)) == 410
    # 다른 링크의 키·위조 키도 안 된다
    other = await fr.create_share_link(body=ShareLinkCreate(path="my/big.bin", one_time=True), user=env.u["alice"], db=db)
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"},
                                            {fr.SHARE_RESUME_COOKIE: fr.make_resume_key(await _row(env, other), fr.resume_scope(None, big))}),
                                            access=None, inline=False, db=db)) == 410
    # 처음부터 받는 새 요청은 여전히 막힌다
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=0-"},
                                            {fr.SHARE_RESUME_COOKIE: key}), access=None, inline=False, db=db)) == 410


@pytest.mark.asyncio
async def test_resume_key_rejects_suffix_and_multi_ranges(env):
    """키가 있어도 끝에서 세는 구간·여러 구간으로 전체를 다시 받을 수 없다."""
    db = env.db
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/big.bin", one_time=True), user=env.u["alice"], db=db)
    key = _resume_cookie(await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db))
    assert key
    size = (env.home / "big.bin").stat().st_size
    for rng in (f"bytes=-{size}", "bytes=0-0,1-", "bytes=1-5,6-", "bytes=0-", f"bytes=5-2"):
        assert await _status(fr.download_shared(token=link.token, request=Req({"Range": rng}, {fr.SHARE_RESUME_COOKIE: key}),
                                                access=None, inline=False, db=db)) == 410, rng
    assert await _count(env, link) == 1


@pytest.mark.asyncio
async def test_resume_key_is_void_after_file_changes(env):
    db = env.db
    big = env.home / "big.bin"
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/big.bin", one_time=True), user=env.u["alice"], db=db)
    key = _resume_cookie(await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db))
    big.write_bytes(b"changed" * 100)
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=10-"}, {fr.SHARE_RESUME_COOKIE: key}),
                                            access=None, inline=False, db=db)) == 410


@pytest.mark.asyncio
async def test_folder_link_resume_key_is_bound_to_sub_file(env):
    """폴더 링크에서 한 파일로 받은 키로 같은 폴더의 다른 파일을 세지 않고 받을 수 없다."""
    db = env.db
    link = await fr.create_share_link(body=ShareLinkCreate(paths=["my/docs"]), user=env.u["alice"], db=db)
    row = await db.get(ShareLink, link.id)
    row.max_downloads = 2
    await db.commit()
    first = await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, sub="a.txt", db=db)
    name_a = fr.resume_cookie_name("a.txt")
    key_a = _resume_cookie(first, name_a)
    assert key_a and name_a != fr.SHARE_RESUME_COOKIE and name_a != fr.resume_cookie_name("r.docx")
    # 같은 파일 이어받기는 세지 않는다
    await fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"}, {name_a: key_a}),
                             access=None, inline=False, sub="a.txt", db=db)
    assert await _count(env, link) == 1
    # 다른 파일에 그 키를 어느 쿠키 이름으로 실어도 새 내려받기로 센다
    cookies = {name_a: key_a, fr.resume_cookie_name("r.docx"): key_a, fr.SHARE_RESUME_COOKIE: key_a}
    await fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"}, cookies),
                             access=None, inline=False, sub="r.docx", db=db)
    assert await _count(env, link) == 2
    # 한도에 닿은 뒤에는 다른 파일을 키로 받을 수 없다(같은 파일 이어받기는 된다)
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=2-"}, {fr.SHARE_RESUME_COOKIE: key_a,
                                            name_a: key_a}), access=None, inline=False, sub="r.docx", db=db)) == 410
    ok = await fr.download_shared(token=link.token, request=Req({"Range": "bytes=2-"}, {name_a: key_a}),
                                  access=None, inline=False, sub="a.txt", db=db)
    assert ok.status_code == 200


@pytest.mark.asyncio
async def test_zip_response_ignores_resume_key(env):
    """zip 은 Range 를 무시하고 전체를 보내므로 키가 있어도 센다."""
    db = env.db
    link = await fr.create_share_link(body=ShareLinkCreate(paths=["my/docs"]), user=env.u["alice"], db=db)
    row = await db.get(ShareLink, link.id)
    row.max_downloads = 2
    await db.commit()
    await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)
    assert await _count(env, link) == 1
    forged = {fr.SHARE_RESUME_COOKIE: fr.make_resume_key(await _row(env, link), ""),
              fr.resume_cookie_name("sub"): fr.make_resume_key(await _row(env, link), "")}
    await fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"}, forged), access=None, inline=False, db=db)
    assert await _count(env, link) == 2
    assert await _status(fr.download_shared(token=link.token, request=Req({"Range": "bytes=1-"}, forged),
                                            access=None, inline=False, db=db)) == 410


@pytest.mark.asyncio
async def test_unlimited_link_range_requests_do_not_inflate_count(env):
    db = env.db
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/big.bin"), user=env.u["alice"], db=db)
    await fr.download_shared(token=link.token, request=Req(), access=None, inline=False, db=db)
    for rng in ("bytes=100-199", "bytes=200-"):
        await fr.download_shared(token=link.token, request=Req({"Range": rng}), access=None, inline=False, db=db)
    row = await db.get(ShareLink, link.id)
    await db.refresh(row)
    assert row.download_count == 1


# ─── #34 휴지통과 버전 기록 ───


@pytest.mark.asyncio
async def test_purging_trash_item_keeps_versions_of_new_file_with_same_name(env):
    db, alice = env.db, env.u["alice"]
    f = env.home / "docs" / "a.txt"
    fs.snapshot_version(f, "alice", "docs/a.txt")
    old_versions = [v["version"] for v in fs.list_versions("alice", "docs/a.txt")]
    assert len(old_versions) == 1
    r = await fr.delete_file(path="my/docs/a.txt", permanent=False, user=alice, db=db)
    # 옛 스냅샷은 휴지통 키로 옮겨져 원래 자리엔 없다
    assert fs.list_versions("alice", "docs/a.txt") == []
    # 같은 이름으로 새 파일을 만들고 덮어써 버전이 쌓인다
    f.write_text("new-1")
    import time
    time.sleep(0.01)
    fs.snapshot_version(f, "alice", "docs/a.txt")
    new_versions = [v["version"] for v in fs.list_versions("alice", "docs/a.txt")]
    assert len(new_versions) == 1 and new_versions != old_versions
    # 옛 항목을 영구 삭제해도 새 파일의 버전은 그대로
    await fr.delete_trash_item(trash_name=r["trash_name"], user=alice, db=db)
    assert [v["version"] for v in fs.list_versions("alice", "docs/a.txt")] == new_versions
    assert not (env.root / ".versions" / "alice" / trash_meta.versions_trash_rel("alice", r["trash_name"])).exists()


@pytest.mark.asyncio
async def test_restore_brings_versions_back_and_empty_trash_spares_live_file(env):
    db, alice = env.db, env.u["alice"]
    f = env.home / "docs" / "a.txt"
    fs.snapshot_version(f, "alice", "docs/a.txt")
    r = await fr.delete_file(path="my/docs/a.txt", permanent=False, user=alice, db=db)
    await fr.restore_from_trash(body=TrashRestoreRequest(trash_name=r["trash_name"]), user=alice, db=db)
    assert len(fs.list_versions("alice", "docs/a.txt")) == 1

    # 옛 방식(버전 키 없는 메타) 항목 + 같은 경로에 살아 있는 새 파일 → 휴지통 비우기가 새 파일 버전을 지우지 않는다
    trash = fr._trash_dir(alice)
    (trash / "20260101000000_a.txt").write_text("legacy")
    fr._update_trash_meta(alice, lambda m: m.update({"20260101000000_a.txt": {
        "original_path": "my/docs/a.txt", "trashed_at": "2026-01-01T00:00:00+00:00"}}))
    await fr.empty_trash(user=alice, db=db)
    assert len(fs.list_versions("alice", "docs/a.txt")) == 1
    assert fr._load_trash_meta(alice) == {}


@pytest.mark.asyncio
async def test_coowner_delete_parks_versions_in_owner_trash(env):
    db = env.db
    fs.snapshot_version(env.home / "docs" / "a.txt", "alice", "docs/a.txt")
    r = await fr.delete_file(path=f"shared-with-me/{env.sid['erin']}/a.txt", permanent=False, user=env.u["erin"], db=db)
    meta = fr._load_trash_meta("alice")
    assert meta[r["trash_name"]]["versions"] == {"owner": "alice", "rel": trash_meta.versions_trash_rel("alice", r["trash_name"])}
    await fr.restore_from_trash(body=TrashRestoreRequest(trash_name=r["trash_name"]), user=env.u["alice"], db=db)
    assert len(fs.list_versions("alice", "docs/a.txt")) == 1


# ─── #38 휴지통 메타 동시 갱신 ───


def test_retention_keeps_entries_added_while_it_was_deleting(env, monkeypatch):
    from datetime import datetime, timezone

    from app.files import retention
    user_dir = env.root / "users" / "alice"
    trash = user_dir / ".trash"
    trash.mkdir(exist_ok=True)
    (trash / "20200101000000_old.txt").write_text("x")
    meta_path = user_dir / trash_meta.META_NAME
    trash_meta.update(meta_path, lambda m: m.update({"20200101000000_old.txt": {
        "original_path": "my/old.txt", "trashed_at": "2020-01-01T00:00:00+00:00"}}))

    real_remove = retention.remove_within

    def slow_remove(p, root, stats):
        # 정리 작업이 지우는 사이 사용자가 다른 파일을 휴지통으로 보낸다
        (trash / "20261211000000_new.txt").write_text("y")
        trash_meta.update(meta_path, lambda m: m.update({"20261211000000_new.txt": {
            "original_path": "my/new.txt", "trashed_at": "2026-12-11T00:00:00+00:00"}}))
        return real_remove(p, root, stats)

    monkeypatch.setattr(retention, "remove_within", slow_remove)
    retention.expire_trash_for_user(user_dir, 30, now=datetime(2026, 12, 11, tzinfo=timezone.utc))
    meta = trash_meta.read(meta_path)
    assert "20200101000000_old.txt" not in meta
    assert meta["20261211000000_new.txt"]["original_path"] == "my/new.txt"


@pytest.mark.asyncio
async def test_empty_trash_keeps_entry_reserved_but_not_yet_moved(env, monkeypatch):
    """삭제가 메타에 자리를 잡고 본체를 옮기기 전에 휴지통 비우기가 돌아도 그 자리는 남는다."""
    db, alice = env.db, env.u["alice"]
    real_move = fr.shutil.move
    moves: list[tuple[str, str]] = []

    def _record_move(src, dst):
        moves.append((src, dst))
        return dst

    monkeypatch.setattr(fr.shutil, "move", _record_move)
    r = await fr.delete_file(path="my/docs/a.txt", permanent=False, user=alice, db=db)
    monkeypatch.setattr(fr.shutil, "move", real_move)
    # 옮기기가 끝나기 전(본체 없음) 상태에서 비우기
    meta_path = env.root / "users" / "alice" / trash_meta.META_NAME
    trash_meta.update(meta_path, lambda m: m.update({"20200101000000_stale.txt": {
        "original_path": "my/stale.txt", "trashed_at": "2020-01-01T00:00:00+00:00"}}))
    await fr.empty_trash(user=alice, db=db)
    meta = trash_meta.read(meta_path)
    assert r["trash_name"] in meta              # 막 기록된 자리는 남는다
    assert "20200101000000_stale.txt" not in meta   # 오래된 본체 없는 항목은 정리된다
    # 이제 옮기기가 끝나면 복원할 수 있다
    src, dst = moves[0]
    real_move(src, dst)
    res = await fr.restore_from_trash(body=TrashRestoreRequest(trash_name=r["trash_name"]), user=alice, db=db)
    assert res["ok"] and (env.home / "docs" / "a.txt").read_text() == "hello"


def test_trash_meta_update_is_serialized_across_threads(tmp_path):
    import threading
    p = tmp_path / trash_meta.META_NAME

    def add(i):
        trash_meta.update(p, lambda m: m.update({f"k{i}": {"original_path": f"my/{i}"}}))

    ts = [threading.Thread(target=add, args=(i,)) for i in range(40)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert len(trash_meta.read(p)) == 40


# ─── #39 긴 이름 휴지통 ───


@pytest.mark.asyncio
async def test_long_name_can_be_trashed_and_restored(env):
    db, alice = env.db, env.u["alice"]
    name = "가" * 80 + ".docx"          # 245바이트 — validate_name 은 통과, 예전 휴지통 이름은 260바이트
    assert len(name.encode()) <= 255
    (env.home / name).write_bytes(b"x")
    r = await fr.delete_file(path=f"my/{name}", permanent=False, user=alice, db=db)
    assert len(r["trash_name"].encode()) <= 255 and r["trash_name"].endswith(".docx")
    items = (await fr.list_trash(user=alice, db=db)).items
    assert any(i.name == name for i in items)
    await fr.restore_from_trash(body=TrashRestoreRequest(trash_name=r["trash_name"]), user=alice, db=db)
    assert (env.home / name).is_file()


def test_trash_name_never_exceeds_255_bytes():
    for name in ("a" * 255, "가" * 85, "x" * 200 + "." + "y" * 54, "보고서.tar.gz"):
        for c in (0, 1, 12):
            assert len(trash_meta.trash_name_for("20261211000000", name, c).encode()) <= 255
    assert trash_meta.trash_name_for("20261211000000", "짧은.txt") == "20261211000000_짧은.txt"


# ─── #42 공동 소유자의 영구 삭제 ───


@pytest.mark.asyncio
async def test_coowner_cannot_permanently_delete(env):
    p = f"shared-with-me/{env.sid['erin']}/a.txt"
    assert await _status(fr.delete_file(path=p, permanent=True, user=env.u["erin"], db=env.db)) == 403
    assert (env.home / "docs" / "a.txt").is_file()


# ─── #41 색인할 수 없는 이름 ───


def test_validate_name_rejects_lone_surrogate():
    with pytest.raises(fs.InvalidNameError):
        fs.validate_name("보고서\udcff.txt")


@pytest.mark.skipif(os.name == "nt", reason="바이트 이름은 리눅스 파일시스템에서만")
def test_indexer_skips_non_utf8_names(tmp_path):
    from app.files import indexer
    root = tmp_path / "scope"
    root.mkdir()
    (root / "ok.txt").write_text("a")
    os.mkdir(os.fsencode(str(root)) + b"/\xb0\xa1dir")
    with open(os.fsencode(str(root)) + b"/\xb0\xa1dir/in.txt", "w") as fh:
        fh.write("b")
    with open(os.fsencode(str(root)) + b"/\xc7\xd1.txt", "w") as fh:
        fh.write("c")
    rows, alive = indexer._scan_scope(root, "u", {})
    assert {r["rel_path"] for r in rows} == {"ok.txt"} and alive == {"ok.txt"}
    for r in rows:
        for k in ("rel_path", "parent_dir", "name"):
            r[k].encode("utf-8")


# ─── #44 여러 항목 zip 이름 겹침 ───


@pytest.mark.asyncio
async def test_multi_zip_disambiguates_same_names(env):
    (env.home / "other").mkdir()
    (env.home / "other" / "a.txt").write_text("other")
    resp = await fr.download_multi(body=fr.MultiDownloadRequest(paths=["my/docs/a.txt", "my/other/a.txt", "my/docs"]),
                                   request=Req(), user=env.u["alice"], db=env.db)
    data = b"".join([c async for c in resp.body_iterator]) if hasattr(resp.body_iterator, "__aiter__") \
        else b"".join(resp.body_iterator)
    names = zipfile.ZipFile(io.BytesIO(data)).namelist()
    assert len(names) == len(set(names))
    assert "a.txt" in names and "a (2).txt" in names and "docs/a.txt" in names


# ─── #132·#133 감사 기록 ───


@pytest.mark.asyncio
async def test_zip_downloads_are_audited(env):
    await fr.download_zip(path="my/docs", request=Req(), user=env.u["alice"], db=env.db)
    await fr.download_multi(body=fr.MultiDownloadRequest(paths=[f"shared-with-me/{env.sid['bob']}/a.txt"]),
                            request=Req(), user=env.u["bob"], db=env.db)
    rows = await _audit_rows(env, "files.zip.download")
    assert len(rows) == 2
    d0, d1 = json.loads(rows[0].details), json.loads(rows[1].details)
    assert d0["paths"] == ["my/docs"] and d0["kind"] == "folder"
    assert d1["via_share"] is True and d1["owners"] == ["alice"]
    # 공유받은 항목이면 원 소유자가 보는 활동 기록에도 남는다
    acts = (await env.db.execute(select(FileActivity).where(FileActivity.action == "zip_download"))).scalars().all()
    assert acts and acts[0].user_id == "bob"


@pytest.mark.asyncio
async def test_admin_access_to_user_area_is_audited_once(env):
    root = env.u["root"]
    for _ in range(3):
        await fr.download_file(request=Req(), path="users/alice/docs/a.txt", user=root, db=env.db)
    await fr.download_zip(path="users/alice/docs", request=Req(), user=root, db=env.db)
    await fr.list_files(path="users/alice/docs", user=root, db=env.db)
    await fr.list_files(path="users/alice", user=root, db=env.db)
    rows = await _audit_rows(env, "files.admin_access")
    assert len(rows) == 1 and rows[0].resource_id == "alice"
    assert json.loads(rows[0].details) == {"path": "users/alice/docs/a.txt", "action": "download"}
    assert len(await _audit_rows(env, "files.admin_list")) == 1
    zips = await _audit_rows(env, "files.zip.download")
    assert json.loads(zips[0].details)["admin_access"] is True
    # 본인 영역·관리자 자신은 남기지 않는다
    await fr.download_file(request=Req(), path="my/docs/a.txt", user=env.u["alice"], db=env.db)
    assert len(await _audit_rows(env, "files.admin_access")) == 1


class _FakeRedis:
    """워커 사이에서 함께 보는 Redis 대용(SET NX EX·INCR·EXPIRE·GET/DELETE 파이프라인만)."""

    def __init__(self):
        self.kv: dict[str, str] = {}

    async def set(self, k, v, nx=False, ex=None):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def incr(self, k):
        self.kv[k] = str(int(self.kv.get(k, 0)) + 1)
        return int(self.kv[k])

    async def expire(self, k, sec):
        return True

    def pipeline(self, transaction=True):
        outer = self

        class _P:
            def __init__(self):
                self.ops = []

            async def __aenter__(self):
                return self

            async def __aexit__(self, *a):
                return False

            def get(self, k):
                self.ops.append(("get", k))

            def delete(self, k):
                self.ops.append(("del", k))

            async def execute(self):
                out = []
                for op, k in self.ops:
                    out.append(outer.kv.get(k) if op == "get" else int(outer.kv.pop(k, None) is not None))
                return out
        return _P()


@pytest.mark.asyncio
async def test_admin_audit_dedupe_is_shared_across_workers(env, monkeypatch):
    """중복 거르기·폴더 수 집계를 Redis 로 함께 본다 — 워커 메모리를 비워도(다른 워커) 다시 남지 않는다."""
    fake = _FakeRedis()

    async def _r():
        return fake
    monkeypatch.setattr(download_audit, "_redis", _r)
    root = env.u["root"]
    for _ in range(3):
        await fr.download_file(request=Req(), path="users/alice/docs/a.txt", user=root, db=env.db)
        download_audit._seen.clear()          # 다음 요청은 다른 워커가 받았다고 본다
        download_audit._list_counts.clear()
    assert len(await _audit_rows(env, "files.admin_access")) == 1
    await download_audit.record_admin_list(env.db, root, "users/alice")
    for sub in ("users/alice/docs", "users/alice/x", "users/alice/y"):
        download_audit._seen.clear()
        download_audit._list_counts.clear()
        await download_audit.record_admin_list(env.db, root, sub)
    assert len(await _audit_rows(env, "files.admin_list")) == 1
    # 간격이 지나면(키 만료) 그 사이 열어 본 폴더 수가 한 기록에 모인다
    for k in [k for k in fake.kv if k.startswith(download_audit.REDIS_PREFIX + "seen:")]:
        fake.kv.pop(k)
    await download_audit.record_admin_list(env.db, root, "users/alice/z")
    rows = await _audit_rows(env, "files.admin_list")
    assert len(rows) == 2
    assert json.loads(rows[1].details)["folders_since_last"] == 4


# ─── WOPI: #35 저장 전 버전, #36 사라진 파일, #131 재검사 ───


@pytest.fixture()
def wopi(monkeypatch):
    from app.wopi import router as wr

    async def _no_lock(_subject):
        return None
    monkeypatch.setattr(wr, "get_current_lock_id", _no_lock)
    return wr


def _wtok(wr, user, path="my/docs/r.docx", owner=None, perm="edit", link_id=None):
    from app.wopi.tokens import create_wopi_token
    owner = owner or user
    t = create_wopi_token(user_id=user, user_name=user, virtual_path=path, permissions=perm, owner_id=owner,
                          scope=wr.session_scope(path, owner), link_id=link_id)
    return t, wr._encode_file_id(path, wr.session_scope(path, owner))


@pytest.mark.asyncio
async def test_wopi_put_snapshots_previous_content_with_min_interval(env, wopi):
    wr = wopi
    tok, fid = _wtok(wr, "alice")
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v2"), access_token=tok, x_wopi_lock="", db=env.db)
    vs = fs.list_versions("alice", "docs/r.docx")
    assert len(vs) == 1
    snap = env.root / ".versions" / "alice" / "docs" / "r.docx" / vs[0]["version"]
    assert snap.read_bytes() == b"DOCX-v1"
    # 간격 안의 잦은 자동 저장은 스냅샷을 더 만들지 않는다
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v3"), access_token=tok, x_wopi_lock="", db=env.db)
    assert len(fs.list_versions("alice", "docs/r.docx")) == 1
    # 관리자가 간격을 0 으로 두면 저장마다 남긴다
    from app.admin.settings import set_setting
    await set_setting(env.db, wr.KEY_OFFICE_SNAPSHOT_MIN, "0")
    import time
    time.sleep(0.01)
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v4"), access_token=tok, x_wopi_lock="", db=env.db)
    assert len(fs.list_versions("alice", "docs/r.docx")) == 2
    assert (env.home / "docs" / "r.docx").read_bytes() == b"DOCX-v4"


@pytest.mark.asyncio
async def test_wopi_put_snapshots_content_changed_by_other_path_within_interval(env, wopi):
    """업로드 등 다른 길로 바뀐 내용은 최소 간격 안이어도 편집기 저장 전에 스냅샷으로 남긴다."""
    wr = wopi
    doc = env.home / "docs" / "r.docx"
    tok, fid = _wtok(wr, "alice")
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v2"), access_token=tok, x_wopi_lock="", db=env.db)
    assert len(fs.list_versions("alice", "docs/r.docx")) == 1
    # 덮어쓰기 업로드(업로드는 이전본을 스냅샷으로 남긴 뒤 새 내용을 쓴다)
    import time
    time.sleep(0.01)
    fs.snapshot_version(doc, "alice", "docs/r.docx")
    doc.write_bytes(b"UPLOADED")
    time.sleep(0.01)
    # 10분 안의 편집기 저장 — 방금 올린 내용이 스냅샷 없이 사라지면 안 된다
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v3"), access_token=tok, x_wopi_lock="", db=env.db)
    vs = fs.list_versions("alice", "docs/r.docx")
    contents = {(env.root / ".versions" / "alice" / "docs" / "r.docx" / v["version"]).read_bytes() for v in vs}
    assert b"UPLOADED" in contents and len(vs) == 3
    # 편집기가 쓴 내용 위의 잦은 저장은 여전히 거른다
    await wr.wopi_put_file(fid, Req(body=b"DOCX-v4"), access_token=tok, x_wopi_lock="", db=env.db)
    assert len(fs.list_versions("alice", "docs/r.docx")) == 3
    # 표식은 버전 목록에 보이지 않는다
    assert all(v["version"].isdigit() for v in fs.list_versions("alice", "docs/r.docx"))


@pytest.mark.asyncio
async def test_wopi_put_does_not_resurrect_deleted_or_moved_file(env, wopi):
    wr = wopi
    tok, fid = _wtok(wr, "alice")
    await fr.delete_file(path="my/docs", permanent=False, user=env.u["alice"], db=env.db)
    assert await _status(wr.wopi_put_file(fid, Req(body=b"late save"), access_token=tok, x_wopi_lock="", db=env.db)) == 404
    assert not (env.home / "docs").exists()


@pytest.mark.asyncio
async def test_wopi_rechecks_access_on_every_call(env, wopi):
    wr = wopi
    # 공유받은 보기 사용자(bob) — 공유를 해제하면 읽기도 막힌다
    tok, fid = _wtok(wr, "bob", owner="alice", perm="view")
    assert (await wr.wopi_get_file(fid, access_token=tok, db=env.db)).status_code == 200
    await wr.wopi_check_file_info(fid, access_token=tok, db=env.db)
    await fr.delete_user_share(share_id=env.sid["bob"], user=env.u["alice"], db=env.db)
    assert await _status(wr.wopi_get_file(fid, access_token=tok, db=env.db)) == 403
    assert await _status(wr.wopi_check_file_info(fid, access_token=tok, db=env.db)) == 403
    # 정지된 소유자 본인 토큰은 저장도 읽기도 못 한다
    otok, ofid = _wtok(wr, "alice")
    env.u["alice"].is_active = False
    await env.db.commit()
    assert await _status(wr.wopi_put_file(ofid, Req(body=b"x"), access_token=otok, x_wopi_lock="", db=env.db)) == 403
    assert await _status(wr.wopi_get_file(ofid, access_token=otok, db=env.db)) == 403
    env.u["alice"].is_active = True
    await env.db.commit()
    # 관리자가 "전체 사용자"에서 연 문서(소유자 기준 경로)는 저장할 수 있다
    atok, afid = _wtok(wr, "root", owner="alice")
    await wr.wopi_put_file(afid, Req(body=b"by-admin"), access_token=atok, x_wopi_lock="", db=env.db)
    assert (env.home / "docs" / "r.docx").read_bytes() == b"by-admin"


@pytest.mark.asyncio
async def test_wopi_guest_token_dies_with_link(env, wopi):
    wr = wopi
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/docs/r.docx"), user=env.u["alice"], db=env.db)
    tok, fid = _wtok(wr, "guest-abcd", owner="alice", perm="view", link_id=link.id)
    assert (await wr.wopi_get_file(fid, access_token=tok, db=env.db)).status_code == 200
    await fr.delete_share_link(link_id=link.id, user=env.u["alice"], db=env.db)
    assert await _status(wr.wopi_get_file(fid, access_token=tok, db=env.db)) == 403


@pytest.mark.asyncio
async def test_open_shared_counts_limited_view_link(env, monkeypatch):
    from app.wopi import router as wr
    from app.wopi import share as wshare

    async def _avail(_e):
        return True

    async def _url(*_a, **_k):
        return "/onlyoffice/x"
    monkeypatch.setattr(wshare, "_check_editor_available", _avail)
    monkeypatch.setattr(wshare, "_build_editor_url", _url)
    monkeypatch.setattr(wr, "_select_editor", lambda name, pref: "onlyoffice")
    body = wshare.SharedOpenRequest(name="손님")
    link = await fr.create_share_link(body=ShareLinkCreate(path="my/docs/r.docx"), user=env.u["alice"], db=env.db)
    (await env.db.get(ShareLink, link.id)).max_downloads = 2
    await env.db.commit()
    await wshare.open_shared(token=link.token, body=body, db=env.db)
    await wshare.open_shared(token=link.token, body=body, db=env.db)
    assert await _status(wshare.open_shared(token=link.token, body=body, db=env.db)) == 410
    # 같이 편집 링크는 열 때 세지 않는다
    edit = await fr.create_share_link(body=ShareLinkCreate(path="my/docs/r.docx", can_edit=True, one_time=True),
                                      user=env.u["alice"], db=env.db)
    for _ in range(3):
        assert (await wshare.open_shared(token=edit.token, body=body, db=env.db)).can_edit is True


# ─── #40 ws-nginx 공개 링크 내려받기 버퍼링 ───


def test_nginx_public_link_download_has_no_temp_file_buffering():
    conf = Path(__file__).resolve().parents[2] / "nginx" / "nginx.conf"
    if not conf.is_file():
        pytest.skip("nginx.conf 가 없는 실행 환경(백엔드만 복사한 시험)")
    text = conf.read_text(encoding="utf-8")
    start = text.index('location ~ "^/api/files/(download(-zip|-multi)?|bundles/[0-9a-f-]+/download|shared/[^/]+|shared-with-me/[^/]+/download|versions/download)$"')
    block = text[start:text.index("}", start)]
    assert "proxy_max_temp_file_size 0;" in block


async def test_wopi_rechecks_files_grant_for_owner(env, wopi):
    from app.groups.models import Group, ModuleGrant

    tok, fid = _wtok(wopi, "alice")
    assert (await wopi.wopi_get_file(fid, access_token=tok, db=env.db)).status_code == 200
    env.db.add(Group(id="g-other", name="only-others"))
    env.db.add(ModuleGrant(group_id="g-other", module_id="files"))
    await env.db.commit()
    assert await _status(wopi.wopi_get_file(fid, access_token=tok, db=env.db)) == 403
    assert await _status(wopi.wopi_check_file_info(fid, access_token=tok, db=env.db)) == 403
    assert await _status(wopi.wopi_put_file(fid, Req(body=b"data"), access_token=tok, x_wopi_lock="", db=env.db)) == 403
