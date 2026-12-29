"""메모 견본 플러그인 — 활성 검사(DB 기준)·입력 검증·낙관적 잠금·건수 상한·계정 삭제 훅·테이블 생성.

backend 의 app.* 를 import 할 수 있는 환경에서 단독으로 실행한다(실행 방법은 CONTRIBUTING.md "플러그인").
DB 는 임시 SQLite 파일이다.
"""
from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="notes-test-")
os.environ.update({
    "DATABASE_URL": f"sqlite+aiosqlite:///{_TMP}/app.db",
    "SECRET_KEY": "test-secret-key-not-for-production",
    "DEBUG": "true",
    "APP_URL": "http://localhost:8000",
    "DOMAIN": "localhost",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "RATE_LIMIT_STORAGE_URI": "memory://",
    "STORAGE_ROOT": _TMP,
})

import pytest  # noqa: E402
from fastapi import FastAPI, HTTPException  # noqa: E402
from fastapi.exceptions import RequestValidationError  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from sqlalchemy import delete, select  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, BACKEND / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


# 로더와 같은 모듈 이름(plugin_<id>_models / plugin_<id>_router)
models = _load("plugin_notes_models", "models.py")
nr = _load("plugin_notes_router", "router.py")
Note = models.Note

import app.groups.models  # noqa: E402,F401 — 그룹 권한 검사가 읽는 표 등록
from app.auth.deps import get_current_user  # noqa: E402
from app.db.models import Base as CoreBase, SystemSetting, User  # noqa: E402
from app.db.session import async_session, engine  # noqa: E402
from app.modules import registry  # noqa: E402

B = "/api/plugins/notes"
ALICE = User(id="u-alice", username="alice", display_name="앨리스", is_admin=False, is_active=True, email="al@x", token_version=0)
BOB = User(id="u-bob", username="bob", display_name="밥", is_admin=False, is_active=True, email="b@x", token_version=0)

_current: dict = {"user": ALICE}


def _app():
    app = FastAPI()
    app.include_router(nr.router, prefix=B)

    # 운영 main.py 의 422 처리기와 같은 모양(입력값을 응답에 싣지 않는다)
    @app.exception_handler(RequestValidationError)
    async def _validation(request, exc):
        return JSONResponse(status_code=422, content={"detail": [
            {"type": e.get("type"), "loc": e.get("loc"), "msg": e.get("msg")} for e in exc.errors()]})

    def _user():
        if _current["user"] is None:
            raise HTTPException(401)
        return _current["user"]
    app.dependency_overrides[get_current_user] = _user
    return app


_APP = _app()


async def _req(user, method, url="", **kw):
    _current["user"] = user
    async with AsyncClient(transport=ASGITransport(app=_APP), base_url="http://t") as c:
        return await c.request(method, B + url, **kw)


async def _set_module(enabled: bool | None):
    async with async_session() as s:
        await s.execute(delete(SystemSetting).where(SystemSetting.key == "module.notes.enabled"))
        if enabled is not None:
            s.add(SystemSetting(key="module.notes.enabled", value="true" if enabled else "false"))
        await s.commit()


@pytest.fixture(autouse=True)
async def db_ready(monkeypatch):
    async with engine.begin() as conn:
        await conn.run_sync(CoreBase.metadata.create_all)
    await nr._ensure_table()
    monkeypatch.setitem(registry._module_states, "notes", True)
    await _set_module(True)
    yield
    async with engine.begin() as conn:
        await conn.execute(Note.__table__.delete())


async def _create(user=ALICE, **body):
    r = await _req(user, "POST", json={"title": "t", "content": "c", **body})
    assert r.status_code == 200, r.text
    return r.json()


# ── 기본 CRUD·소유자 격리 ──

