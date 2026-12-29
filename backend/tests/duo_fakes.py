"""Duo·재인증 시험용 대역 — Redis, Duo Universal Client, Auth API, 사용자·설정 준비 함수. Duo 서버에는 연결하지 않는다."""
from __future__ import annotations

import json
import secrets
import time
import uuid

import pytest


class FakeRedis:
    def __init__(self):
        self.kv: dict[str, tuple[str, float | None]] = {}
        self.sets: dict[str, set] = {}
        self.lists: dict[str, list] = {}

    def _alive(self, k):
        v = self.kv.get(k)
        if not v:
            return None
        if v[1] is not None and v[1] < time.time():
            self.kv.pop(k, None)
            return None
        return v[0]

    async def set(self, k, v, ex=None, nx=False, xx=False, keepttl=False):
        if (nx and self._alive(k) is not None) or (xx and self._alive(k) is None):
            return None
        self.kv[k] = (str(v), self.kv[k][1] if keepttl else (time.time() + ex if ex else None))
        return True

    async def setex(self, k, ttl, v):
        return await self.set(k, v, ex=ttl)

    async def get(self, k):
        return self._alive(k)

    async def getdel(self, k):
        v = self._alive(k)
        self.kv.pop(k, None)
        return v

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)
            self.sets.pop(k, None)
            self.lists.pop(k, None)
        return len(ks)

    async def incr(self, k):
        cur = int(self._alive(k) or 0) + 1
        exp = self.kv.get(k, (None, None))[1]
        self.kv[k] = (str(cur), exp)
        return cur

    async def ttl(self, k):
        v = self.kv.get(k)
        if not v:
            return -2
        if v[1] is None:
            return -1
        return max(1, int(v[1] - time.time()))

    async def expire(self, k, ttl):
        if k in self.kv:
            self.kv[k] = (self.kv[k][0], time.time() + ttl)
        return True

    async def sadd(self, k, *vs):
        self.sets.setdefault(k, set()).update(vs)

    async def srem(self, k, *vs):
        self.sets.get(k, set()).difference_update(vs)

    async def smembers(self, k):
        return set(self.sets.get(k, set()))

    async def lpush(self, k, *vs):
        self.lists[k] = [*reversed(vs), *self.lists.get(k, [])]

    async def rpush(self, k, *vs):
        self.lists.setdefault(k, []).extend(vs)

    async def lpop(self, k):
        return self.lists[k].pop(0) if self.lists.get(k) else None

    async def llen(self, k):
        return len(self.lists.get(k, []))

    async def lrange(self, k, start, stop):
        return self.lists.get(k, [])[start:None if stop == -1 else stop + 1]

    async def ltrim(self, k, start, stop):
        self.lists[k] = await self.lrange(k, start, stop)

    async def scan_iter(self, match=None, count=None):
        for k in list(self.kv):
            yield k


class FakeDuo:
    """duo_universal.client.Client 대역. 클래스 속성으로 동작을 지정한다."""

    health_ok = True
    result = "allow"
    factor = "duo_push"
    last_auth: dict = {}
    exchanges: list = []

    def __init__(self, cfg, redirect):
        self.cfg = cfg
        self.redirect = redirect

    def health_check(self):
        if not FakeDuo.health_ok:
            raise RuntimeError("duo down")
        return {"stat": "OK", "response": {"timestamp": int(time.time())}}

    def generate_state(self):
        return secrets.token_hex(18)

    def create_auth_url(self, username, state, nonce=None):
        FakeDuo.last_auth = {"username": username, "state": state, "nonce": nonce, "redirect": self.redirect}
        return f"https://{self.cfg['api_host']}/oauth/v1/authorize?state={state}"

    def exchange_authorization_code_for_2fa_result(self, duo_code, username, nonce=None):
        FakeDuo.exchanges.append((duo_code, username, nonce))
        if duo_code != "good-code":
            raise RuntimeError("invalid_grant")
        return {
            "preferred_username": username,
            "nonce": nonce,
            "auth_result": {"result": FakeDuo.result, "status": FakeDuo.result},
            "auth_context": {"factor": FakeDuo.factor, "reason": "user_approved" if FakeDuo.result == "allow" else "user_mistake"},
        }


