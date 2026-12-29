"""감사 1211 — 메일·LDAP 인증 경로의 재발 방지 테스트.

- mail-auth·verify-credentials 의 속도 제한 키가 (접속 IP, 로그인 이름) 단위인지
- 메일 접속 IP 기준 실패 차단(기본 사용)과 계정 잠금(관리자 정책)이 메일·LDAP 경로에도 적용되는지
- 정지 계정·2단계 인증 미충족이 거부 확정(DENY)으로 응답되어 메일서버 계정 파일로 넘어가지 않는지
- 워크스페이스 사용자가 아닌 사서함과 웹메일(내부 주소)의 접속은 실패로 집계하지 않는지
"""

import time
from pathlib import Path

import pyotp
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.groups.models  # noqa: F401 — create_all 에 group_members 포함
from app.auth import internal_router, me_security, protocol_guard, security_policy
from app.auth.password import hash_password
from app.db.models import Base, User
from app.rate_limit import limiter

PW = "Correct-Horse-9-Battery"
D = "example.com"


class FakeRedis:
    def __init__(self):
        self.kv, self.ttls = {}, {}

    async def get(self, k):
        return self.kv.get(k)

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)

    async def incr(self, k):
        self.kv[k] = str(int(self.kv.get(k) or 0) + 1)
        return int(self.kv[k])

    async def ttl(self, k):
        return self.ttls.get(k, -1)

    async def expire(self, k, ttl):
        self.ttls[k] = ttl
        return True


def _req(ip: str | None = None, login: str | None = None, path="/api/internal/mail-auth"):
    headers = []
    if ip is not None:
        headers.append((b"x-auth-client-ip", ip.encode()))
    if login is not None:
        headers.append((b"x-auth-login", login.encode()))
    return Request({
        "type": "http", "method": "POST", "path": path, "query_string": b"",
        "headers": headers, "client": ("172.28.0.30", 40000), "server": ("backend", 8000), "scheme": "http",
    })


def _set_policy(**kw):
    pol = {**security_policy.DEFAULTS, **kw}
    security_policy._cache["p"] = (time.monotonic(), pol)
    return pol


@pytest.fixture()
def redis(monkeypatch):
    r = FakeRedis()

    async def _get():
        return r

    monkeypatch.setattr(security_policy, "_redis", _get)
    return r


@pytest.fixture()
async def db(monkeypatch):
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.setattr(internal_router.settings, "internal_api_key", "k", raising=False)
    security_policy.invalidate_cache()
    _set_policy()
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        h = hash_password(PW)
        s.add(User(id="alice", username="alice", email=f"alice@{D}",
                   password_hash=h, email_verified=True, is_active=True))
        s.add(User(id="bob", username="bob", email=f"bob@{D}",
                   password_hash=h, email_verified=True, is_active=True))
        s.add(User(id="root", username="root", email=f"root@{D}",
                   password_hash=h, is_admin=True, is_active=True))
        await s.commit()
        yield s
    await engine.dispose()
    security_policy.invalidate_cache()


async def _mail(db, email, password, ip="203.0.113.7"):
    r = await internal_router.mail_auth(_req(ip, email), email=email, password=password, x_internal_key="k", db=db)
    return r.status_code, r.body


async def _ldap(db, username, password, ip="10.0.0.9"):
    body = internal_router.VerifyRequest(username=username, password=password)
    return await internal_router.verify_credentials(_req(ip, username, "/api/internal/verify-credentials"),
                                                    body=body, x_internal_key="k", db=db)


# ── 속도 제한 키 ─────────────────────────────────────────────


def test_rate_limit_key_is_per_client_ip_and_login():
    a = protocol_guard.rate_limit_key(_req("203.0.113.7", "alice@example.com"))
    b = protocol_guard.rate_limit_key(_req("203.0.113.8", "alice@example.com"))
    c = protocol_guard.rate_limit_key(_req("203.0.113.7", "bob@example.com"))
    assert len({a, b, c}) == 3
    # 메일서버 컨테이너 IP 가 키가 되지 않는다
    assert "172.28.0.30" not in a
    # 대소문자는 같은 키
    assert a == protocol_guard.rate_limit_key(_req("203.0.113.7", "ALICE@example.com"))
    # 헤더가 없는 옛 호출자는 예전처럼 TCP 상대 IP
    assert protocol_guard.rate_limit_key(_req()) == "172.28.0.30"
    # IP 가 아닌 값은 버린다
    assert protocol_guard.client_ip(_req("not-an-ip")) == ""


