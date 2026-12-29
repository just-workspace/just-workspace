"""LDAP 로그인의 계정 연결 — 재발 방지 테스트.

- 사용자명만 같은 기존 로컬 계정(관리자·자가 가입)을 디렉터리 사용자에게 넘기지 않는다
- 이전 버전에서 연결된 LDAP 계정은 업그레이드 후에도 그대로 로그인한다
- 디렉터리의 mail 값으로 다른 사용자·사서함의 주소를 차지하지 못한다
"""

import json

import pyotp
import pytest
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

import app.backup.models  # noqa: F401 — 메타데이터에 테이블 등록
from app.admin import router as ar
from app.auth import ldap_client, security_policy
from app.auth import router as auth_router
from app.auth import sessions as sess_mod
from app.auth.deps import sign_value
from app.auth.me_security import hash_app_password
from app.auth.password import hash_password
from app.db.models import AppPassword, AuditLog, Base, McpPersonalToken, SystemSetting, User

PW = "Correct-Horse-9-battery"
NEW_PW = "Tr0ub4dor&3-horse-staple"


class _Req:
    def __init__(self, cookies=None, headers=None):
        self.headers = headers or {}
        self.cookies = cookies or {}
        self.client = None
        self.scope = {"state": {}}

        class _S:
            pass

        self.state = _S()


class _FakeRedis:
    def __init__(self):
        self.kv, self.sets = {}, {}

    async def setex(self, k, ttl, v):
        self.kv[k] = v

    async def set(self, k, v, nx=False, ex=None, xx=False, keepttl=False):
        if (nx and k in self.kv) or (xx and k not in self.kv):
            return None
        self.kv[k] = v
        return True

    async def get(self, k):
        return self.kv.get(k)

    async def getdel(self, k):
        return self.kv.pop(k, None)

    async def incr(self, k):
        self.kv[k] = int(self.kv.get(k, 0)) + 1
        return self.kv[k]

    async def ttl(self, k):
        return 600 if k in self.kv else -2

    async def expire(self, k, t):
        return True

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)
            self.sets.pop(k, None)

    async def sadd(self, k, *v):
        self.sets.setdefault(k, set()).update(v)

    async def srem(self, k, *v):
        self.sets.get(k, set()).difference_update(v)

    async def smembers(self, k):
        return set(self.sets.get(k, set()))

    async def scan_iter(self, match="*", count=None):
        prefix = match.rstrip("*")
        for k in list(self.kv) + list(self.sets):
            if k.startswith(prefix):
                yield k


@pytest.fixture()
def redis(monkeypatch):
    r = _FakeRedis()

    async def _get():
        return r

    import app.chat.redis_client as rc

    monkeypatch.setattr(rc, "get_redis", _get)
    monkeypatch.setattr(sess_mod, "get_redis", _get)
    return r