async def test_crud_and_owner_isolation():
    n = await _create(title="첫 메모", content="본문")
    r = await _req(ALICE, "GET")
    assert [x["id"] for x in r.json()["notes"]] == [n["id"]]
    assert (await _req(BOB, "GET")).json()["notes"] == []
    assert (await _req(BOB, "GET", f"/{n['id']}")).status_code == 404
    assert (await _req(BOB, "PATCH", f"/{n['id']}", json={"title": "x"})).status_code == 404
    assert (await _req(BOB, "DELETE", f"/{n['id']}")).status_code == 404
    r = await _req(ALICE, "PATCH", f"/{n['id']}", json={"content": "수정"})
    assert r.status_code == 200 and r.json()["content"] == "수정" and r.json()["title"] == "첫 메모"
    assert (await _req(ALICE, "DELETE", f"/{n['id']}")).json() == {"ok": True}
    assert (await _req(ALICE, "GET", f"/{n['id']}")).status_code == 404


# ── 활성 검사: 워커 메모리가 아니라 DB 를 따른다 ──

async def test_module_check_follows_db_not_worker_memory(monkeypatch):
    # 이 워커 메모리에는 꺼짐이 남아 있어도 DB 가 켜짐이면 통과한다(다시 켠 직후의 드리프트)
    monkeypatch.setitem(registry._module_states, "notes", False)
    await _set_module(True)
    assert (await _req(ALICE, "GET")).status_code == 200
    # DB 가 꺼짐이면 메모리가 켜짐이어도 막는다
    monkeypatch.setitem(registry._module_states, "notes", True)
    await _set_module(False)
    r = await _req(ALICE, "GET")
    assert r.status_code == 403
    r = await _req(ALICE, "POST", json={"title": "x"})
    assert r.status_code == 403


def test_router_does_not_call_is_module_enabled_directly():
    src = (BACKEND / "router.py").read_text(encoding="utf-8")
    assert "is_module_enabled(" not in src and "import is_module_enabled" not in src
    assert src.count("@require_module(MODULE_ID)") == 5


# ── 입력 검증: 길이·NUL·서로게이트가 500 이 아니라 422 ──

async def test_title_and_content_length_limits():
    r = await _req(ALICE, "POST", json={"title": "가" * 256})
    assert r.status_code == 422
    r = await _req(ALICE, "POST", json={"title": "가" * 255})
    assert r.status_code == 200
    r = await _req(ALICE, "POST", json={"content": "x" * (nr.CONTENT_MAX + 1)})
    assert r.status_code == 422
    n = await _create()
    r = await _req(ALICE, "PATCH", f"/{n['id']}", json={"title": "a" * 256})
    assert r.status_code == 422


