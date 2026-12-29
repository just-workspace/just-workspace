"""감사 1211 — 정지·세션 폐기 후 실시간 연결·푸시 회수, 세션 Set 보존.

- usess Set 이 활동 중인 세션보다 먼저 만료되지 않는다(touch_session 이 함께 연장)
- 열린 WebSocket 은 회수 알림·주기 재검사로 닫힌다(실시간 소켓·위키 공동편집)
- 정지된 사용자에게는 푸시를 전송하지 않으며, 정지 시 웹푸시 구독을 삭제한다
- 관리자 2단계 초기화가 OAuth 리프레시 토큰도 폐기한다
"""

import json
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.auth import sessions as sess_mod
from app.db.models import PushSubscription, User
from app.realtime import ws_guard
from tests.chat22_fixtures import db, events  # noqa: F401


class FakeRedis:
    def __init__(self):
        self.kv, self.sets, self.ttls, self.published = {}, {}, {}, []

    async def set(self, k, v, *, xx=False, ex=None, keepttl=False):
        if xx and k not in self.kv:
            return None
        await self.setex(k, self.ttls[k] if keepttl else ex, v)
        return True

    async def setex(self, k, ttl, v):
        self.kv[k] = v
        self.ttls[k] = ttl

    async def get(self, k):
        return self.kv.get(k)

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)
            self.sets.pop(k, None)
            self.ttls.pop(k, None)

    async def sadd(self, k, *v):
        self.sets.setdefault(k, set()).update(v)

    async def srem(self, k, *v):
        self.sets.get(k, set()).difference_update(v)

    async def smembers(self, k):
        return set(self.sets.get(k, set()))

    async def expire(self, k, ttl):
        self.ttls[k] = ttl
        return True

    async def ttl(self, k):
        if k not in self.kv and k not in self.sets:
            return -2
        return self.ttls.get(k, -1)

    async def publish(self, ch, msg):
        self.published.append((ch, json.loads(msg)))
        return 0


@pytest.fixture()
def redis(monkeypatch):
    r = FakeRedis()

    async def _get():
        return r

    monkeypatch.setattr(sess_mod, "get_redis", _get)
    monkeypatch.setattr(ws_guard, "get_redis", _get)
    return r


@pytest.fixture(autouse=True)
def _clean_guard():
    ws_guard._local.clear()
    yield
    ws_guard._local.clear()


# ── #7 ────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_touch_extends_user_session_set(redis):
    sid = await sess_mod.create_session("u1", "1.1.1.1", "", "ua", ttl=86400 * 90)
    key = "usess:u1"
    assert redis.ttls[key] >= 86400 * 90                       # Set 은 그 세션 수명 이상
    # 31일 넘게 새 로그인이 없어 Set 의 남은 수명이 바닥났다고 치자 — 활동(touch)이 다시 늘린다
    redis.ttls[key] = 10
    rec = json.loads(redis.kv["sess:" + sid])
    rec["last_seen"] = 0
    await sess_mod.touch_session(sid, rec, "1.1.1.1")
    assert redis.ttls[key] >= 86400 * 90
    assert sid in redis.sets[key]
    # 더 긴 TTL 이 걸려 있으면 줄이지 않는다
    redis.ttls[key] = 86400 * 400
    rec["last_seen"] = 0
    await sess_mod.touch_session(sid, rec, "1.1.1.1")
    assert redis.ttls[key] == 86400 * 400


# ── #45 #128 #138: 신원 재검사 ─────────────────────────────


async def _policy():
    return {}


@pytest.mark.asyncio
async def test_still_valid_rules(db, monkeypatch):
    from app.auth import oauth_provider, security_policy

    sessions = {"s-live": {"user_id": "bob", "last_seen": 9_999_999_999}}

    async def get_session(sid):
        return sessions.get(sid)

    monkeypatch.setattr(sess_mod, "get_session", get_session)
    monkeypatch.setattr(security_policy, "get_policy_cached", _policy)
    bob = await db.get(User, "bob")
    bob.token_version = 3
    await db.commit()

    ident = {"kind": "session", "user_id": "bob", "sid": "s-live", "tv": 3}
    assert await ws_guard.still_valid(ident, db) is True
    assert await ws_guard.still_valid({**ident, "sid": "s-gone"}, db) is False     # 세션 폐기
    assert await ws_guard.still_valid({**ident, "tv": 2}, db) is False            # 비밀번호 변경·강제 로그아웃

    denied = {"jti": False}

    async def access_token_denied(payload):
        return bool(denied["jti"])

    monkeypatch.setattr(oauth_provider, "access_token_denied", access_token_denied)
    oauth = {"kind": "oauth", "user_id": "bob", "tv": None, "jti": "j1", "payload": {"jti": "j1"}}
    assert await ws_guard.still_valid(oauth, db) is True                          # tv 없는 옛 토큰
    assert await ws_guard.still_valid({**oauth, "tv": 2}, db) is False
    denied["jti"] = True
    assert await ws_guard.still_valid(oauth, db) is False                         # RFC 7009 폐기

    bob.is_active = False
    await db.commit()
    assert await ws_guard.still_valid(ident, db) is False                         # 정지
    assert await ws_guard.still_valid({"kind": "session", "user_id": "nobody", "sid": "s-live", "tv": 0}, db) is False