def test_limit_decorators_use_protocol_key():
    keys = {}
    for name, lims in limiter._route_limits.items():
        if name.endswith(("internal_router.mail_auth", "internal_router.verify_credentials")):
            keys[name.rsplit(".", 1)[-1]] = {lim.key_func for lim in lims}
    assert keys.get("mail_auth") == {protocol_guard.rate_limit_key}
    assert keys.get("verify_credentials") == {protocol_guard.rate_limit_key}


# ── 접속 IP 기준 실패 차단(메일) ─────────────────────────────


async def test_ip_block_after_failures_is_temporary_and_scoped(db, redis):
    _set_policy(protocol_ip_fail_limit=3, protocol_ip_block_minutes=15)
    for _ in range(3):
        assert await _mail(db, "alice@example.com", "wrong") == (403, b"NO")
    # 차단된 IP 는 맞는 비밀번호도 검증하지 않고 일시 거부(429)
    code, body = await _mail(db, "alice@example.com", PW)
    assert code == 429 and body == b"TEMP"
    # 다른 IP 의 정상 사용자는 영향 없음
    assert await _mail(db, "bob@example.com", PW, ip="198.51.100.20") == (200, b"OK")
    assert redis.ttls["protocol:ipfail:203.0.113.7"] == 15 * 60


async def test_ip_block_disabled_and_loopback_exempt(db, redis):
    _set_policy(protocol_ip_fail_limit=0)
    for _ in range(5):
        await _mail(db, "alice@example.com", "wrong")
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")
    _set_policy(protocol_ip_fail_limit=2)
    for _ in range(4):
        await _mail(db, "alice@example.com", "wrong", ip="127.0.0.1")
    assert await _mail(db, "alice@example.com", PW, ip="127.0.0.1") == (200, b"OK")
    # 접속 IP 를 모르면(옛 lua) 집계하지 않는다
    for _ in range(4):
        r = await internal_router.mail_auth(_req(), email="alice@example.com", password="wrong", x_internal_key="k", db=db)
        assert r.status_code == 403
    r = await internal_router.mail_auth(_req(), email="alice@example.com", password=PW, x_internal_key="k", db=db)
    assert r.status_code == 200


# ── 계정 잠금(관리자 정책) ───────────────────────────────────


async def test_lockout_policy_applies_to_mail_and_shares_web_counter(db, redis):
    _set_policy(lockout_enabled=True, protocol_ip_fail_limit=0)
    # 웹 로그인 실패 2회 + 메일 실패 3회 = 5회(사용자명 기준 합산)
    for _ in range(2):
        await security_policy.record_failure(security_policy.DEFAULTS | {"lockout_enabled": True}, "alice", "")
    for i in range(3):
        assert await _mail(db, "alice@example.com", "wrong", ip=f"198.51.100.{i + 1}") == (403, b"NO")
    code, body = await _mail(db, "alice@example.com", PW, ip="198.51.100.99")
    assert code == 429 and body == b"TEMP"
    # 앱 비밀번호도 잠금 중에는 받지 않는다
    created = await me_security.create_app_password(
        me_security.AppPasswordCreate(name="m", scopes=["mail"]), user=await db.get(User, "alice"), db=db)
    assert (await _mail(db, "alice@example.com", created["password"]))[0] == 429
    # 잠금이 꺼져 있으면 예전과 같다
    _set_policy(lockout_enabled=False, protocol_ip_fail_limit=0)
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")


async def test_lockout_policy_applies_to_ldap(db, redis):
    _set_policy(lockout_enabled=True)
    for _ in range(security_policy.LOCKOUT_THRESHOLD):
        assert (await _ldap(db, "bob", "wrong")).reason == "invalid_credentials"
    r = await _ldap(db, "bob", PW)
    assert r.ok is False and r.reason == "locked"
    _set_policy(lockout_enabled=False)
    assert (await _ldap(db, "bob", PW)).ok is True


async def test_success_clears_failures(db, redis):
    _set_policy(lockout_enabled=True, protocol_ip_fail_limit=0)
    for _ in range(4):
        await _mail(db, "alice@example.com", "wrong")
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")
    for _ in range(4):
        await _mail(db, "alice@example.com", "wrong")
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")


# ── 계정 비밀번호 허용 판정 ──────────────────────────────────


async def _app_pw(db, uid):
    return (await me_security.create_app_password(
        me_security.AppPasswordCreate(name="m", scopes=["mail"]), user=await db.get(User, uid), db=db))["password"]


