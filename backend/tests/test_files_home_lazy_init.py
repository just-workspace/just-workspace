"""개인 폴더의 최초 생성 — 파일 화면을 열지 않은 신규 계정의 첫 문서 생성.

1.0.0 에서는 개인 폴더(users/<id>)를 파일 화면의 목록 조회가 생성하였다. 대시보드의 문서 생성 단추가
먼저 호출되면 `/api/wopi/new` 가 폴더 부재로 404 를 반환하였다. 경로 해석 단계에서 생성을 보장한다.
"""

import os
import sys
import types
from pathlib import Path

import pytest

if os.name == "nt" and "resource" not in sys.modules:
    sys.modules["resource"] = types.ModuleType("resource")

from app.db.models import User  # noqa: E402
from app.files import router as fr  # noqa: E402
from app.files import service as fs  # noqa: E402
from app.wopi import share as wshare  # noqa: E402


@pytest.fixture()
def storage(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(fr.settings, "storage_root", str(tmp_path))
    monkeypatch.setattr(fs, "STORAGE_ROOT", tmp_path)
    fs._dir_cache.clear()
    return tmp_path


def _user(uid: str = "newbie"):
    return User(id=uid, username=uid, email=f"{uid}@x", password_hash="x", display_name=uid)


def test_resolve_my_creates_home(storage):
    assert not (storage / "users" / "newbie").exists()
    real = fs.resolve_path("my", _user())
    assert real.is_dir()
    assert real == (storage / "users" / "newbie").resolve()


def test_resolve_my_subpath_creates_only_home(storage):
    real = fs.resolve_path("my/문서/보고서.docx", _user())
    assert (storage / "users" / "newbie").is_dir()
    assert not real.parent.exists()      # 하위 경로는 생성하지 않는다


def test_resolve_my_traversal_still_rejected(storage):
    with pytest.raises(fs.PathSecurityError):
        fs.resolve_path("my/../other", _user())


@pytest.mark.asyncio
async def test_new_document_without_opening_files_page(storage):
    new = getattr(wshare.new_office_file, "__wrapped__", wshare.new_office_file)
    r = await new(wshare.NewOfficeRequest(dir="my", kind="doc"), user=_user())
    assert r.path == "my/제목 없는 문서.docx"
    assert (storage / "users" / "newbie" / "제목 없는 문서.docx").is_file()


@pytest.mark.asyncio
async def test_new_document_missing_subfolder_still_404(storage):
    from fastapi import HTTPException

    new = getattr(wshare.new_office_file, "__wrapped__", wshare.new_office_file)
    with pytest.raises(HTTPException) as ei:
        await new(wshare.NewOfficeRequest(dir="my/없는폴더", kind="sheet"), user=_user())
    assert ei.value.status_code == 404
