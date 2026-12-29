"""웹푸시 구독 주소 허용 목록 — backend 가 내부 주소로 POST 하는 SSRF 차단(2026-12-11 감사 #48)."""

import json

import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.db.models import Base, PushSubscription, SystemSetting, User
from app.push import router as pr


@pytest.mark.parametrize("url", [
    "https://fcm.googleapis.com/fcm/send/abc",
    "https://updates.push.services.mozilla.com/wpush/v2/xyz",
    "https://wns2-par02p.notify.windows.com/w/?token=1",
    "https://web.push.apple.com/QWERTY",
    "https://fcm.googleapis.com:443/fcm/send/abc",
])
def test_known_push_services_allowed(url):
    assert pr.endpoint_allowed(url)


@pytest.mark.parametrize("url", [
    "http://fcm.googleapis.com/fcm/send/abc",          # https 아님
    "https://10.0.0.5:8080/x",                         # IP·다른 포트
    "https://127.0.0.1/x",
    "https://[::1]/x",
    "http://internal-svc:3000/api",
    "https://internal-svc/api",
    "https://fcm.googleapis.com.evil.example/x",       # 접미 위장
    "https://evilfcm.googleapis.com.attacker/x",
    "https://user:pw@fcm.googleapis.com/x",            # 사용자정보
    "https://fcm.googleapis.com:8443/x",
    "https://10.0.0.5\\.fcm.googleapis.com/x",          # urllib3 는 역슬래시에서 호스트를 끝낸다
    "https://fcm.googleapis.com/x\r\nHost: internal",
    " https://fcm.googleapis.com/x",
    "",
    "not a url",
])
def test_internal_or_unknown_rejected(url):
    assert not pr.endpoint_allowed(url)


def test_extra_hosts_setting():
    assert pr._parse_extra_hosts(" push.example.org, ntfy.example.net ") == ("push.example.org", "ntfy.example.net")
    assert pr.endpoint_allowed("https://push.example.org/up/1", ("push.example.org",))
    assert not pr.endpoint_allowed("https://push.example.org/up/1")


@pytest.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(lambda c: Base.metadata.create_all(
            c, tables=[User.__table__, PushSubscription.__table__, SystemSetting.__table__]))
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add(User(id="alice", username="alice", email="alice@x", password_hash="x"))
        await s.commit()
        yield s
    await engine.dispose()


async def test_subscribe_rejects_internal_endpoint(db):
    alice = await db.get(User, "alice")
    with pytest.raises(HTTPException) as e:
        await pr.subscribe(pr.PushSubscription(endpoint="http://10.0.0.5:8080/x",
                                               keys={"p256dh": "k", "auth": "a"}), user=alice, db=db)
    assert e.value.status_code == 400
    assert (await db.execute(select(PushSubscription))).scalars().all() == []
    # 관리자가 추가한 호스트는 허용
    db.add(SystemSetting(key=pr.PUSH_EXTRA_HOSTS_KEY, value="push.example.org"))
    await db.commit()
    await pr.subscribe(pr.PushSubscription(endpoint="https://push.example.org/up/1",
                                           keys={"p256dh": "k", "auth": "a"}), user=alice, db=db)
    assert len((await db.execute(select(PushSubscription))).scalars().all()) == 1


async def test_send_skips_disallowed_stored_subscriptions(db, monkeypatch):
    """검사 이전에 저장된 내부 주소 구독에는 보내지 않는다."""
    db.add(PushSubscription(user_id="alice", endpoint="http://internal-svc:3000/x", keys_json=json.dumps({})))
    db.add(PushSubscription(user_id="alice", endpoint="https://fcm.googleapis.com/fcm/send/ok",
                            keys_json=json.dumps({})))
    await db.commit()
    factory = async_sessionmaker(db.bind, class_=AsyncSession, expire_on_commit=False)
    import app.db.session as dbs
    monkeypatch.setattr(dbs, "async_session", factory)

    async def _keys(_db):
        return "pub", "priv"
    monkeypatch.setattr(pr, "get_vapid_keys", _keys)
    called = []

    import sys
    import types
    fake = types.ModuleType("pywebpush")

    def webpush(subscription_info, **_kw):
        called.append(subscription_info["endpoint"])
    fake.webpush = webpush
    monkeypatch.setitem(sys.modules, "pywebpush", fake)
    sent = await pr.send_push("alice", "t", "b", "/", bypass_dnd=True)
    assert sent == 1
    assert called == ["https://fcm.googleapis.com/fcm/send/ok"]


async def test_extra_hosts_failure_rolls_back_savepoint_only(monkeypatch):
    """설정 조회가 실패하면 기본 목록으로 넘어가고, 저장점만 되돌린다(전체 롤백 금지)."""
    import app.admin.settings as adm

    async def boom(_db, _key):
        raise RuntimeError("select 실패")
    monkeypatch.setattr(adm, "get_setting", boom)

    class _Nested:
        async def __aenter__(self):
            return self

        async def __aexit__(self, et, ev, tb):
            _Db.nested_rolled += 1 if et else 0
            return False

    class _Db:
        rolled = 0
        nested_rolled = 0

        def begin_nested(self):
            return _Nested()

        async def rollback(self):
            _Db.rolled += 1
    db = _Db()
    assert await pr.push_extra_hosts(db) == ()
    assert _Db.nested_rolled == 1
    assert _Db.rolled == 0


async def test_extra_hosts_failure_keeps_orm_objects_loaded(monkeypatch):
    """실제 세션에서 설정 표가 없어 조회가 실패해도 같은 세션의 ORM 객체가 만료되지 않는다."""
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column

    class _B(DeclarativeBase):
        pass

    class _Row(_B):
        __tablename__ = "t_row"
        id: Mapped[int] = mapped_column(primary_key=True)
        name: Mapped[str]

    eng = create_async_engine("sqlite+aiosqlite://")
    async with eng.begin() as c:
        await c.run_sync(_B.metadata.create_all)        # system_settings 표는 만들지 않는다
    async with async_sessionmaker(eng, expire_on_commit=False)() as db:
        db.add(_Row(id=1, name="a"))
        await db.commit()
        row = await db.get(_Row, 1)
        assert await pr.push_extra_hosts(db) == ()
        assert row.name == "a"                          # 지연 로드(MissingGreenlet) 없이 읽힌다
        assert (await db.get(_Row, 1)) is row
    await eng.dispose()


def test_cli_configure_accepts_extra_hosts():
    from app.cli import _setting_allowed
    assert _setting_allowed("push.extra_hosts", "push.example.org, up.example.net")
    assert _setting_allowed("push.extra_hosts", "")
    assert not _setting_allowed("push.extra_hosts", "https://push.example.org/x")
    assert _setting_allowed("git.account_sync", "off") and not _setting_allowed("git.account_sync", "maybe")
    assert not _setting_allowed("ai.provider.api_key", "x")