async def test_require_2fa_without_totp_blocks_account_password(db, redis):
    _set_policy(require_2fa="all")
    assert await _mail(db, "alice@example.com", PW) == (403, b"DENY")
    assert (await _ldap(db, "alice", PW)).ok is False
    assert await _mail(db, "alice@example.com", await _app_pw(db, "alice")) == (200, b"OK")
    # OTP 앱을 등록한 사용자는 비밀번호 뒤 OTP 접미로 통과
    alice = await db.get(User, "alice")
    alice.totp_secret = pyotp.random_base32()
    await db.commit()
    code = pyotp.TOTP(alice.totp_secret).now()
    assert await _mail(db, "alice@example.com", PW + code) == (200, b"OK")
    assert await _mail(db, "alice@example.com", PW) == (403, b"DENY")
    # admins 정책은 관리자만
    alice.totp_secret = None
    await db.commit()
    _set_policy(require_2fa="admins")
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")
    assert await _mail(db, "root@example.com", PW) == (403, b"DENY")


async def test_defaults_keep_existing_behavior(db, redis):
    """정책이 모두 기본값이면 예전처럼 비밀번호로 통과한다(운영 무중단)."""
    assert await _mail(db, "alice@example.com", PW) == (200, b"OK")
    assert (await _ldap(db, "alice", PW)).ok is True


# ── 정책 저장 ────────────────────────────────────────────────


async def test_set_policy_validates_protocol_ip_settings(db):
    pol = await security_policy.set_policy(db, protocol_ip_fail_limit=50, protocol_ip_block_minutes=60)
    assert pol["protocol_ip_fail_limit"] == 50 and pol["protocol_ip_block_minutes"] == 60
    pol = await security_policy.set_policy(db, protocol_ip_fail_limit=0)
    assert pol["protocol_ip_fail_limit"] == 0
    with pytest.raises(ValueError):
        await security_policy.set_policy(db, protocol_ip_fail_limit=7)
    with pytest.raises(ValueError):
        await security_policy.set_policy(db, protocol_ip_block_minutes=1)


def test_policy_defaults_enable_ip_block():
    pol = security_policy._parse({})
    assert pol["protocol_ip_fail_limit"] == 20 and pol["protocol_ip_block_minutes"] == 15
    assert security_policy._parse({"auth.protocol_ip_fail_limit": "x"})["protocol_ip_fail_limit"] == 20


# ── 메일서버 설정 파일(리포 전체에서 실행할 때만) ─────────────


_MS = Path(__file__).resolve().parents[2] / "mailserver" / "config"


@pytest.mark.skipif(not (_MS / "auth-workspace.lua").exists(), reason="mailserver 설정이 없는 사본")
def test_lua_maps_429_to_internal_failure_and_sends_client_ip():
    src = (_MS / "auth-workspace.lua").read_text(encoding="utf-8")
    assert "res:status() == 429" in src
    assert "X-Auth-Client-IP" in src and "X-Auth-Login" in src


# ── HTTP 경로: 한도는 (접속 IP, 로그인) 단위 ─────────────────


async def test_http_limit_is_per_login_not_global(client, monkeypatch):
    from app.auth import internal_router as ir

    monkeypatch.setattr(ir.settings, "internal_api_key", "k" * 32, raising=False)
    monkeypatch.setattr(limiter, "enabled", True)
    limiter.reset()
    security_policy.invalidate_cache()
    _set_policy(protocol_ip_fail_limit=0)
    try:
        def h(ip, login):
            return {"X-Internal-Key": "k" * 32, "X-Auth-Client-IP": ip, "X-Auth-Login": login}

        codes = []
        for _ in range(61):
            r = await client.post("/api/internal/mail-auth", data={"email": "x@example.com", "password": "bad"},
                                  headers=h("203.0.113.50", "x%40example.com"))
            codes.append(r.status_code)
        assert codes[:60] == [403] * 60 and codes[60] == 429
        # 같은 메일서버에서 온 다른 사용자·다른 접속 IP 는 영향 없음
        r = await client.post("/api/internal/mail-auth", data={"email": "y@example.com", "password": "bad"},
                              headers=h("198.51.100.60", "y%40example.com"))
        assert r.status_code == 403
    finally:
        limiter.reset()
        security_policy.invalidate_cache()


# ── 재검토 지적 반영(2026-12-11) ─────────────────────────────


async def test_ldap_lockout_uses_user_key_only(db, redis):
    """LDAP 응용 서버 한 IP 에서 여러 사용자의 실패가 쌓여도 다른 사용자의 bind 는 잠기지 않는다."""
    _set_policy(lockout_enabled=True)
    users = ["u%02d" % i for i in range(security_policy.LOCKOUT_THRESHOLD * security_policy.IP_FACTOR + 5)]
    for u in users:
        assert (await _ldap(db, u, "wrong", ip="10.0.0.9")).reason == "invalid_credentials"
    # 같은 응용 서버 IP 의 정상 사용자는 통과
    assert (await _ldap(db, "bob", PW, ip="10.0.0.9")).ok is True
    assert not any(k.startswith("lockout:ip:") for k in redis.kv)


