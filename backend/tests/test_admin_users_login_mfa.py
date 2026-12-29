"""관리 사용자 표의 "로그인 방식"·"2단계 인증" 열(app/admin/user_login_info.py) — 라우터 함수를 직접 호출한다(SQLite)."""

import json
from datetime import datetime, timezone

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.admin import router as admin_router
from app.auth import duo, external_idp, security_policy
from app.db.models import Base, ExternalIdentity, SystemSetting, User
from app.groups.models import Group, GroupMember
from app.setup import config_store

TABLES = [User.__table__, Group.__table__, GroupMember.__table__, SystemSetting.__table__, ExternalIdentity.__table__]


@pytest.fixture()
async def db():
    security_policy.invalidate_cache()
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(c, tables=TABLES))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        s.add(User(id="admin", username="admin", email="a@x", password_hash="x", is_admin=True,
                   last_login_at=datetime(2026, 12, 1, tzinfo=timezone.utc)))
        s.add(User(id="otp", username="otp", email="o@x", password_hash="x", totp_secret="JBSWY3DPEHPK3PXP"))
        s.add(User(id="dir", username="dir", email="d@x", auth_source="ldap"))
        s.add(User(id="sso", username="sso", email="s@x", auth_source="oidc"))
        s.add(User(id="both", username="both", email="b@x", password_hash="x"))
        for uid, pid in (("sso", "corp"), ("both", "corp"), ("both", "old")):
            s.add(ExternalIdentity(user_id=uid, provider_id=pid, subject=f"{uid}-{pid}"))
        s.add(Group(id="pilot", name="pilot"))
        s.add(GroupMember(group_id="pilot", user_id="dir"))
        await _providers(s, [{"id": "corp", "name": "Corp ID", "enabled": True}, {"id": "old", "name": "Old IdP"}])
        await config_store.set(s, "auth.ldap.enabled", "true")
        await s.commit()
        yield s
    await engine.dispose()
    security_policy.invalidate_cache()


async def _providers(db, items):
    await config_store.set(db, external_idp.KEY, json.dumps(items))


async def _rows(db, **kw):
    out = await admin_router.list_users(admin=await db.get(User, "admin"), db=db, **kw)
    return {r["id"]: r for r in (out["users"] if isinstance(out, dict) else out)}


async def _duo(db, **extra):
    await duo.set_config(db, {"client_id": "D" * 20, "client_secret": "s" * 40, "api_host": "api-abc12345.duosecurity.com",
                              "enabled": True, **extra})
    await db.commit()


@pytest.mark.asyncio
async def test_login_methods(db):
    rows = await _rows(db)
    corp = {"kind": "idp", "name": "Corp ID"}
    assert rows["admin"]["login_methods"] == [{"kind": "local"}]
    assert rows["dir"]["login_methods"] == [{"kind": "ldap"}]
    assert rows["sso"]["login_methods"] == [corp]
    # 꺼진 IdP 는 연결되어 있어도 사용할 수 없다
    assert rows["both"]["login_methods"] == [{"kind": "local"}, corp, {"kind": "idp", "name": "Old IdP", "disabled": True}]
    # 페이지를 지정한 응답에도 포함된다
    assert all("login_methods" in r and "mfa" in r for r in (await _rows(db, page=1, size=10)).values())


@pytest.mark.asyncio
async def test_blocked_password_login_is_marked(db):
    await config_store.set(db, external_idp.LOCAL_LOGIN_KEY, "true")
    await _duo(db, enabled=False, break_glass=["admin"])
    rows = await _rows(db)
    assert rows["admin"]["login_methods"] == [{"kind": "local"}]        # 비상 계정
    assert rows["otp"]["login_methods"] == [{"kind": "local", "disabled": True}]
    assert rows["dir"]["login_methods"] == [{"kind": "ldap"}]           # LDAP 비밀번호는 차단 대상이 아니다
    # IdP 별 차단은 그 IdP 에 연결된 계정에만 적용된다
    await config_store.set(db, external_idp.LOCAL_LOGIN_KEY, "false")
    await _providers(db, [{"id": "corp", "name": "Corp ID", "enabled": True, "block_local_password": True}])
    rows = await _rows(db)
    assert rows["both"]["login_methods"][0] == {"kind": "local", "disabled": True}
    assert rows["otp"]["login_methods"] == [{"kind": "local"}]
    # 삭제된 IdP 는 식별자로 표시한다
    assert rows["both"]["login_methods"][-1] == {"kind": "idp", "name": "old", "disabled": True}


@pytest.mark.asyncio
async def test_mfa_without_duo(db):
    rows = await _rows(db)
    assert (rows["otp"]["mfa"], rows["otp"]["mfa_methods"]) == ("totp", ["totp"])
    assert (rows["admin"]["mfa"], rows["admin"]["mfa_methods"]) == ("none", [])


@pytest.mark.asyncio
async def test_mfa_duo_required_except_break_glass(db):
    await _duo(db, mode="required", break_glass=["admin"])
    rows = await _rows(db)
    assert rows["otp"]["mfa_methods"] == ["duo"] and rows["dir"]["mfa"] == "duo"
    assert rows["admin"]["mfa"] == "none"


@pytest.mark.asyncio
async def test_mfa_duo_optional_follows_scope_preference_and_policy(db):
    await _duo(db, mode="optional", scope="groups", groups=["pilot"])
    rows = await _rows(db)
    # 선택 정책에서는 OTP 앱·본인 선택·필수 정책 중 하나가 있어야 요구한다
    assert rows["dir"]["mfa"] == "none" and rows["otp"]["mfa_methods"] == ["totp"]
    (await db.get(User, "dir")).mfa_method = "duo"
    await _duo(db, scope="all")
    rows = await _rows(db)
    assert rows["dir"]["mfa"] == "duo"
    assert rows["otp"]["mfa_methods"] == ["totp", "duo"] and rows["otp"]["mfa"] == "totp"
    (await db.get(User, "otp")).mfa_method = "duo"
    await db.commit()
    assert (await _rows(db))["otp"]["mfa"] == "duo"


@pytest.mark.asyncio
async def test_list_is_returned_even_if_the_summary_fails(db, monkeypatch):
    async def broken(*_a):
        raise RuntimeError("boom")

    monkeypatch.setattr(external_idp, "list_providers", broken)
    rows = await _rows(db)
    assert len(rows) == 5 and "login_methods" not in rows["admin"]
