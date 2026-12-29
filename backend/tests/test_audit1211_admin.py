"""감사 1211 — 접속 기록 보관 기간(#60), 최근 로그인(#62), 관리 작업의 감사 기록 누락(#63) 재발 방지 테스트."""
from __future__ import annotations

import hashlib
import io
import json
import uuid
import zipfile
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select

from app.db.models import AccessLog, AuditLog, SystemSetting, User
from app.db.session import async_session
from tests.test_audit1211_module_gate import H, _login, clean, make_user  # noqa: F401


@pytest.fixture()
async def admin(client, clean):
    async with async_session() as s:
        await s.execute(delete(AuditLog))
        await s.execute(delete(AccessLog))
        await s.execute(delete(SystemSetting).where(SystemSetting.key == "logs.access_retention_days"))
        await s.commit()
    u = await make_user(is_admin=True)
    await _login(client, u)
    return u


async def _audit(action: str):
    async with async_session() as s:
        return (await s.execute(select(AuditLog).where(AuditLog.action == action)
                                .order_by(AuditLog.created_at))).scalars().all()


def _access(user_id, days_ago, ip="198.51.100.9", path="/api/auth/login"):
    return AccessLog(id=str(uuid.uuid4()), ip_address=ip, method="POST", path=path, status_code=200,
                     response_time_ms=1, user_id=user_id,
                     created_at=datetime.now(timezone.utc) - timedelta(days=days_ago))


# ── #60 보관 기간 ──


@pytest.mark.asyncio
async def test_access_logs_are_kept_one_year_by_default(admin, monkeypatch):
    from app.middleware import access_log as al

    monkeypatch.setattr(al, "_CLEANUP_BATCH", 2)     # 묶음 경계 확인
    async with async_session() as s:
        recent = _access(None, 100)                  # 이전(90일 고정)에는 삭제되던 행
        s.add_all([recent, *[_access(None, 400 + i) for i in range(5)]])
        await s.commit()
        assert await al.cleanup_once(s) == 5
        assert (await s.execute(select(AccessLog.id))).scalars().all() == [recent.id]
        # 2년으로 변경하면 400일 전 행도 유지한다
        s.add(SystemSetting(key=al.RETENTION_KEY, value="730"))
        s.add(_access(None, 400))
        await s.commit()
        assert await al.cleanup_once(s) == 0


@pytest.mark.asyncio
async def test_retention_policy_api(client, admin):
    r = await client.get("/api/admin/settings/security-policy")
    assert r.json()["access_log_retention_days"] == 365
    r = await client.put("/api/admin/settings/security-policy", json={"access_log_retention_days": 90}, headers=H)
    assert r.status_code == 400
    r = await client.put("/api/admin/settings/security-policy", json={"access_log_retention_days": 730}, headers=H)
    assert r.status_code == 200 and r.json()["access_log_retention_days"] == 730
    rows = await _audit("settings.security_policy.update")
    assert json.loads(rows[-1].details) == {"access_log_retention_days": 730}


# ── #62 최근 로그인 ──


@pytest.mark.asyncio
async def test_recent_logins_use_audit_and_survive_deleted_users(client, admin):
    u = await make_user()
    now = datetime.now(timezone.utc)
    async with async_session() as s:
        s.add(AuditLog(actor_id=u.id, action="auth.login", resource_type="user", resource_id=u.id,
                       details=json.dumps({"username": u.username}), ip_address="203.0.113.7",
                       created_at=now - timedelta(minutes=1)))
        # 삭제된 사용자의 로그인 기록 — 행위자 행이 없어도 화면이 실패하지 않아야 한다
        s.add(AuditLog(actor_id="gone", action="auth.login", resource_type="user", resource_id="gone",
                       details=json.dumps({"username": "leaver"}), ip_address="203.0.113.8",
                       created_at=now - timedelta(minutes=2)))
        s.add(_access("gone-2", 3, ip="198.51.100.9"))        # auth.login 기록 이전 — 접속 기록에서 채운다
        s.add(_access(u.id, 0, ip="198.51.100.10"))           # auth.login 기록과 중복되는 구간 — 제외한다
        await s.commit()
    r = await client.get("/api/admin/analytics/recent-logins?limit=10")
    assert r.status_code == 200, r.text
    got = {(x["user_id"], x["username"], x["ip_address"]) for x in r.json()}
    assert got == {(u.id, u.username, "203.0.113.7"), ("gone", "leaver", "203.0.113.8"), ("gone-2", "", "198.51.100.9")}