async def test_ldap_ip_block_is_opt_in(db, redis):
    _set_policy(ldap_ip_fail_limit=0)
    for i in range(30):
        await _ldap(db, f"x{i}", "wrong", ip="10.0.0.9")
    assert (await _ldap(db, "bob", PW, ip="10.0.0.9")).ok is True
    _set_policy(ldap_ip_fail_limit=10, protocol_ip_block_minutes=30)
    for i in range(10):
        await _ldap(db, f"y{i}", "wrong", ip="10.0.0.9")
    r = await _ldap(db, "bob", PW, ip="10.0.0.9")
    assert r.ok is False and r.reason == "locked"
    assert (await _ldap(db, "bob", PW, ip="10.0.0.10")).ok is True
    assert redis.ttls["protocol:ldapfail:10.0.0.9"] == 30 * 60
    # 메일 차단 카운터와 섞이지 않는다
    assert "protocol:ipfail:10.0.0.9" not in redis.kv


async def test_internal_gateway_and_unknown_addresses_are_not_counted(db, redis, monkeypatch):
    """웹메일(backend → 메일서버)은 마스터 비밀번호로 접속하므로 계정 비밀번호와 항상 불일치한다 — 집계하면 사용만으로 잠긴다."""
    _set_policy(protocol_ip_fail_limit=10, lockout_enabled=True)
    for ip in ("172.28.0.20", "", None):
        for _ in range(12):
            assert await _mail(db, "alice@example.com", "master-pw", ip=ip) == (403, b"NO")
    assert redis.kv == {}
    monkeypatch.setenv("JW_NET_PREFIX", "172.30.5")
    assert protocol_guard.trusted("172.30.5.20") and not protocol_guard.trusted("172.28.0.20")
    monkeypatch.delenv("JW_NET_PREFIX")
    # 브리지 게이트웨이(SNAT 환경의 전체 외부 접속) — IP 차단은 하지 않고 계정 잠금만 적용한다
    assert not protocol_guard.trusted("172.28.0.1")
    for _ in range(12):
        await _mail(db, "alice@example.com", "wrong", ip="172.28.0.1")
    assert (await _mail(db, "alice@example.com", PW, ip="172.28.0.1"))[0] == 429
    assert await _mail(db, "bob@example.com", PW, ip="172.28.0.1") == (200, b"OK")


async def test_mailbox_outside_workspace_is_left_to_account_file(db, redis):
    """공용·시스템 사서함과 외부 디렉터리 계정은 판단하지 않고(NO) 실패로도 집계하지 않는다."""
    _set_policy(protocol_ip_fail_limit=10, lockout_enabled=True)
    db.add(User(id="dir", username="dir", email=f"dir@{D}", auth_source="ldap", external_id="CN=dir",
                email_verified=True, is_active=True))
    await db.commit()
    for _ in range(15):
        assert await _mail(db, "sales@example.com", "file-pw") == (403, b"NO")
        assert await _mail(db, "dir@example.com", "file-pw") == (403, b"NO")
    assert redis.kv == {}


async def test_denials_are_final(db, redis, monkeypatch):
    """정지 계정·OTP 누락·전환된 계정의 이전 비밀번호 — 계정 파일에 동기화된 동일 비밀번호로 이어지지 않는다."""
    alice, bob = await db.get(User, "alice"), await db.get(User, "bob")
    alice.is_active = False
    bob.totp_secret = pyotp.random_base32()
    await db.commit()
    assert await _mail(db, "alice@example.com", PW) == (403, b"DENY")
    assert await _mail(db, "bob@example.com", PW) == (403, b"DENY")
    assert await _mail(db, "bob@example.com", PW + "000000") == (403, b"DENY")
    assert await _mail(db, "bob@example.com", "wrong") == (403, b"NO")

    async def _no(_db, _user):
        return False

    monkeypatch.setattr(internal_router, "_local_password_allowed", _no)
    assert await _mail(db, "root@example.com", PW) == (403, b"DENY")
    assert await _mail(db, "root@example.com", "mailbox-pw") == (403, b"NO")


@pytest.mark.skipif(not (_MS / "user-patches.sh").exists(), reason="mailserver 설정이 없는 사본")
def test_lua_denial_does_not_continue_to_account_file():
    src = (_MS / "auth-workspace.lua").read_text(encoding="utf-8")
    assert 'res:payload() == "DENY"' in src
    patches = (_MS / "user-patches.sh").read_text(encoding="utf-8")
    assert "result_failure      = return-fail" in patches and "result_internalfail = return-fail" in patches
