"""외부 IdP 와 SSO 앱 등록부 — 실제 PostgreSQL 이 있어야 검증할 수 있는 동시 처리. `JW_TEST_PG_URL` 이 있을 때만 실행된다."""

import asyncio

import pytest
from sqlalchemy import func, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import async_sessionmaker

from app.auth import external_idp as idp
from app.auth import sso_apps
from app.db import migrate as mg
from app.db.models import ExternalIdentity, SsoApp, User
from tests.test_schema_migrate_pg import PG_URL, eng, pg_url, quiet  # noqa: F401

pytestmark = pytest.mark.skipif(not PG_URL, reason="JW_TEST_PG_URL 이 없다(실제 PostgreSQL 전용)")


@pytest.fixture()
async def make_session(eng):  # noqa: F811
    await mg.migrate(eng, log=quiet)
    return async_sessionmaker(eng, expire_on_commit=False)


async def test_simultaneous_template_clicks_register_one_app(make_session):
    async def click() -> str:
        async with make_session() as db:
            try:
                app, _ = await sso_apps.create_app(db, {"template": "tailscale"}, "admin")
                await asyncio.sleep(0.05)
                await db.commit()
                return app.id
            except sso_apps.Duplicate:
                return "duplicate"

    got = await asyncio.gather(*(click() for _ in range(5)))
    assert sorted(g == "duplicate" for g in got) == [False, True, True, True, True]
    async with make_session() as db:
        assert (await db.execute(select(func.count()).select_from(SsoApp))).scalar_one() == 1
        # ws-sso 의 조회(sso/app/identity.py get_saml_registry)
        await db.execute(text("SELECT entity_id, name, enabled, config, allowed_groups FROM sso_apps WHERE protocol = 'saml' ORDER BY entity_id"))


async def test_simultaneous_first_logins_create_one_account(make_session, monkeypatch):
    p = idp._normalize({"id": "corp", "jit": True})
    s = idp.summarize(p, {"sub": "s1", "preferred_username": "kim"})

    async def login() -> str:
        async with make_session() as db:
            for _ in range(2):      # idp_router._finish_login 과 같은 재시도
                try:
                    user, _how = await idp.resolve_user(db, p, s)
                    await asyncio.sleep(0.05)
                    await db.commit()
                    return user.id
                except IntegrityError:
                    await db.rollback()
        raise AssertionError("계정을 결정하지 못했다")

    assert len(set(await asyncio.gather(*(login() for _ in range(4))))) == 1
    async with make_session() as db:
        for model in (User, ExternalIdentity):
            assert (await db.execute(select(func.count()).select_from(model))).scalar_one() == 1
