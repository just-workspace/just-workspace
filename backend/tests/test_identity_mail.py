"""가입 승인 전의 신원 확인 메일(app/admin/identity_mail.py)."""
from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from app.admin import identity_mail as im
from app.admin import settings as adm
from app.db.models import AuditLog
from tests.duo_fakes import clear_settings, duo_env, make_user, web  # noqa: F401 — duo_env 는 fixture
from tests.test_duo_mfa import _login


@pytest.fixture()
async def sent(client, duo_env, monkeypatch):
    out: list = []

    class Cfg:
        from_addr = "noreply@example.com"

    async def cfg(_db):
        return Cfg()

    monkeypatch.setattr(adm, "get_smtp_config", cfg)
    monkeypatch.setattr(adm, "send_system_email", lambda _c, msg: out.append(msg))
    yield out
    await clear_settings(("identity_mail.",))


async def _admin(client):
    a = await make_user(is_admin=True, display_name="관리자")
    client.cookies.clear()
    assert (await _login(client, a)).status_code == 200
    return a


async def _pending(**kw):
    from app.db.models import User
    from app.db.session import async_session

    u = await make_user()
    async with async_session() as db:
        row = await db.get(User, u.id)
        for k, v in {"is_active": False, "email_verified": False, "recovery_email": "applicant@example.net", **kw}.items():
            setattr(row, k, v)
        await db.commit()
        return row


async def _audits(user_id) -> list[dict]:
    from app.db.session import async_session

    async with async_session() as db:
        rows = (await db.execute(select(AuditLog).where(
            AuditLog.action == im.AUDIT_ACTION, AuditLog.resource_id == user_id))).scalars().all()
        return [json.loads(r.details) for r in rows]


def _url(u) -> str:
    return f"/api/admin/users/{u.id}/identity-mail"


async def test_sends_to_the_recovery_address_only(client, sent):
    await _admin(client)
    u = await _pending(display_name="{username}<b>홍길동</b>", created_at=datetime(2026, 12, 27, 22, 31, tzinfo=timezone.utc))
    r = await client.post(_url(u), headers=web(), json={
        "subject": "[{site}] {name} 확인\r\nBcc: other@example.org", "reply_to": "admin@example.com", "to": "other@example.org",
        "body": "{name}/{username}/{requested_at}/{admin}/{unknown}"})
    assert r.status_code == 200, r.text
    msg = sent[0]
    assert msg["To"] == "applicant@example.net" and msg["From"] == "noreply@example.com"
    assert msg["Bcc"] is None and "admin@example.com" in msg["Reply-To"]
    assert "\n" not in str(msg["Subject"]) and "\r" not in str(msg["Subject"])
    # HTML 로 해석되지 않는 text/plain 이며, 이름에 있는 치환 항목과 정의되지 않은 항목은 그대로 둔다
    assert msg.get_content_type() == "text/plain"
    assert msg.get_payload(decode=True).decode() == \
        f"{{username}}<b>홍길동</b>/{u.username}/2026-12-27 22:31 UTC/관리자/{{unknown}}"
    msg.as_bytes()                                    # 머리글을 직렬화할 수 있다
    rows = await _audits(u.id)
    assert len(rows) == 1 and rows[0]["to"] == "applicant@example.net"
    info = (await client.get(_url(u))).json()
    assert info["sent_count"] == 1 and info["last_sent_at"] and info["status"] == "pending"


async def test_admin_only(client, sent):
    u = await _pending()
    body = {"subject": "s", "body": "b"}
    assert (await client.post(_url(u), json=body, headers=web())).status_code == 401
    await _login(client, await make_user())
    for r in (await client.post(_url(u), json=body, headers=web()), await client.get(_url(u)),
              await client.put("/api/admin/identity-mail/template", json={}, headers=web())):
        assert r.status_code == 403
    assert sent == []


