"""데스크톱 일괄 배포 MSI 내려받기(/api/apps/desktop-msi)·관리 산출물 목록."""
from __future__ import annotations

from pathlib import Path

from app.config import get_settings


async def test_desktop_msi_download(client):
    p = Path(get_settings().storage_root) / "apps" / "workspace-desktop.msi"
    p.unlink(missing_ok=True)
    assert (await client.get("/api/apps/desktop-msi")).status_code == 404
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"MSI")
    try:
        r = await client.get("/api/apps/desktop-msi")
        assert r.status_code == 200 and r.content == b"MSI"
        assert "JustWorkspace.msi" in r.headers.get("content-disposition", "")
    finally:
        p.unlink(missing_ok=True)


def test_artifacts_list_includes_msi():
    from app.apps.router import _ARTIFACTS
    assert ("desktop-msi", "workspace-desktop.msi", "/api/apps/desktop-msi") in _ARTIFACTS
