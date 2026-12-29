"""기기 등록 시 저장한 리프레시 토큰 해시로, 기기 해지가 해당 기기의 토큰(회전 사슬)만 폐기한다."""

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.auth import devices_router as dr
from app.auth import oauth_store as os_
from app.db.models import OAuthRefreshToken, User, UserDevice


async def _user(db, uid):
    u = User(id=uid, username=uid, email=f"{uid}@x.io", password_hash="x")
    db.add(u)
    await db.commit()
    return u


async def _live(db, token):
    row = (await db.execute(select(OAuthRefreshToken).where(
        OAuthRefreshToken.token_hash == os_.hash_refresh_token(token)))).scalar_one()
    return row.revoked_at is None


@pytest.mark.asyncio
async def test_revoke_device_cuts_only_its_rotated_chain(db_session):
    db = db_session
    me = await _user(db, "me")
    other = await _user(db, "other")
    laptop_t1 = await os_.issue_refresh_token(db, user_id="me", client_id="desktop-app", scope="openid", resource=None)
    desk_t = await os_.issue_refresh_token(db, user_id="me", client_id="desktop-app", scope="openid", resource=None)
    theirs = await os_.issue_refresh_token(db, user_id="other", client_id="desktop-app", scope="openid", resource=None)
    await db.commit()

    laptop = await dr.register_device(None, dr.DeviceRegister(
        name="노트북", platform="win32", refresh_token_hash=os_.hash_refresh_token(laptop_t1)), user=me, db=db)
    await dr.register_device(None, dr.DeviceRegister(
        name="데스크톱", platform="win32", refresh_token_hash=os_.hash_refresh_token(desk_t)), user=me, db=db)
    # 다른 사용자의 토큰 해시는 연결되지 않는다
    stolen = await dr.register_device(None, dr.DeviceRegister(
        name="수상한", platform="linux", refresh_token_hash=os_.hash_refresh_token(theirs)), user=me, db=db)
    assert (await db.get(UserDevice, stolen.id)).refresh_token_hash is None

    # 노트북 앱이 한 번 갱신(회전)했다
    row = await os_.rotate_refresh_token(db, laptop_t1)
    laptop_t2 = await os_.issue_refresh_token(db, user_id="me", client_id="desktop-app", scope="openid",
                                              resource=None, rotated_from=row.token_hash)
    await db.commit()

    res = await dr.revoke_device(laptop.id, user=me, db=db)
    assert res["tokens_revoked"] == 1
    assert not await _live(db, laptop_t2)        # 현재 사용하는 후속 토큰까지 폐기된다
    assert await _live(db, desk_t)                # 다른 기기는 유지된다
    assert await _live(db, theirs)
    # 다른 사용자의 기기는 해지할 수 없다
    with pytest.raises(HTTPException):
        await dr.revoke_device(laptop.id, user=other, db=db)


def test_register_rejects_non_hash():
    with pytest.raises(ValueError):
        dr.DeviceRegister(name="x", refresh_token_hash="not-a-hash")


@pytest.mark.asyncio
async def test_register_from_056_without_hash(db_session):
    """0.5.6 은 해시를 전송하지 않는다 — 등록은 동작하고, 새 앱으로 다시 등록하면 연결된다."""
    db = db_session
    me = await _user(db, "me")
    tok = await os_.issue_refresh_token(db, user_id="me", client_id="desktop-app", scope="openid", resource=None)
    await db.commit()
    old = await dr.register_device(None, dr.DeviceRegister(name="PC", platform="win32", app_version="0.5.6"), user=me, db=db)
    assert (await db.get(UserDevice, old.id)).refresh_token_hash is None
    new = await dr.register_device(None, dr.DeviceRegister(
        name="PC", platform="win32", app_version="0.5.12", refresh_token_hash=os_.hash_refresh_token(tok)), user=me, db=db)
    assert new.id == old.id
    assert (await dr.revoke_device(new.id, user=me, db=db))["tokens_revoked"] == 1
    assert not await _live(db, tok)