async def test_pending_users_with_a_single_valid_address_only(client, sent):
    await _admin(client)
    body = {"subject": "s", "body": "b"}
    now = datetime.now(timezone.utc)
    refused = [
        await make_user(recovery_email="active@example.net"),
        await _pending(suspended_at=now), await _pending(last_login_at=now),
        await _pending(recovery_email=None),
        await _pending(recovery_email="a@example.net,b@example.net"),
        await _pending(recovery_email="a@example.net\nBcc: b@example.net"),
        await _pending(recovery_email="x <a@example.net>"),
    ]
    for u in refused:
        assert (await client.post(_url(u), json=body, headers=web())).status_code == 400, u.recovery_email
    assert (await client.post("/api/admin/users/none/identity-mail", json=body, headers=web())).status_code == 404
    ok = await _pending()
    for bad in ("not-an-address", "a@example.com\r\nBcc: b@example.org", "a@example.com, b@example.org"):
        assert (await client.post(_url(ok), json={**body, "reply_to": bad}, headers=web())).status_code == 400
    assert sent == []


async def test_failure_is_reported_and_not_recorded(client, sent, monkeypatch):
    await _admin(client)
    u = await _pending()

    def down(_cfg, _msg):
        raise OSError("smtp.internal: secret detail")
    monkeypatch.setattr(adm, "send_system_email", down)
    r = await client.post(_url(u), json={"subject": "s", "body": "b"}, headers=web())
    assert r.status_code == 502 and "secret detail" not in r.text
    assert await _audits(u.id) == []


async def test_template_is_saved_and_cleared(client, sent):
    await _admin(client)
    u = await _pending()
    assert (await client.get(_url(u))).json()["template"] == {"subject": None, "body": None}
    r = await client.put("/api/admin/identity-mail/template", json={"subject": "제목", "body": "본문"}, headers=web())
    assert r.json() == {"subject": "제목", "body": "본문"}
    assert (await client.get(_url(u))).json()["template"] == {"subject": "제목", "body": "본문"}
    r = await client.put("/api/admin/identity-mail/template", json={"subject": "", "body": " "}, headers=web())
    assert r.json() == {"subject": None, "body": None}


BAD_ADDRESSES = [
    "a@x.com,b@y.com", "a@x.com;b@y.com", "a@x.com b@y.com", "kim <a@x.com>", "a@x.com\nBcc: b@y.com", "a\x00@x.com", "a@x.com\tb",
    '"a"@x.com', "a@b@x.com", "a@localhost", "a@x..com", "@x.com", "a" * 250 + "@x.com",
]


@pytest.mark.parametrize("value", BAD_ADDRESSES)
def test_registration_profile_and_recovery_accept_one_address_only(value):
    """인증·재설정 링크가 여러 사람에게 발송되지 않도록 저장하는 모든 경로에서 주소 하나만 허용한다."""
    from pydantic import ValidationError

    from app.auth.recovery_email import RecoveryEmailRequest
    from app.auth.schemas import ProfileUpdateRequest, RegisterRequest

    for make in (lambda: RegisterRequest(username="minji", password="Tr0ub4dor&3-horse", display_name="민지", recovery_email=value),
                 lambda: ProfileUpdateRequest(recovery_email=value), lambda: RecoveryEmailRequest(recovery_email=value)):
        with pytest.raises(ValidationError):
            make()


def test_ordinary_addresses_are_normalized():
    from app.auth.schemas import ProfileUpdateRequest, RegisterRequest

    for raw, want in ((" Kim.Lee+tag@Example.CO.KR ", "kim.lee+tag@example.co.kr"), ("o'brien_1@sub.example-a.com",) * 2):
        assert RegisterRequest(username="minji", password="Tr0ub4dor&3-horse", display_name="민지", recovery_email=raw).recovery_email == want
        assert ProfileUpdateRequest(recovery_email=raw).recovery_email == want
    assert ProfileUpdateRequest(display_name="x").recovery_email is None
