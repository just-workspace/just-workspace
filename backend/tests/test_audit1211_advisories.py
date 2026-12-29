"""업데이트 후 조치가 필요한 구성의 판정(app/advisories.py)."""
from __future__ import annotations

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app import advisories as adv
from app.db.models import Notification, SystemSetting, User

BASE = dict(host="mailserver", user="it@example.com", from_addr="Workspace <noreply@example.com>",
            smtp_user="noreply@example.com", domain="example.com", builtin=True, env={})


def test_sender_login_without_permission_is_reported():
    found = adv.mail_sender_problem(**BASE)
    assert found["key"] == "mail_sender_login"
    assert found["vars"] == {"login": "it@example.com", "from": "noreply@example.com",
                             "logins": "noreply@example.com,it@example.com"}
    assert "MAIL_SYSTEM_LOGINS=noreply@example.com,it@example.com" in adv.describe(found)[1]


@pytest.mark.parametrize("change", [
    {"user": "noreply@example.com"},                                          # 기본 구성
    {"user": "NoReply@Example.com"},
    {"from_addr": "IT <it@example.com>"},                                     # 본인 주소
    {"from_addr": "it+notice@example.com"},                                   # 태그 주소
    {"env": {"MAIL_SYSTEM_LOGINS": "noreply@example.com, IT@example.com"}},
    {"env": {"MAIL_SENDER_LOGIN_CHECK": "off"}},
    {"host": "smtp.provider.test"},                                           # 외부 발신 서버
    {"builtin": False},
    {"user": ""},
])
def test_allowed_configurations_are_not_reported(change):
    assert adv.mail_sender_problem(**{**BASE, **change}) is None


def test_explicit_list_replaces_the_default():
    """MAIL_SYSTEM_LOGINS 를 지정하면 SMTP_USER 가 자동으로 포함되지 않는다(user-patches.sh 와 동일)."""
    found = adv.mail_sender_problem(**{**BASE, "user": "noreply@example.com", "from_addr": "ws@example.com",
                                       "env": {"MAIL_SYSTEM_LOGINS": "other@example.com"}})
    assert found is not None


@pytest.fixture()
async def configured(db_session, monkeypatch):
    from app import zones
    from app.git import gitea

    async def missing(force=False):
        return ["read:admin"]

    monkeypatch.setattr(gitea, "missing_admin_scopes", missing)
    monkeypatch.setattr(zones, "zone_installed", lambda z: True)
    monkeypatch.setattr("app.config.get_settings", lambda: SimpleNamespace(
        smtp_user="noreply@example.com", smtp_host="mailserver", smtp_port=587, smtp_password="x", smtp_from="noreply@example.com",
        domain="example.com", gitea_token="t"))
    monkeypatch.setattr("app.admin.settings.get_settings", lambda: SimpleNamespace(
        smtp_user="noreply@example.com", smtp_host="mailserver", smtp_port=587, smtp_password="x", smtp_from="noreply@example.com",
        feature_builtin_mailserver=True))
    monkeypatch.delenv("MAIL_SYSTEM_LOGINS", raising=False)
    monkeypatch.delenv("MAIL_SENDER_LOGIN_CHECK", raising=False)
    db_session.add_all([SystemSetting(key="smtp.user", value="it@example.com"),
                        User(id="adm", username="adm", email="a@x", password_hash="x", is_admin=True, is_active=True),
                        User(id="usr", username="usr", email="u@x", password_hash="x", is_active=True)])
    await db_session.commit()
    return db_session


async def test_collect_reads_the_saved_settings(configured):
    assert [i["key"] for i in await adv.collect(configured)] == ["mail_sender_login", "gitea_token_scopes"]


async def test_admins_are_notified_once_per_version(configured):
    assert await adv.notify_once(configured, "1.2.0") == 2
    assert await adv.notify_once(configured, "1.2.0") == 0
    rows = (await configured.execute(select(Notification))).scalars().all()
    assert len(rows) == 2 and {r.user_id for r in rows} == {"adm"}
    assert {r.link for r in rows} == {"/admin/mail", "/admin/users"}
    assert await adv.notify_once(configured, "1.3.0") == 2


async def test_unreachable_git_server_is_not_reported(configured, monkeypatch):
    from app.git import gitea

    async def unknown(force=False):
        return None

    monkeypatch.setattr(gitea, "missing_admin_scopes", unknown)
    assert [i["key"] for i in await adv.collect(configured)] == ["mail_sender_login"]
    assert json.dumps(await adv.collect(configured))
