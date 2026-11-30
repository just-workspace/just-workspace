"""파일 색인 순회(_scan_scope)와 폴더 용량(get_dir_size)의 os.scandir 순회 — 판정 규칙이 종전(os.walk·rglob)과 동일한지."""

import os

import pytest

from app.files import indexer, service


def _tree(root):
    (root / "a" / "b").mkdir(parents=True)
    (root / "a" / "b" / "deep.txt").write_bytes(b"12345")
    (root / "a" / "one.md").write_bytes(b"xy")
    (root / "top.txt").write_bytes(b"abc")
    (root / ".hidden").mkdir()
    (root / ".hidden" / "secret.txt").write_bytes(b"zzzz")
    (root / "node_modules").mkdir()
    (root / "node_modules" / "pkg.js").write_bytes(b"1")
    (root / ".dotfile").write_bytes(b"1")


def test_scan_scope_lists_same_entries_and_skips_hidden_and_skip_dirs(tmp_path):
    _tree(tmp_path)
    rows, alive = indexer._scan_scope(tmp_path, "u1", {})
    assert alive == {"a", "a/b", "a/b/deep.txt", "a/one.md", "top.txt"}
    by_rel = {r["rel_path"]: r for r in rows}
    assert set(by_rel) == alive
    assert by_rel["a/b"]["is_dir"] is True and by_rel["a/b"]["size"] == 0 and by_rel["a/b"]["parent_dir"] == "a"
    deep = by_rel["a/b/deep.txt"]
    assert deep["size"] == 5 and deep["ext"] == "txt" and deep["parent_dir"] == "a/b" and deep["name"] == "deep.txt"
    assert deep["_path"] == tmp_path / "a" / "b" / "deep.txt"
    st = os.stat(tmp_path / "a" / "b" / "deep.txt")
    assert deep["stamp"] == indexer._stamp(st.st_size, st.st_mtime)


def test_scan_scope_skips_unchanged_stamps(tmp_path):
    _tree(tmp_path)
    rows, _ = indexer._scan_scope(tmp_path, "u1", {})
    known = {r["rel_path"]: r["stamp"] for r in rows}
    rows2, alive2 = indexer._scan_scope(tmp_path, "u1", known)
    assert rows2 == [] and alive2 == set(known)


def test_scan_scope_does_not_descend_into_linked_directories(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "x.txt").write_bytes(b"1")
    try:
        os.symlink(outside, root / "link", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("심볼릭 링크를 생성할 수 없는 환경")
    _, alive = indexer._scan_scope(root, "u1", {})
    assert alive == {"link"}


def test_get_dir_size_counts_files_only_once(tmp_path):
    _tree(tmp_path)
    service._size_cache.clear()
    expected = sum(f.stat().st_size for f in tmp_path.rglob("*") if f.is_file())
    assert service.get_dir_size(tmp_path) == expected == 5 + 2 + 3 + 4 + 1 + 1
    assert service.get_dir_size(tmp_path / "missing") == 0
