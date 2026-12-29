"""승인 대기 중이며 복구 이메일을 인증하지 않은 사용자의 로그인 안내. 상태는 비밀번호가 맞는 경우에만 표시한다."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest
from sqlalchemy import delete

from tests.duo_fakes import duo_env, make_user, web  # noqa: F401 — duo_env 는 fixture
from tests.test_duo_mfa import PW, _login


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


async def test_pending_unverified_is_told_to_verify_first(client, duo_env):
    u = await _pending(recovery_email="applicant88@example.net")
    r = await _login(client, u)
    assert r.status_code == 403 and r.json()["code"] == "email_unverified"
    assert "ap*********@example.net" in r.json()["detail"] and "applicant88" not in r.text
    assert "승인" in r.json()["detail"]
    assert "ws_session" not in client.cookies
    # 인증을 마치면 승인 대기를 안내한다
    v = await _pending(email_verified=True)
    r = await _login(client, v)
    assert r.status_code == 403 and "code" not in r.json() and "승인" in r.json()["detail"]


async def test_state_is_never_shown_without_the_password(client, duo_env):
    """비밀번호가 틀리면 계정의 상태와 관계없이 존재하지 않는 계정과 같은 응답을 반환한다."""
    def answer(r):
        return r.status_code, r.json()
    unknown = answer(await client.post("/api/auth/login", json={"username": "nobody-here", "password": "x"}, headers=web()))
    assert unknown[0] == 401
    for u in (await _pending(), await _pending(email_verified=True), await _pending(suspended_at=datetime.now(timezone.utc))):
        r = await client.post("/api/auth/login", json={"username": u.username, "password": PW + "x"}, headers=web())
        assert answer(r) == unknown


async def test_suspended_users_keep_the_inactive_notice(client, duo_env):
    now = datetime.now(timezone.utc)
    for u in (await _pending(suspended_at=now), await _pending(last_login_at=now), await _pending(recovery_email=None)):
        r = await _login(client, u)
        assert r.status_code == 403 and "code" not in r.json()


@pytest.mark.parametrize("addr,masked", [
    ("applicant@example.net", "ap*******@example.net"), ("ab@example.net", "a***@example.net"),
    ("a@example.net", "a***@example.net"), ("bad", ""), (None, ""),
])
def test_mask_email(addr, masked):
    from app.auth.router import mask_email

    assert mask_email(addr) == masked


async def test_registration_reply_shows_the_masked_address(client, duo_env, monkeypatch):
    from app.auth import router as auth_router
    from app.db.models import User
    from app.db.session import async_session

    async def nothing(*_a, **_k):
        return None
    monkeypatch.setattr(auth_router, "_send_verify_email", nothing)
    monkeypatch.setattr(auth_router, "_send_admin_registration_notify", nothing)
    r = await client.post("/api/auth/register", headers=web(), json={
        "username": "newcomer7", "password": "Correct-Horse-9", "display_name": "신청자", "recovery_email": "newcomer@example.net"})
    try:
        assert r.status_code == 201, r.text
        assert "ne******@example.net" in r.json()["message"] and "newcomer@" not in r.text
    finally:
        async with async_session() as db:
            await db.execute(delete(User).where(User.username == "newcomer7"))
            await db.commit()