async def test_nul_removed_and_lone_surrogate_rejected():
    n = await _create(title="a\x00b", content="c\x00d")
    assert n["title"] == "ab" and n["content"] == "cd"
    raw = '{"title": "x", "content": "bad \\ud800 text"}'
    r = await _req(ALICE, "POST", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422
    raw = '{"title": "\\udfff"}'
    r = await _req(ALICE, "PATCH", f"/{n['id']}", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 422
    # 정상 서로게이트 쌍(이모지)은 통과한다
    raw = '{"title": "\\ud83d\\ude00"}'
    r = await _req(ALICE, "PATCH", f"/{n['id']}", content=raw, headers={"content-type": "application/json"})
    assert r.status_code == 200 and r.json()["title"] == "\U0001F600"


async def test_note_count_cap(monkeypatch):
    monkeypatch.setattr(nr, "MAX_NOTES_PER_USER", 2)
    await _create()
    await _create()
    r = await _req(ALICE, "POST", json={"title": "3"})
    assert r.status_code == 409
    assert (await _req(BOB, "POST", json={"title": "b"})).status_code == 200   # 사용자별 상한


# ── 낙관적 잠금 ──

async def test_stale_base_updated_at_returns_409_with_current():
    n = await _create(title="원본", content="원본 본문")
    base = n["updated_at"]
    # 탭1: 기준값을 맞춰 저장
    r1 = await _req(ALICE, "PATCH", f"/{n['id']}", json={"content": "탭1 본문", "base_updated_at": base})
    assert r1.status_code == 200
    # 탭2: 옛 기준값으로 저장 → 409, 최신본 동봉, 덮어쓰지 않음
    r2 = await _req(ALICE, "PATCH", f"/{n['id']}", json={"title": "탭2 제목", "content": "원본 본문", "base_updated_at": base})
    assert r2.status_code == 409
    assert r2.json()["detail"]["current"]["content"] == "탭1 본문"
    cur = (await _req(ALICE, "GET", f"/{n['id']}")).json()
    assert cur["content"] == "탭1 본문" and cur["title"] == "원본"
    # 새 기준값으로는 저장된다
    r3 = await _req(ALICE, "PATCH", f"/{n['id']}", json={"title": "탭2 제목", "base_updated_at": cur["updated_at"]})
    assert r3.status_code == 200 and r3.json()["content"] == "탭1 본문"
    # 기준값 형식 오류는 422, 기준값 없이 보내면 예전처럼 덮어쓴다(하위 호환)
    assert (await _req(ALICE, "PATCH", f"/{n['id']}", json={"title": "x", "base_updated_at": "nope"})).status_code == 422
    assert (await _req(ALICE, "PATCH", f"/{n['id']}", json={"title": "y"})).status_code == 200


async def test_write_between_check_and_update_returns_409(monkeypatch):
    """기준값 확인을 통과한 직후 다른 요청이 먼저 써도, 조건부 UPDATE 가 0행이 되어 409 를 낸다."""
    n = await _create(title="원본", content="원본 본문")
    base = n["updated_at"]
    orig = nr._get_own

    async def _get_own_then_concurrent_write(db, note_id, user):
        note = await orig(db, note_id, user)
        # 확인과 쓰기 사이에 다른 요청이 저장을 마친 상황을 만든다
        from datetime import datetime, timezone
        async with async_session() as other:
            row = (await other.execute(select(Note).where(Note.id == note_id))).scalar_one()
            row.content = "동시 저장 본문"
            row.updated_at = datetime.now(timezone.utc)
            await other.commit()
        return note

    monkeypatch.setattr(nr, "_get_own", _get_own_then_concurrent_write)
    r = await _req(ALICE, "PATCH", f"/{n['id']}", json={"content": "늦은 저장", "base_updated_at": base})
    assert r.status_code == 409, r.text
    assert r.json()["detail"]["current"]["content"] == "동시 저장 본문"
    monkeypatch.setattr(nr, "_get_own", orig)
    cur = (await _req(ALICE, "GET", f"/{n['id']}")).json()
    assert cur["content"] == "동시 저장 본문"


def test_create_serialized_per_user_on_postgresql():
    # SQLite 시험 환경에서는 실제 경쟁을 재현하지 못한다 — PostgreSQL 경로의 직렬화 문이 있는지만 확인한다
    src = (BACKEND / "router.py").read_text(encoding="utf-8")
    assert "pg_advisory_xact_lock(:k, hashtext(:uid))" in src


# ── 계정 삭제 훅 ──

async def test_user_delete_hooks_count_and_purge():
    await _create(ALICE)
    await _create(ALICE)
    await _create(BOB)
    async with async_session() as s:
        assert await nr.user_data_count(s, ALICE.id) == {"plugin_notes.user_id": 2}
        await nr.on_user_delete(s, ALICE.id)
        await s.commit()
    async with async_session() as s:
        rows = (await s.execute(select(Note.user_id))).scalars().all()
    assert rows == [BOB.id]


async def test_user_delete_hook_does_not_commit():
    await _create(ALICE)
    async with async_session() as s:
        await nr.on_user_delete(s, ALICE.id)
        await s.rollback()  # 코어 삭제 트랜잭션이 되돌아가면 메모도 남아야 한다
    async with async_session() as s:
        assert await nr.user_data_count(s, ALICE.id) == {"plugin_notes.user_id": 1}


# ── 표 생성 ──

async def test_ensure_table_concurrent_calls(monkeypatch):
    monkeypatch.setattr(nr, "_table_created", False)
    await asyncio.gather(*(nr._ensure_table() for _ in range(8)))
    assert nr._table_created is True
    assert "pg_advisory_xact_lock" in (BACKEND / "router.py").read_text(encoding="utf-8")


async def test_on_startup_hook_creates_table(monkeypatch):
    monkeypatch.setattr(nr, "_table_created", False)
    await nr.on_startup(None)
    assert nr._table_created is True