# ── #63 감사 기록 ──


@pytest.mark.asyncio
async def test_module_toggle_and_mail_oauth_are_audited(client, admin):
    for v in (False, True):
        assert (await client.patch("/api/admin/modules/board", json={"enabled": v}, headers=H)).status_code == 200
    rows = await _audit("module.toggle")
    assert [(x.resource_id, json.loads(x.details)) for x in rows] == [
        ("board", {"enabled": False, "was": True}), ("board", {"enabled": True, "was": False})]
    assert all(x.actor_id == admin.id for x in rows)

    r = await client.put("/api/mail/oauth/config", json={"provider": "google", "client_id": "cid-1",
                                                       "client_secret": "top-secret-value"}, headers=H)
    assert r.status_code == 200
    d = (await _audit("settings.mail_oauth.update"))[-1].details
    assert "top-secret-value" not in d and json.loads(d)["secret_changed"] is True


@pytest.mark.asyncio
async def test_ai_settings_are_audited_without_key(client, admin):
    r = await client.put("/api/ai/governance", json={"external_allow_data": True}, headers=H)
    assert r.status_code == 200, r.text
    assert json.loads((await _audit("settings.ai.update"))[-1].details) == {"external_allow_data": True}
    r = await client.post("/api/ai/connections", headers=H, json={
        "name": "시험", "kind": "anthropic", "api_key": "sk-hidden-value", "models": [{"id": "m1"}]})
    assert r.status_code == 201, r.text
    row = (await _audit("settings.ai.update"))[-1]
    assert "sk-hidden-value" not in row.details
    assert json.loads(row.details)["api_key_changed"] is True and row.resource_id == r.json()["id"]


@pytest.mark.asyncio
async def test_plugin_install_is_recorded_before_files_change(client, admin, tmp_path, monkeypatch):
    from app.admin import audit
    from app.plugins import router as pr

    async def _noop(*a, **k):
        return False

    monkeypatch.setattr(pr, "UPLOADED_DIR", tmp_path)
    monkeypatch.setattr(pr, "_schedule_restart", _noop)
    monkeypatch.setattr(pr, "_installed_flag", _noop)
    pid = "audit-probe-with-a-rather-long-identifier"      # resource_id 열(36자)보다 긴 id
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as z:
        z.writestr("manifest.json", json.dumps({"id": pid, "name": "p", "version": "1.2.3", "route": "/p",
                                                "api_prefix": f"/api/plugins/{pid}"}))
        z.writestr("backend/router.py", "router = None\n")
    data = buf.getvalue()

    async def install():
        return await client.post("/api/admin/plugins/install", files={"file": ("p.zip", data, "application/zip")},
                                 headers=H)

    assert (await install()).status_code == 202
    row = (await _audit("plugin.install"))[-1]
    d = json.loads(row.details)
    assert d["version"] == "1.2.3" and d["sha256"] == hashlib.sha256(data).hexdigest()
    assert row.resource_id == pid[:36] and d["resource_id_full"] == pid

    assert (await client.delete(f"/api/admin/plugins/{pid}", headers=H)).status_code == 202
    assert await _audit("plugin.uninstall") and not (tmp_path / pid).exists()

    # 기록에 실패하면 설치하지 않는다
    async def _boom(*a, **k):
        raise RuntimeError("audit down")

    monkeypatch.setattr(audit, "log_action", _boom)
    assert (await install()).status_code == 500
    assert not (tmp_path / pid).exists()