class FakeAuthApi:
    calls: list = []
    status = {"waiting": False, "success": True, "status": "allow"}

    def __init__(self, cfg):
        self.cfg = cfg

    good_passcode = "123456"

    def auth(self, **kw):
        FakeAuthApi.calls.append(kw)
        if kw.get("factor") == "passcode":
            ok = kw.get("passcode") == FakeAuthApi.good_passcode
            return {"result": "allow" if ok else "deny", "status_msg": "ok" if ok else "Incorrect passcode."}
        return {"txid": "tx-" + secrets.token_hex(4)}

    def auth_status(self, txid):
        return dict(FakeAuthApi.status)


CLIENT_ID = "DIXXXXXXXXXXXXXXXXXX"
CLIENT_SECRET = "s" * 40
API_HOST = "api-test0000.duosecurity.com"


@pytest.fixture()
def duo_env(monkeypatch):
    """대역 Redis·Duo 를 적용하고 캐시를 초기화한다."""
    from app.auth import duo, mfa, security_policy, stepup
    from app.auth import sessions as sess_mod
    from app.chat import redis_client as rc
    from app.rate_limit import limiter

    fr = FakeRedis()

    async def _get():
        return fr

    monkeypatch.setattr(rc, "get_redis", _get)
    monkeypatch.setattr(sess_mod, "get_redis", _get)
    monkeypatch.setattr(security_policy, "_redis", _get)

    async def _no_dns(ip):
        return ""

    monkeypatch.setattr(sess_mod, "resolve_hostname", _no_dns)

    async def _no_mail(*a, **kw):
        return None

    monkeypatch.setattr(security_policy, "_send_new_device_mail", _no_mail)
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(duo, "_client_factory", lambda cfg, redirect: FakeDuo(cfg, redirect))
    monkeypatch.setattr(duo, "_auth_factory", lambda cfg: FakeAuthApi(cfg))
    notified = []
    monkeypatch.setattr(mfa, "notify_break_glass", lambda user, ip: notified.append(user.username))
    FakeDuo.health_ok, FakeDuo.result, FakeDuo.factor = True, "allow", "duo_push"
    FakeDuo.exchanges = []
    FakeAuthApi.calls = []
    FakeAuthApi.status = {"waiting": False, "success": True, "status": "allow"}
    security_policy.invalidate_cache()
    stepup._cache.clear()
    duo._health_cache.clear()
    fr.notified = notified
    yield fr
    security_policy.invalidate_cache()
    stepup._cache.clear()
    duo._health_cache.clear()


async def make_user(**kw) -> "object":
    from app.auth.password import hash_password
    from app.db.models import User
    from app.db.session import async_session

    name = kw.pop("username", None) or ("u" + uuid.uuid4().hex[:10])
    pw = kw.pop("password", "Correct-Horse-9")
    async with async_session() as s:
        u = User(id=str(uuid.uuid4()), username=name, email=f"{name}@example.test",
                 password_hash=hash_password(pw), email_verified=True, is_active=True, **kw)
        s.add(u)
        await s.commit()
        await s.refresh(u)
        return u


async def set_settings(values: dict) -> None:
    from app.db.models import SystemSetting
    from app.db.session import async_session

    async with async_session() as s:
        for k, v in values.items():
            row = await s.get(SystemSetting, k)
            if row:
                row.value = v
            else:
                s.add(SystemSetting(key=k, value=v))
        await s.commit()


async def clear_settings(prefixes=("auth.duo.", "auth.duo_admin.", "auth.stepup.", "auth.idp.", "auth.local_login_disabled")) -> None:
    from sqlalchemy import delete, or_

    from app.db.models import SystemSetting
    from app.db.session import async_session

    async with async_session() as s:
        await s.execute(delete(SystemSetting).where(or_(*[SystemSetting.key.startswith(p) for p in prefixes])))
        await s.commit()


async def enable_duo(**over) -> None:
    from app.mail.crypto import encrypt_password

    vals = {
        "auth.duo.enabled": "true",
        "auth.duo.client_id": CLIENT_ID,
        "auth.duo.client_secret": encrypt_password(CLIENT_SECRET),
        "auth.duo.api_host": API_HOST,
        "auth.duo.scope": "all",
        "auth.duo.mode": "optional",
        "auth.duo.failmode": "closed",
    }
    for k, v in over.items():
        vals[f"auth.duo.{k}"] = json.dumps(v) if isinstance(v, list) else str(v)
    await set_settings(vals)


def web(headers=None) -> dict:
    return {"Origin": "http://test", **(headers or {})}