@pytest.mark.asyncio
async def test_still_valid_fail_open_on_redis_error(db, monkeypatch):
    async def boom(sid):
        raise ConnectionError("redis down")

    monkeypatch.setattr(sess_mod, "get_session", boom)
    bob = await db.get(User, "bob")
    ident = {"kind": "session", "user_id": "bob", "sid": "s", "tv": bob.token_version}
    assert await ws_guard.still_valid(ident, db) is True


def _closer(log, key):
    async def close(code, reason):
        log.append((key, code))
    return close


@pytest.mark.asyncio
async def test_revoke_closes_only_invalid_sockets(monkeypatch):
    valid = {"sid-new"}

    async def still_valid(identity, db=None):
        return identity.get("sid") in valid

    monkeypatch.setattr(ws_guard, "still_valid", still_valid)
    closed = []
    old = await ws_guard.register({"kind": "session", "user_id": "bob", "sid": "sid-old"}, _closer(closed, "old"))
    new = await ws_guard.register({"kind": "session", "user_id": "bob", "sid": "sid-new"}, _closer(closed, "new"))
    other = await ws_guard.register({"kind": "session", "user_id": "carol", "sid": "c1"}, _closer(closed, "carol"))

    # 사용자 전체 폐기(비밀번호 변경) — 새 세션으로 다시 붙은 소켓은 남는다
    n = await ws_guard.handle_revoke({"user_id": "bob"})
    assert n == 1 and closed == [("old", 4001)]
    assert old.closed and not new.closed and not other.closed

    # 세션 하나 폐기 — 그 sid 소켓만 본다
    valid.clear()
    assert await ws_guard.handle_revoke({"user_id": "bob", "sid": "zzz"}) == 0
    assert await ws_guard.handle_revoke({"sid": "c1"}) == 1
    assert closed[-1] == ("carol", 4001) and not new.closed
    # 전체 로그아웃
    assert await ws_guard.handle_revoke({"everyone": True}) == 1
    assert new.closed
    for g in (old, new, other):
        ws_guard.unregister(g)
    assert ws_guard.local_count() == 0


@pytest.mark.asyncio
async def test_watch_rechecks_periodically(monkeypatch):
    answers = iter([True, RuntimeError("db"), False])

    async def still_valid(identity, db=None):
        a = next(answers)
        if isinstance(a, Exception):
            raise a
        return a

    monkeypatch.setattr(ws_guard, "still_valid", still_valid)
    closed = []
    g = ws_guard.Guarded(identity={"kind": "session", "user_id": "bob", "sid": "x"}, close=_closer(closed, "x"))
    await ws_guard.watch(g, interval=0)
    # DB 오류 한 번은 끊지 않고 넘어가고, 무효가 되자 닫았다
    assert closed == [("x", 4001)] and g.closed


@pytest.mark.asyncio
async def test_session_revoke_publishes_and_closes_local(redis, monkeypatch):
    async def still_valid(identity, db=None):
        return False

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(ws_guard, "still_valid", still_valid)
    from app.auth import backchannel
    monkeypatch.setattr(backchannel, "on_user_revoked", nothing)
    monkeypatch.setattr(backchannel, "on_session_revoked", nothing)

    closed = []
    await ws_guard.register({"kind": "session", "user_id": "u9", "sid": "s9"}, _closer(closed, "s9"))
    await sess_mod.revoke_user_sessions("u9")
    assert ("ws:revoke", {"user_id": "u9", "sid": None}) in redis.published
    assert closed == [("s9", 4001)]

    redis.kv["sess:s8"] = json.dumps({"user_id": "u8"})
    await ws_guard.register({"kind": "session", "user_id": "u8", "sid": "s8"}, _closer(closed, "s8"))
    await sess_mod.revoke_session("s8")
    assert 0 < redis.ttls["revoked:s8"] <= 120
    stale = {"user_id": "u8", "ip": "", "last_seen": 0}
    await redis.setex("sess:s8", 5, json.dumps(stale))
    assert await sess_mod.get_session("s8") is None
    await sess_mod.touch_session("s8", dict(stale), "localhost")
    assert redis.ttls["sess:s8"] == 5
    assert ("ws:revoke", {"user_id": "u8", "sid": "s8"}) in redis.published
    assert closed[-1] == ("s8", 4001)