@pytest.fixture()
async def factory(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    f = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    security_policy.invalidate_cache()
    yield engine, f
    security_policy.invalidate_cache()
    await engine.dispose()


@pytest.fixture()
async def db(factory, monkeypatch):
    _, f = factory

    async def _no_mail(*a, **kw):
        return None

    monkeypatch.setattr(ar, "_send_welcome_email", _no_mail)
    monkeypatch.setattr(auth_router, "_send_verify_email", _no_mail)
    monkeypatch.setattr(auth_router, "_send_admin_registration_notify", _no_mail)
    async with f() as s:
        s.add(User(id="admin", username="boss", email="boss@x", password_hash=hash_password(PW), is_admin=True,
                   email_verified=True, is_active=True))
        s.add(User(id="kim", username="kim", email="kim@x", password_hash=hash_password(PW), email_verified=True,
                   is_active=True, recovery_email="kim@ex.com"))
        s.add(User(id="new", username="newbie", email="newbie@x", password_hash=hash_password(PW), is_active=False,
                   email_verified=True))
        await s.commit()
        yield s


async def _actions(db, action=None):
    q = select(AuditLog)
    if action:
        q = q.where(AuditLog.action == action)
    return (await db.execute(q)).scalars().all()


def _details(row):
    return json.loads(row.details) if row.details else {}


async def _setting(db, key):
    row = await db.get(SystemSetting, key)
    return row.value if row else None


async def _give_creds(db, uid):
    db.add(AppPassword(user_id=uid, name="mail app", scopes="mail,dav",
                       token_hash=hash_app_password(f"{uid}aaaabbbbccccdddd"[:16])))
    db.add(McpPersonalToken(user_id=uid, name="pat", token_hash=f"pat-{uid}"))
    await db.commit()


async def _live_creds(db, uid):
    pw = (await db.execute(select(AppPassword).where(AppPassword.user_id == uid))).scalars().all()
    pats = (await db.execute(select(McpPersonalToken).where(
        McpPersonalToken.user_id == uid, McpPersonalToken.revoked_at.is_(None)))).scalars().all()
    return len(pw), len(pats)


def _mock_conn(schema, entries):
    from ldap3 import MOCK_SYNC, Connection, Server

    server = Server("fake", get_info=schema)
    conn = Connection(server, user="cn=svc,dc=corp", password="pw", client_strategy=MOCK_SYNC)
    conn.strategy.add_entry("cn=svc,dc=corp", {"userPassword": "pw", "objectClass": "person", "sn": "svc"})
    for dn, attrs in entries.items():
        conn.strategy.add_entry(dn, attrs)
    conn.bind()
    requested = []
    orig = conn.search

    def _search(*a, **kw):
        requested.append(list(kw.get("attributes") or []))
        return orig(*a, **kw)

    conn.search = _search
    return conn, requested


# ── LDAP ────────────────────────────────────────────────────


@pytest.fixture()
def ldap(monkeypatch):
    state = {"attrs": None, "on": True}

    async def _enabled(_db):
        return state["on"]

    async def _auth(_db, username, password):
        return state["attrs"]

    monkeypatch.setattr(ldap_client, "is_enabled", _enabled)
    monkeypatch.setattr(ldap_client, "authenticate", _auth)
    return state


@pytest.mark.asyncio
async def test_ldap_does_not_take_over_local_accounts(db, ldap):
    """디렉터리에 같은 사용자명을 둔 사람이 로컬 계정(관리자·자가 가입)으로 로그인하지 못한다."""
    from app.auth.schemas import LoginRequest

    for name, uid in (("boss", "admin"), ("kim", "kim"), ("KIM", "kim")):
        ldap["attrs"] = {"dn": f"CN={name},DC=corp", "email": f"{name}@corp", "name": "Someone"}
        assert await auth_router._try_ldap_login(db, name, "dirpw") is None
        u = await db.get(User, uid)
        await db.refresh(u)
        assert u.auth_source == "local" and u.external_id is None and u.email == f"{u.username}@x"
        assert u.display_name is None
    refused = await _actions(db, "auth.ldap.link_refused")
    assert len(refused) == 3 and {_details(r)["reason"] for r in refused} == {"local_account"}
    # 로그인 API — 디렉터리 우선 순서에서도 거부된다. 로컬 비밀번호는 계속 유효하다.
    db.add(SystemSetting(key="auth.order", value="ldap,local"))
    await db.commit()
    with pytest.raises(HTTPException) as e:
        await auth_router.login_post.__wrapped__(_Req(), LoginRequest(username="boss", password="dirpw"), db)
    assert e.value.status_code == 401
    resp = await auth_router.login_post.__wrapped__(_Req(), LoginRequest(username="boss", password=PW), db)
    assert resp.status_code == 200


def _ldap_user(uid, username, dn, **kw):
    kw.setdefault("email", f"{username}@corp")
    return User(id=uid, username=username, auth_source="ldap", external_id=dn,
                is_active=True, email_verified=True, **kw)


@pytest.mark.asyncio
async def test_existing_ldap_users_are_not_locked_out_by_upgrade(db, ldap, monkeypatch):
    """이전 버전에서 연결된 LDAP 계정은 업그레이드 후에도 그대로 로그인한다."""
    absent = {"dns": set()}

    async def _absent(_db, dn):
        return any(ldap_client.same_dn(dn, x) for x in absent["dns"])

    monkeypatch.setattr(ldap_client, "dn_absent", _absent)
    db.add_all([
        _ldap_user("l1", "lee", "CN=lee,OU=A,DC=corp"),
        _ldap_user("l2", "park", None),                                     # DN 기록 이전 계정
        _ldap_user("l3", "root2", "CN=root2,DC=corp", is_admin=True, password_hash=hash_password(PW)),  # 전환된 관리자
        _ldap_user("l4", "Choi", "CN=choi,DC=corp"),                        # 대문자로 생성된 계정
    ])
    await db.commit()

    async def _login(name, dn):
        ldap["attrs"] = {"dn": dn, "email": None, "name": None}
        u = await auth_router._try_ldap_login(db, name, "pw")
        return u.id if u else None

    assert await _login("lee", "cn=lee, ou=a, dc=corp") == "l1"             # 표기 차이
    assert await _login("park", "CN=park,DC=corp") == "l2"
    assert (await db.get(User, "l2")).external_id == "CN=park,DC=corp"
    assert await _login("root2", "CN=root2,DC=corp") == "l3"
    for typed in ("Choi", "choi", "CHOI"):
        assert await _login(typed, "CN=choi,DC=corp") == "l4"

    # 조직 단위 이동 — 이전 DN 이 디렉터리에 없으면 같은 항목이 이동한 것으로 보고 DN 을 갱신한다
    assert await _login("lee", "CN=lee,OU=B,DC=corp") is None               # 이전 DN 이 남아 있음 = 다른 사람
    absent["dns"].add("CN=lee,OU=A,DC=corp")
    assert await _login("lee", "CN=lee,OU=B,DC=corp") == "l1"
    assert (await db.get(User, "l1")).external_id == "CN=lee,OU=B,DC=corp"
    # 항목 이름까지 다르면 자동으로 연결하지 않는다
    absent["dns"].add("CN=lee,OU=B,DC=corp")
    assert await _login("lee", "CN=Other Person,OU=B,DC=corp") is None
    assert _details((await _actions(db, "auth.ldap.link_refused"))[-1])["reason"] == "dn_mismatch"


@pytest.mark.asyncio
async def test_ldap_case_duplicates_keep_their_own_login(db, ldap):
    """이전 버전이 대소문자별로 만든 중복 계정 — 입력한 이름과 정확히 같은 계정으로 계속 로그인된다."""
    db.add_all([_ldap_user("a1", "Alice", "CN=alice,DC=corp"), _ldap_user("a2", "alice", "CN=alice,DC=corp")])
    await db.commit()
    ldap["attrs"] = {"dn": "CN=alice,DC=corp", "email": None, "name": None}
    assert (await auth_router._try_ldap_login(db, "Alice", "pw")).id == "a1"
    assert (await auth_router._try_ldap_login(db, "alice", "pw")).id == "a2"
    rows = (await db.execute(select(User).where(User.auth_source == "ldap"))).scalars().all()
    assert len(rows) == 2


@pytest.mark.asyncio
async def test_admin_assigned_dn_converts_local_account(factory, db, ldap, monkeypatch):
    """link-ldap 으로 DN 을 지정한 계정(관리자 포함)만 전환된다. 다른 계정에 연결된 DN 은 지정할 수 없다."""
    import app.db.session as session_mod
    from app import cli

    monkeypatch.setattr(session_mod, "async_session", factory[1])
    await _give_creds(db, "admin")
    assert await cli.link_ldap("boss", "CN=boss,DC=corp") == "local"
    with pytest.raises(cli.LinkRefused):
        await cli.link_ldap("kim", "cn=BOSS, dc=corp")
    for bad in ("", "boss"):
        with pytest.raises(cli.LinkRefused):
            await cli.link_ldap("kim", bad)
    with pytest.raises(cli.LinkRefused):
        await cli.link_ldap("nobody", "CN=x,DC=corp")
    boss = await db.get(User, "admin")
    await db.refresh(boss)
    ldap["attrs"] = {"dn": "CN=boss,DC=corp", "email": None, "name": None}
    u = await auth_router._try_ldap_login(db, "boss", "pw")
    assert u.id == "admin" and u.auth_source == "ldap" and u.is_admin
    assert _details((await _actions(db, "auth.ldap.link"))[0])["converted"] is True
    assert await _live_creds(db, "admin") == (1, 1)            # 관리자가 확인한 연결이므로 기존 자격을 유지한다


def test_dn_absent_checks_directory(monkeypatch):
    conn, _ = _mock_conn("ALL", {"uid=bob,ou=p,dc=corp": {"uid": "bob", "sn": "b"}})
    monkeypatch.setattr(ldap_client, "_connect_service", lambda cfg: conn)
    monkeypatch.setattr(conn, "unbind", lambda: None)
    assert ldap_client._dn_absent_sync({}, "uid=bob,ou=p,dc=corp") is False
    assert ldap_client._dn_absent_sync({}, "uid=gone,ou=p,dc=corp") is True


@pytest.mark.asyncio
async def test_ldap_email_never_claims_foreign_mailbox(db, ldap, monkeypatch):
    """디렉터리 mail 값으로 공용·예약 사서함을 차지하지 못한다. 자기 이름의 미리 만든 사서함은 허용한다."""
    d = auth_router.settings.domain

    async def _on(_db):
        return True

    async def _exists(addr):
        return addr in (f"sales@{d}", f"han@{d}")

    monkeypatch.setattr(auth_router, "builtin_mailserver_enabled", _on)
    monkeypatch.setattr(ar, "mailbox_exists", _exists)

    async def _mail_of(name, mail):
        ldap["attrs"] = {"dn": f"CN={name},DC=corp", "email": mail, "name": name}
        return (await auth_router._try_ldap_login(db, name, "pw")).email

    assert await _mail_of("jung", f"sales@{d}") == "jung@ldap.local"
    assert await _mail_of("jung", f"postmaster@{d}") == "jung@ldap.local"
    assert await _mail_of("han", f"han@{d}") == f"han@{d}"
    assert await _mail_of("jung", "jung@corp") == "jung@corp"


@pytest.mark.asyncio
async def test_ldap_username_case_is_normalized(db, ldap):
    db.add(User(id="al", username="alice", email="alice@x", auth_source="ldap", external_id="CN=alice,DC=corp",
                is_active=True, email_verified=True))
    await db.commit()
    ldap["attrs"] = {"dn": "CN=alice,DC=corp", "email": None, "name": None}
    u = await auth_router._try_ldap_login(db, "Alice", "pw")
    assert u.id == "al"
    assert len((await db.execute(select(User).where(User.username.in_(["alice", "Alice"])))).scalars().all()) == 1

    # 새 계정도 소문자로 만든다
    ldap["attrs"] = {"dn": "CN=Bob,DC=corp", "email": None, "name": "Bob"}
    nb = await auth_router._try_ldap_login(db, "Bob", "pw")
    assert nb.username == "bob"
    assert _details((await _actions(db, "user.create"))[0])["source"] == "ldap_jit"


@pytest.mark.asyncio
async def test_ldap_email_conflict_not_applied(db, ldap):
    # 새 계정 — 다른 사용자의 이메일이면 자리표시 주소
    ldap["attrs"] = {"dn": "CN=evil,DC=corp", "email": "KIM@x", "name": "Evil"}
    u = await auth_router._try_ldap_login(db, "evil", "pw")
    assert u.email == "evil@ldap.local"
    # 기존 LDAP 계정 — 남의 주소로는 바꾸지 않고, 겹치지 않는 주소는 반영한다
    ldap["attrs"] = {"dn": "CN=evil,DC=corp", "email": "boss@x", "name": "Evil"}
    u = await auth_router._try_ldap_login(db, "evil", "pw")
    assert u.email == "evil@ldap.local"
    ldap["attrs"] = {"dn": "CN=evil,DC=corp", "email": "evil@corp", "name": "Evil"}
    u = await auth_router._try_ldap_login(db, "evil", "pw")
    assert u.email == "evil@corp"


@pytest.mark.asyncio
async def test_ldap_find_prefers_dn_match_over_exact_name(db, ldap):
    """옛 DB 에 'alice'(로컬)와 'Alice'(LDAP, DN 연결)가 함께 있으면 DN 이 일치하는 'Alice' 로 로그인된다."""
    db.add(User(id="loc", username="alice", email="alice-local@x", password_hash=hash_password(PW),
                is_active=True, email_verified=True))
    db.add(User(id="dir", username="Alice", email="alice@corp", auth_source="ldap",
                external_id="CN=Alice,DC=corp", is_active=True, email_verified=True))
    await db.commit()
    ldap["attrs"] = {"dn": "CN=Alice,DC=corp", "email": None, "name": None}
    u = await auth_router._try_ldap_login(db, "Alice", "pw")
    assert u is not None and u.id == "dir"
    assert (await db.get(User, "loc")).auth_source in (None, "local")
