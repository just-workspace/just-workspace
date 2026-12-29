"""콘텐츠 잠금 PIN 의 대입 방지 — 단기 한도, 24시간 누적 잠금, 계정 비밀번호 확인 한도, 실패 감사."""

import asyncio

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.auth.password import hash_password
from app.db.models import AuditLog, User
from app.privacy import gate
from app.privacy import router as pr

PW = "Correct-Horse-9"


class _Redis:
    def __init__(self):
        self.kv: dict = {}
        self.exp: dict = {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, **_kw):
        self.kv[k] = v
        return True

    async def incr(self, k):
        n = self.kv[k] = int(self.kv.get(k) or 0) + 1
        await asyncio.sleep(0)          # 동시 요청이 교차하도록 한다
        return n

    async def expire(self, k, ttl):
        self.exp[k] = ttl

    async def ttl(self, k):
        return self.exp.get(k, -1) if k in self.kv else -2

    async def delete(self, *keys):
        for k in keys:
            self.kv.pop(k, None)
            self.exp.pop(k, None)


class _Req:
    headers: dict = {}
    query_params: dict = {}
    cookies: dict = {}
    client = None


@pytest.fixture()
async def pin(db_session, monkeypatch):
    redis = _Redis()

    async def _get():
        return redis

    stored: dict = {}

    async def _pin_hash(uid):
        return stored.get(uid)

    monkeypatch.setattr(gate, "get_redis", _get)
    monkeypatch.setattr(gate, "_pin_hash", _pin_hash)
    user = User(id="u1", username="u1", email="u1@x.io", password_hash=hash_password(PW), display_name="u1")
    db_session.add(user)
    await db_session.commit()
    stored["u1"] = hash_password("4321")

    async def unlock(value, pw=None):
        try:
            return 200, await pr.unlock(pr.UnlockRequest(pin=value, account_password=pw), _Req(), user=user, db=db_session)
        except HTTPException as e:
            return e.status_code, e

    async def next_window():
        await redis.delete("privacy:fail:u1")

    return type("Env", (), {"redis": redis, "user": user, "unlock": staticmethod(unlock), "db": db_session,
                            "next_window": staticmethod(next_window), "stored": stored})


async def test_window_limit_and_daily_lock(pin):
    for _ in range(5):
        assert (await pin.unlock("0000"))[0] == 403
    assert (await pin.unlock("4321"))[0] == 429          # 단기 한도 — 올바른 PIN 도 거부한다
    await pin.next_window()
    for _ in range(4):
        assert (await pin.unlock("0000"))[0] == 403
    code, e = await pin.unlock("0000")                   # 누적 10회
    assert code == 423 and e.headers["X-Privacy-Locked"] == "1"
    await pin.next_window()
    assert (await pin.unlock("4321"))[0] == 423          # 단기 창이 초기화되어도 유지된다
    assert (await pr.status(_Req(), user=pin.user))["locked"] is True
    code, body = await pin.unlock("4321", PW)            # 계정 비밀번호를 포함하면 해제된다
    assert code == 200 and body["token"]
    assert (await pr.status(_Req(), user=pin.user))["locked"] is False


async def test_parallel_attempts_do_not_exceed_window(pin, monkeypatch):
    """동시 요청에서도 PIN 확인은 창당 한도까지만 수행한다."""
    checked = []

    async def verify(uid, value):
        checked.append(value)
        await asyncio.sleep(0)
        return False

    async def no_audit(*_a, **_kw):
        return None

    monkeypatch.setattr(gate, "verify_pin", verify)
    monkeypatch.setattr(pr.audit, "log_action", no_audit)      # 시험의 단일 DB 세션을 동시에 사용하지 않는다
    codes = [c for c, _ in await asyncio.gather(*(pin.unlock(f"{i:04d}") for i in range(20)))]
    assert len(checked) == gate.WINDOW_FAILS and codes.count(429) == 20 - gate.WINDOW_FAILS


async def test_failures_are_audited(pin):
    assert (await pin.unlock("1111"))[0] == 403
    rows = (await pin.db.execute(select(AuditLog).where(AuditLog.action == "privacy.unlock_fail"))).scalars().all()
    assert len(rows) == 1 and rows[0].actor_id == "u1"


async def test_account_password_guess_is_limited(pin):
    """누적 잠금 해제·PIN 재설정의 계정 비밀번호 확인은 한도를 초과하면 수행하지 않는다."""
    pin.redis.kv["privacy:fail_day:u1"] = gate.DAILY_FAILS
    for i in range(gate.PW_MAX_FAILS):
        await pin.next_window()
        assert (await pin.unlock("4321", f"wrong-{i}"))[0] == 423
    await pin.next_window()
    assert (await pin.unlock("4321", PW))[0] == 429      # 올바른 비밀번호도 확인하지 않는다
    with pytest.raises(HTTPException) as e:
        await pr.set_pin(pr.SetPinRequest(account_password=PW, new_pin="9876"), user=pin.user)
    assert e.value.status_code == 429
    await pin.redis.delete("privacy:pwfail:u1")
    await pin.next_window()
    assert (await pin.unlock("4321", PW))[0] == 200


async def test_pin_reset_clears_daily_lock(pin, monkeypatch):
    from contextlib import asynccontextmanager

    from app.db.models import PrivacyPin

    @asynccontextmanager
    async def _session():
        yield pin.db

    monkeypatch.setattr(gate, "async_session", _session)
    pin.redis.kv["privacy:fail_day:u1"] = gate.DAILY_FAILS
    assert await pr.set_pin(pr.SetPinRequest(account_password=PW, new_pin="9876"), user=pin.user) == {"ok": True}
    assert "privacy:fail_day:u1" not in pin.redis.kv
    pin.stored["u1"] = (await pin.db.get(PrivacyPin, "u1")).pin_hash
    assert (await pin.unlock("9876"))[0] == 200