@pytest.mark.asyncio
async def test_chat_sender_must_be_active(db):
    from app.chat import ws_handlers as chat_ws
    assert await chat_ws._sender_active(db, "bob") is True
    bob = await db.get(User, "bob")
    bob.is_active = False
    await db.commit()
    assert await chat_ws._sender_active(db, "bob") is False
    assert await chat_ws._sender_active(db, "nobody") is False


# ── #13 #129: 푸시 ────────────────────────────────────────


@pytest.mark.asyncio
async def test_push_skips_inactive_recipient(monkeypatch):
    from app.push import router as push

    calls = []

    async def inactive(uid):
        return False

    async def keys(db_):
        calls.append("keys")
        return "", ""

    monkeypatch.setattr(push, "_recipient_active", inactive)
    monkeypatch.setattr(push, "get_vapid_keys", keys)
    assert await push.send_push("bob", "t", "b", bypass_dnd=True) == 0
    assert calls == []


@pytest.mark.asyncio
async def test_notify_members_exclude_inactive_and_drop_subscriptions(db):
    from app.chat import service
    from app.push.router import drop_user_subscriptions

    ch = await service.create_channel(db, "gen", "public", "alice", member_ids=["bob", "carol"])
    bob = await db.get(User, "bob")
    bob.is_active = False
    db.add(PushSubscription(user_id="bob", endpoint="https://push/1", keys_json="{}"))
    db.add(PushSubscription(user_id="carol", endpoint="https://push/2", keys_json="{}"))
    await db.commit()
    members = {m["user_id"] for m in await service.get_members_for_notify(db, ch.id)}
    assert "bob" not in members and {"alice", "carol"} <= members

    assert await drop_user_subscriptions(db, "bob") == 1
    await db.commit()
    left = (await db.execute(select(PushSubscription.user_id))).scalars().all()
    assert left == ["carol"]


# ── #122: 2단계 초기화 ────────────────────────────────────


@pytest.mark.asyncio
async def test_reset_2fa_revokes_refresh_tokens(db, monkeypatch):
    from app.admin import users_ext as ux
    from app.auth import oauth_store

    revoked = []

    async def revoke(db_, uid):
        revoked.append(uid)
        return 1

    async def nothing(*a, **kw):
        return None

    monkeypatch.setattr(oauth_store, "revoke_user_refresh_tokens", revoke)
    monkeypatch.setattr(sess_mod, "revoke_user_sessions", nothing)
    bob = await db.get(User, "bob")
    bob.totp_secret = "JBSWY3DPEHPK3PXP"
    await db.commit()
    root = await db.get(User, "root")
    await ux.reset_user_2fa("bob", SimpleNamespace(headers={}, client=None), admin=root, db=db)
    assert revoked == ["bob"]
    assert (await db.get(User, "bob")).token_version == 1


async def test_session_updates_do_not_recreate_revoked_record(redis, monkeypatch):
    sid = await sess_mod.create_session("u1", "", "", "ua", ttl=3600)
    rec = await sess_mod.get_session(sid)
    await redis.delete("sess:" + sid)
    await redis.srem("usess:u1", sid)
    await sess_mod.touch_session(sid, rec, "localhost")
    assert await sess_mod.get_session(sid) is None
    assert sid not in await redis.smembers("usess:u1")


@pytest.mark.asyncio
async def test_socket_activity_extends_idle_window_but_not_after_expiry(redis, monkeypatch):
    """소켓 활동은 유휴 기준을 갱신하되, 이미 유휴 시간이 지난 세션을 되살리지 않는다."""
    import time

    from app.auth import security_policy

    async def _pol():
        return {"idle_timeout_minutes": 15}

    monkeypatch.setattr(security_policy, "get_policy_cached", _pol)
    sid = await sess_mod.create_session("u1", "", "", "ua", ttl=3600)
    for age, revived in ((600, True), (1200, False)):
        rec = json.loads(redis.kv["sess:" + sid])
        rec["last_seen"] = int(time.time()) - age
        redis.kv["sess:" + sid] = json.dumps(rec)
        g = ws_guard.Guarded(identity={"kind": "session", "user_id": "u1", "sid": sid}, close=_closer([], "x"))
        assert await ws_guard.note_activity(g) is revived
        assert (json.loads(redis.kv["sess:" + sid])["last_seen"] > time.time() - 60) is revived
