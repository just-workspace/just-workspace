"""원격 데스크톱 플러그인 — 기기 등록·권한·동의·1회성 코드(발급·만료·1회성·레이트리밋)·토큰 권한 범위·감사.

코어 backend 이미지 내부에서 실행한다(app.* 를 import 할 수 있는 환경):
  docker run --rm -v <이 플러그인>:/plug:ro -e PYTHONPATH=/app --entrypoint sh <backend 이미지>     -c 'cd /tmp && python -m pytest -q -p no:cacheprovider -o asyncio_mode=auto /plug/backend/tests'

DB 는 임시 SQLite 파일(REMOTE_TEST_DATABASE_URL 로 일회용 PostgreSQL 지정 가능 — 실제 행 잠금 시험은 이때만 실행). LiveKit 서버는 호출하지 않는다(방 생성·종료는 가짜로 대체). 토큰은 JWT 본문만 디코드해 권한을 확인한다.
"""
from __future__ import annotations

import base64
import importlib.util
import json
import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="remote-test-")
os.environ.update({
    # REMOTE_TEST_DATABASE_URL 을 주면 그 DB(일회용 PostgreSQL)에서 돈다 — 행 잠금 시험은 PostgreSQL 에서만 의미가 있다
    "DATABASE_URL": os.environ.get("REMOTE_TEST_DATABASE_URL") or f"sqlite+aiosqlite:///{_TMP}/app.db",
    "SECRET_KEY": "test-secret-key-not-for-production",
    "DEBUG": "true",
    "APP_URL": "http://localhost:8000",
    "DOMAIN": "localhost",
    "REDIS_URL": "redis://127.0.0.1:1/0",
    "RATE_LIMIT_STORAGE_URI": "memory://",
    "STORAGE_ROOT": _TMP,
})

import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from fastapi.responses import JSONResponse  # noqa: E402
from httpx import ASGITransport, AsyncClient  # noqa: E402
from slowapi.errors import RateLimitExceeded  # noqa: E402

BACKEND = Path(__file__).resolve().parents[1]
_PG = os.environ["DATABASE_URL"].startswith("postgresql")


def _load(name, file):
    spec = importlib.util.spec_from_file_location(name, BACKEND / file)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


models = _load("plugin_remote-desktop_models", "models.py")
rr = _load("plugin_remote-desktop_router", "router.py")
svc = sys.modules["plugin_remote-desktop_service"]
RemoteAudit, RemoteDevice, RemoteSession = models.RemoteAudit, models.RemoteDevice, models.RemoteSession

from app.auth.deps import get_current_user  # noqa: E402
from app.db.models import User  # noqa: E402
from app.db.session import async_session, engine  # noqa: E402
from app.rate_limit import limiter  # noqa: E402

B = "/api/plugins/remote-desktop"

ADMIN = User(id="u-admin", username="admin", display_name="관리자", is_admin=True, is_active=True, email="a@x", token_version=0)
ALICE = User(id="u-alice", username="alice", display_name="앨리스", is_admin=False, is_active=True, email="al@x", token_version=0)
BOB = User(id="u-bob", username="bob", display_name="밥", is_admin=False, is_active=True, email="b@x", token_version=0)

_ip_counter = [0]


def _ip() -> str:
    _ip_counter[0] += 1
    return f"10.9.{_ip_counter[0] // 250}.{_ip_counter[0] % 250 + 1}"


_current: dict = {"user": None}


def _app():
    app = FastAPI()
    app.state.limiter = limiter
    app.add_exception_handler(RateLimitExceeded, lambda r, e: JSONResponse({"detail": "rate"}, status_code=429))
    app.include_router(rr.router, prefix=B)

    def _user():
        if _current["user"] is None:
            from fastapi import HTTPException
            raise HTTPException(401)
        return _current["user"]
    app.dependency_overrides[get_current_user] = _user
    return app


_APP = _app()


async def _req(user, db, method, url, ip=None, **kw):  # noqa: ARG001 — db 는 이전 호출 형태 유지용
    _current["user"] = user
    t = ASGITransport(app=_APP, client=(ip or _ip(), 1234))
    async with AsyncClient(transport=t, base_url="http://t") as c:
        return await c.request(method, B + url.replace("/api/remote", ""), **kw)


async def _fresh(db, model, key):
    db.expire_all()
    return await db.get(model, key)


@pytest.fixture()
async def db_session():
    from app.db.models import Base as CoreBase  # 플러그인이 조회하는 코어 테이블(users·system_settings)
    if _PG:
        # asyncpg 연결은 생성한 이벤트 루프에 종속된다 — 시험마다 루프가 바뀌므로 이전 루프의 연결을 폐기한다
        await engine.dispose(close=False)
    async with engine.begin() as conn:
        await conn.run_sync(CoreBase.metadata.create_all)
    await rr._ensure_tables()
    async with async_session() as s:
        # 세션 요청자·기기 소유자의 계정 상태를 서버가 다시 확인하므로 시험 사용자를 표에 넣는다(매번 활성으로 되돌림)
        for u in (ADMIN, ALICE, BOB):
            await s.merge(User(id=u.id, username=u.username, display_name=u.display_name, email=u.email,
                               is_admin=u.is_admin, is_active=True, token_version=0))
        await s.commit()
        yield s
    async with engine.begin() as conn:
        for t in reversed(models.PluginBase.metadata.sorted_tables):
            await conn.execute(t.delete())


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    from app.modules import registry
    monkeypatch.setitem(registry._module_states, "remote-desktop", True)
    monkeypatch.setattr(svc.settings, "livekit_api_key", "lk-key")
    monkeypatch.setattr(svc.settings, "livekit_api_secret", "lk-secret-0123456789-0123456789-abc")
    monkeypatch.setattr(rr.lk, "is_configured", lambda: True)
    rooms = {"created": [], "deleted": []}

    async def _create(name, empty_timeout=300, max_participants=10):
        rooms["created"].append(name)
        return {}

    async def _delete(name):
        rooms["deleted"].append(name)
    monkeypatch.setattr(rr.lk, "create_room", _create)
    monkeypatch.setattr(rr.lk, "delete_room", _delete)
    return rooms


def _claims(tok: str) -> dict:
    p = tok.split(".")[1]
    return json.loads(base64.urlsafe_b64decode(p + "=" * (-len(p) % 4)))


async def _register(db, user=ALICE, allow=True, unattended=False):
    r = await _req(user, db, "POST", "/api/remote/devices", json={"name": "내 PC", "platform": "win32"})
    assert r.status_code == 201, r.text
    dev = r.json()["device"]
    secret = r.json()["host_secret"]
    hdr = {"X-Remote-Host": f"{dev['id']}:{secret}"}
    if allow or unattended:
        r = await _req(user, db, "PATCH", f"/api/remote/devices/{dev['id']}", json={"allow_remote": allow, "unattended": unattended})
        assert r.status_code == 200
    r = await _req(None, db, "GET", "/api/remote/host/poll", headers=hdr)  # 온라인 표시
    assert r.status_code == 200
    return dev, hdr


# ── 기기 ──

async def test_register_and_host_auth(db_session):
    dev, hdr = await _register(db_session)
    row = await _fresh(db_session, RemoteDevice, dev["id"])
    assert row.host_secret_hash != hdr["X-Remote-Host"].split(":")[1]  # 원문 미저장
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers={"X-Remote-Host": f"{dev['id']}:wrong"})
    assert r.status_code == 401
    r = await _req(None, db_session, "GET", "/api/remote/host/poll")
    assert r.status_code == 401
    r = await _req(ALICE, db_session, "GET", "/api/remote/devices")
    assert [d["id"] for d in r.json()["devices"]] == [dev["id"]] and r.json()["devices"][0]["online"]


async def test_reregister_rotates_secret(db_session):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "내 PC", "platform": "win32"})
    assert r.json()["device"]["id"] == dev["id"]
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.status_code == 401  # 이전 비밀은 무효


async def test_connect_permissions(db_session):
    dev, _ = await _register(db_session)
    r = await _req(BOB, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 404  # 타 사용자 기기는 존재 여부도 노출되지 않음
    r = await _req(ADMIN, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 201  # 관리자는 요청 가능(동의는 호스트가 수행)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 409  # 이미 진행 중


async def test_connect_same_requester_replaces_own_session(db_session):
    """보는 쪽이 탭을 닫았다 다시 요청하면 자기 이전 세션을 끝내고 새로 받는다(남의 세션은 그대로 막는다)."""
    dev, _ = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 201
    first = r.json()["session"]["id"]
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 201
    assert r.json()["session"]["id"] != first
    old = await _fresh(db_session, RemoteSession, first)
    assert old.status == "ended" and old.end_reason == "replaced"
    r = await _req(ADMIN, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 409  # 다른 사람(관리자)은 진행 중 세션이 있으면 막힌다


async def test_replaced_session_is_reported_before_the_new_request(db_session):
    """이전 버전의 앱은 새 요청을 먼저 처리한다. 종료를 먼저 알리고 새 요청은 다음 폴링에서 전달해야 재접속을 거부하지 않는다."""
    dev, hdr = await _register(db_session)

    async def connect():
        return (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]

    async def poll(known):
        r = await _req(None, db_session, "GET", f"/api/remote/host/poll?known={known}", headers=hdr)
        return [(s["id"], s["status"]) for s in r.json()["sessions"]]

    first = await connect()
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{first}/decision", headers=hdr, json={"allow": True})
    assert await poll(f"{first}:pending") == [(first, "active")]
    second = await connect()
    assert await poll(f"{first}:active") == []
    assert await poll("") == [(second, "pending")]


async def test_connect_requires_allow_and_online(db_session):
    dev, hdr = await _register(db_session, allow=False)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 409 and "허용" in r.json()["detail"]
    await _req(ALICE, db_session, "PATCH", f"/api/remote/devices/{dev['id']}", json={"allow_remote": True})
    row = await _fresh(db_session, RemoteDevice, dev["id"])
    row.last_seen_at = svc.now() - timedelta(minutes=5)
    await db_session.commit()
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    assert r.status_code == 409 and "오프라인" in r.json()["detail"]


async def test_device_flow_tokens_and_end(db_session, _env):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    # 동의 전에는 뷰어 토큰 없음
    r = await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{sid}?token=1")
    assert r.json()["session"]["status"] == "pending" and "livekit" not in r.json()
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    s = r.json()["sessions"][0]
    assert s["id"] == sid and s["status"] == "pending" and s["requester_name"] == "앨리스" and s["auto_allow"] is False
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 200
    host = r.json()["livekit"]
    hc = _claims(host["token"])["video"]
    assert hc["canPublish"] is True and hc["canPublishSources"] == ["screen_share"] and hc["canPublishData"] is True
    assert hc.get("roomAdmin") in (None, False) and hc.get("roomCreate") in (None, False)
    assert host["peer_identity"] == svc.viewer_identity(sid)
    room = host["room"]
    assert room.startswith("rd-") and room in _env["created"]
    r = await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{sid}?token=1")
    v = r.json()["livekit"]
    vc = _claims(v["token"])["video"]
    assert vc.get("canPublish") in (None, False) and vc["canSubscribe"] is True and vc["canPublishData"] is True
    assert vc["room"] == room and _claims(v["token"])["sub"] == svc.viewer_identity(sid)
    # 관리자도 타 사용자의 세션 화면에는 접근 불가(요청자만 가능)
    r = await _req(ADMIN, db_session, "GET", f"/api/remote/sessions/{sid}?token=1")
    assert r.status_code == 403
    r = await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid}/end")
    assert r.json()["session"]["status"] == "ended" and room in _env["deleted"]
    r = await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{sid}?token=1")
    assert "livekit" not in r.json()  # 종료 후 토큰 재발급 없음
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 409


async def test_consent_timeout_and_deny(db_session):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    s = await _fresh(db_session, RemoteSession, sid)
    s.expires_at = svc.now() - timedelta(seconds=1)
    await db_session.commit()
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 409
    assert (await _fresh(db_session, RemoteSession, sid)).status == "expired"
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid2 = r.json()["session"]["id"]
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid2}/decision", headers=hdr, json={"allow": False})
    assert r.json()["session"]["status"] == "denied"


async def test_host_cannot_touch_other_device_session(db_session):
    dev, hdr = await _register(db_session)
    dev2, hdr2 = await _register(db_session, user=BOB)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr2, json={"allow": True})
    assert r.status_code == 404


async def test_unattended_flag_only_for_owner(db_session):
    dev, hdr = await _register(db_session, unattended=True)
    r = await _req(ADMIN, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.json()["sessions"][0]["auto_allow"] is False  # 관리자 요청은 항상 동의 필요
    await _req(ADMIN, db_session, "POST", f"/api/remote/sessions/{r.json()['sessions'][0]['id']}/end")
    await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.json()["sessions"][0]["auto_allow"] is True


async def test_revoke_kills_host_and_sessions(db_session):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    r = await _req(ALICE, db_session, "DELETE", f"/api/remote/devices/{dev['id']}")
    assert r.status_code == 200
    assert (await _fresh(db_session, RemoteSession, sid)).status == "ended"
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.status_code == 401


# ── 1회성 지원 ──

async def _code(db, ip=None):
    r = await _req(None, db, "POST", "/api/remote/support/code", ip=ip)
    assert r.status_code == 201, r.text
    j = r.json()
    return j, {"X-Remote-Support": f"{j['session_id']}:{j['host_secret']}"}


async def test_support_flow_one_time(db_session, _env):
    j, hdr = await _code(db_session)
    assert len(j["code"]) == 11 and j["code"][3] == "-"
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    assert row.code_hash and j["code"].replace("-", "") not in row.code_hash  # HMAC 만 저장
    r = await _req(None, db_session, "GET", "/api/remote/support/poll", headers=hdr)
    assert r.json()["session"]["status"] == "waiting_code"
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 201 and r.json()["session"]["status"] == "pending"
    # 동일 코드 재사용 불가
    r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 404
    r = await _req(None, db_session, "GET", "/api/remote/support/poll?since=waiting_code", headers=hdr)
    assert r.json()["session"]["requester_name"] == "밥" and r.json()["org_name"]
    r = await _req(None, db_session, "POST", "/api/remote/support/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 200 and _claims(r.json()["livekit"]["token"])["video"]["canPublishSources"] == ["screen_share"]
    r = await _req(BOB, db_session, "GET", f"/api/remote/sessions/{j['session_id']}?token=1")
    assert "livekit" in r.json()
    r = await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{j['session_id']}?token=1")
    assert r.status_code == 404  # 다른 회원은 조회 불가
    r = await _req(None, db_session, "POST", "/api/remote/support/end", headers=hdr)
    assert r.json()["session"]["status"] == "ended"


async def test_support_code_expiry_and_close(db_session):
    j, hdr = await _code(db_session)
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    row.expires_at = svc.now() - timedelta(seconds=1)
    await db_session.commit()
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 404
    j2, hdr2 = await _code(db_session)
    await _req(None, db_session, "POST", "/api/remote/support/end", headers=hdr2)  # 프로그램 종료
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j2["code"]})
    assert r.status_code == 404


async def test_support_secret_required(db_session):
    j, hdr = await _code(db_session)
    r = await _req(None, db_session, "GET", "/api/remote/support/poll", headers={"X-Remote-Support": f"{j['session_id']}:nope"})
    assert r.status_code == 401
    r = await _req(None, db_session, "POST", "/api/remote/support/decision", json={"allow": True})
    assert r.status_code == 401


async def test_support_code_rate_limit_per_ip(db_session):
    ip = "10.250.250.1"
    for _ in range(10):
        await _code(db_session, ip=ip)
    r = await _req(None, db_session, "POST", "/api/remote/support/code", ip=ip)
    assert r.status_code == 429


async def test_support_join_failure_lockout(db_session):
    for _ in range(rr.JOIN_FAIL_LIMIT):
        r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": "000-000-001"})
        assert r.status_code == 404
    j, _ = await _code(db_session)
    r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 429  # 올바른 코드여도 일시 차단


async def test_module_disabled_blocks_everything(db_session, monkeypatch):
    from app.modules import registry
    monkeypatch.setitem(registry._module_states, "remote-desktop", False)
    r = await _req(ALICE, db_session, "GET", "/api/remote/devices")
    assert r.status_code == 403
    r = await _req(None, db_session, "POST", "/api/remote/support/code")
    assert r.status_code == 403


async def test_audit_admin_only_and_recorded(db_session):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{sid}?token=1")
    await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid}/end")
    r = await _req(ALICE, db_session, "GET", "/api/remote/audit")
    assert r.status_code == 403
    r = await _req(ADMIN, db_session, "GET", f"/api/remote/audit?session_id={sid}")
    acts = [e["action"] for e in r.json()["events"]]
    for a in ("session.requested", "session.approved", "token.viewer", "session.ended"):
        assert a in acts, acts
    assert all(e["ip"] for e in r.json()["events"])


def test_code_helpers():
    c = svc.new_code()
    assert len(c) == 9 and c.isdigit()
    assert svc.normalize_code("123-456 789") == "123456789"
    assert svc.normalize_code("12345678") is None and svc.normalize_code("1234567890") is None
    assert svc.code_hash("123456789") != svc.code_hash("123456780")
    assert svc.format_code("123456789") == "123-456-789"


async def test_support_download_anonymous(db_session):
    r = await _req(None, db_session, "GET", "/api/remote/support/download")
    assert r.status_code == 404  # 아직 업로드 전
    p = rr._support_exe()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"MZ-test")
    try:
        r = await _req(None, db_session, "GET", "/api/remote/support/download")
        assert r.status_code == 200 and r.content == b"MZ-test"
        assert "RemoteSupport.exe" in r.headers.get("content-disposition", "")
    finally:
        p.unlink()


# ── 화면 보강분 ──

def _variant(code: str, i: int) -> str:
    """i 번째 자리만 변경한 코드(한 자리 차이 = 해당 코드를 대상으로 한 오류 입력)"""
    d = code.replace("-", "")
    return d[:i] + str((int(d[i]) + 1) % 10) + d[i + 1:]


async def test_code_burned_after_five_near_misses(db_session):
    j, hdr = await _code(db_session)
    for i in range(svc.MAX_CODE_ATTEMPTS):
        r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": _variant(j["code"], i)})
        assert r.status_code == 404 and r.json()["detail"]["code"] == "no_match"
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    assert row.status == "expired" and row.end_reason == "code_attempts" and row.code_hash is None
    r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 404  # 올바른 코드여도 이미 폐기됨
    r = await _req(None, db_session, "GET", "/api/remote/support/poll", headers=hdr)
    assert r.json()["session"]["status"] == "expired"  # 지원 프로그램도 폐기를 인지


async def test_four_near_misses_then_correct_code_works(db_session):
    j, _ = await _code(db_session)
    for i in range(svc.MAX_CODE_ATTEMPTS - 1):
        await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": _variant(j["code"], i)})
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 201


async def test_far_wrong_codes_do_not_burn(db_session):
    j, _ = await _code(db_session)
    d = j["code"].replace("-", "")
    far = "".join(str((int(c) + 5) % 10) for c in d)  # 모든 자리가 상이
    for _ in range(6):
        await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": far})
    assert (await _fresh(db_session, RemoteSession, j["session_id"])).status == "waiting_code"


async def test_join_error_codes_and_formats(db_session):
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": "48a-913-057"})
    assert r.status_code == 422 and r.json()["detail"]["code"] == "format"
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": "111-222-333"})
    assert r.json()["detail"]["code"] == "no_match" and "일치하는" in r.json()["detail"]["message"]
    j, _ = await _code(db_session)
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    row.expires_at = svc.now() - timedelta(seconds=1)
    await db_session.commit()
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.json()["detail"]["code"] == "expired" and "만료" in r.json()["detail"]["message"]
    # 공백·하이픈·붙여 쓰기 모두 허용
    for fmt in (lambda c: c.replace("-", " "), lambda c: c, lambda c: c.replace("-", "")):
        j, _ = await _code(db_session)
        r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": fmt(j["code"])})
        assert r.status_code == 201, (fmt(j["code"]), r.text)


async def test_device_sessions_owner_only(db_session):
    dev, hdr = await _register(db_session)
    r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid = r.json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid}/end")
    r = await _req(ADMIN, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    sid2 = r.json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid2}/decision", headers=hdr, json={"allow": False})
    r = await _req(ALICE, db_session, "GET", f"/api/remote/devices/{dev['id']}/sessions")
    assert r.status_code == 200
    ss = r.json()["sessions"]
    assert [s["status"] for s in ss] == ["denied", "ended"]
    assert ss[1]["requester_email"] == "al@x" and ss[1]["duration_s"] is not None and ss[0]["duration_s"] is None
    for other in (BOB, ADMIN):  # 타 사용자 기기 기록은 관리자도 이 API 로는 조회 불가(감사는 /audit)
        r = await _req(other, db_session, "GET", f"/api/remote/devices/{dev['id']}/sessions")
        assert r.status_code == 404
    r = await _req(ALICE, db_session, "GET", f"/api/remote/devices/{dev['id']}/sessions?limit=1")
    assert len(r.json()["sessions"]) == 1


async def test_rename_and_os_name(db_session):
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "PC", "platform": "win32", "os_name": "Windows 11"})
    dev = r.json()["device"]
    assert dev["os_name"] == "Windows 11"
    r = await _req(ALICE, db_session, "PATCH", f"/api/remote/devices/{dev['id']}", json={"name": "기완-데스크톱"})
    assert r.json()["device"]["name"] == "기완-데스크톱"
    r = await _req(BOB, db_session, "PATCH", f"/api/remote/devices/{dev['id']}", json={"name": "x"})
    assert r.status_code == 404


async def test_status_support_file_info_and_consent_fields(db_session):
    r = await _req(ALICE, db_session, "GET", "/api/remote/status")
    j = r.json()
    assert j["support_available"] is False and j["support_size"] is None and j["support_requirements"]
    assert j["org_domain"] == "localhost"
    p = rr._support_exe()
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(b"x" * 1234)
    try:
        j = (await _req(ALICE, db_session, "GET", "/api/remote/status")).json()
        assert j["support_available"] is True and j["support_size"] == 1234
    finally:
        p.unlink()
    # 동의 창에 사용할 요청자 이메일·조직 도메인이 호스트 폴링에 포함된다
    dev, hdr = await _register(db_session)
    await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.json()["sessions"][0]["requester_email"] == "al@x" and r.json()["org_domain"] == "localhost"


def test_neighbor_codes():
    n = svc.neighbor_codes("123456789")
    assert len(n) == 81 and len(set(n)) == 81 and "123456789" not in n
    assert all(sum(a != b for a, b in zip(c, "123456789")) == 1 for c in n)


# ── 감사 결함 재발 방지 ──

async def _set_user(db, uid: str, **kw):
    db.expire_all()
    u = await db.get(User, uid)
    for k, v in kw.items():
        setattr(u, k, v)
    await db.commit()


async def _audits(db, action: str, session_id: str | None = None) -> list:
    q = rr.select(RemoteAudit).where(RemoteAudit.action == action)
    if session_id:
        q = q.where(RemoteAudit.session_id == session_id)
    db.expire_all()
    return (await db.execute(q)).scalars().all()


async def test_viewer_cancel_during_host_approval_wins(db_session, monkeypatch, _env):
    """동의(허용)와 취소가 겹치면 먼저 커밋한 취소가 이긴다 — 끝난 세션이 active 로 되살아나지 않는다."""
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    orig = rr._host_session

    async def racing(db, d, session_id):
        s = await orig(db, d, session_id)  # 호스트 요청이 pending 을 읽은 직후
        r = await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid}/end")  # 뷰어가 취소
        assert r.json()["session"]["status"] == "ended"
        return s
    monkeypatch.setattr(rr, "_host_session", racing)
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 409 and "livekit" not in r.json()
    row = await _fresh(db_session, RemoteSession, sid)
    assert row.status == "ended" and row.end_reason == "viewer_end" and row.room is None
    assert _env["created"] == []  # 방도 만들지 않는다
    monkeypatch.setattr(rr, "_host_session", orig)
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.json()["sessions"] == []


@pytest.mark.skipif(_PG, reason="다른 연결의 커밋을 sqlite3 동기 연결로 흉내 낸다(PostgreSQL 은 test_pg_* 가 맡는다)")
async def test_expiry_during_support_approval_wins(db_session, monkeypatch):
    j, hdr = await _code(db_session)
    await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    orig = rr._livekit_ready

    def expire_now():
        orig()
        import sqlite3  # 다른 연결이 마감을 커밋한 상황(동기 연결로 즉시 반영)
        con = sqlite3.connect(os.environ["DATABASE_URL"].split("///", 1)[1])
        con.execute("UPDATE plugin_remote_sessions SET status='expired', end_reason='pending_timeout' WHERE id=?",
                    (j["session_id"],))
        con.commit()
        con.close()
    monkeypatch.setattr(rr, "_livekit_ready", expire_now)
    r = await _req(None, db_session, "POST", "/api/remote/support/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 409
    assert (await _fresh(db_session, RemoteSession, j["session_id"])).status == "expired"


async def test_concurrent_code_join_only_one_wins(db_session, monkeypatch):
    """같은 코드를 두 회원이 동시에 넣으면 먼저 커밋한 한 명만 들어가고 다른 쪽은 만료 응답을 받는다."""
    j, hdr = await _code(db_session)
    orig = rr._expire_if_due
    fired = {"n": 0}

    async def racing(db, s, request=None):
        await orig(db, s, request)
        if fired["n"] == 0 and s.kind == "support":
            fired["n"] = 1
            r = await _req(ALICE, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
            assert r.status_code == 201
    monkeypatch.setattr(rr, "_expire_if_due", racing)
    r = await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "expired"
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    assert row.requester_id == ALICE.id and row.status == "pending" and row.code_hash is None
    assert len(await _audits(db_session, "support.joined", j["session_id"])) == 1
    monkeypatch.setattr(rr, "_expire_if_due", orig)
    r = await _req(None, db_session, "GET", "/api/remote/support/poll?since=waiting_code", headers=hdr)
    assert r.json()["session"]["requester_name"] == "앨리스"  # 동의 창 요청자 = 토큰 받을 사람


async def test_second_active_on_same_device_refused(db_session):
    """같은 기기에 pending 이 둘 있어도(옛 경합으로 생긴 경우) 둘째 허용은 거절된다."""
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    s2 = RemoteSession(kind="device", device_id=dev["id"], requester_id=ADMIN.id, requester_name="관리자",
                       status="pending", expires_at=svc.now() + svc.CONSENT_TTL)
    db_session.add(s2)
    await db_session.commit()
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 200
    r = await _req(None, db_session, "POST", f"/api/remote/host/sessions/{s2.id}/decision", headers=hdr, json={"allow": True})
    assert r.status_code == 409
    row = await _fresh(db_session, RemoteSession, s2.id)
    assert row.status == "denied" and row.end_reason == "busy"


async def test_connect_locks_device_row(db_session, monkeypatch):
    """접속 요청은 기기 행을 잠근(FOR UPDATE) 뒤 진행 중 세션을 센다."""
    dev, _ = await _register(db_session)
    seen = []
    from sqlalchemy import event
    from sqlalchemy.dialects import postgresql

    def capture(conn, cursor, statement, params, context, executemany):  # noqa: ARG001
        if context is not None and getattr(context, "compiled", None) is not None:
            st = context.compiled.statement
            if getattr(st, "_for_update_arg", None) is not None:
                seen.append(str(st.compile(dialect=postgresql.dialect())))
    event.listen(engine.sync_engine, "before_cursor_execute", capture)
    try:
        r = await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    finally:
        event.remove(engine.sync_engine, "before_cursor_execute", capture)
    assert r.status_code == 201
    assert any("plugin_remote_devices" in q and "FOR UPDATE" in q for q in seen), seen


async def test_same_hostname_two_installs_do_not_fight(db_session):
    a = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                   json={"name": "PC", "platform": "win32", "install_id": "aaaaaaaa-1111"})
    b = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                   json={"name": "PC", "platform": "win32", "install_id": "bbbbbbbb-2222"})
    assert a.status_code == b.status_code == 201
    assert a.json()["device"]["id"] != b.json()["device"]["id"]
    for r in (a, b):
        hdr = {"X-Remote-Host": f"{r.json()['device']['id']}:{r.json()['host_secret']}"}
        assert (await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)).status_code == 200
    # 같은 설치본의 재등록은 자기 행만 교체한다
    a2 = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                    json={"name": "PC", "platform": "win32", "install_id": "aaaaaaaa-1111"})
    assert a2.json()["device"]["id"] == a.json()["device"]["id"]
    hdr_b = {"X-Remote-Host": f"{b.json()['device']['id']}:{b.json()['host_secret']}"}
    assert (await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr_b)).status_code == 200


async def test_legacy_row_adopted_by_install_id(db_session):
    old = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "PC", "platform": "win32"})
    new = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                     json={"name": "PC", "platform": "win32", "install_id": "cccccccc-3333"})
    assert new.json()["device"]["id"] == old.json()["device"]["id"]
    row = await _fresh(db_session, RemoteDevice, old.json()["device"]["id"])
    assert row.install_id == "cccccccc-3333"


async def test_duplicate_rows_do_not_break_registration(db_session):
    for _ in range(2):  # 옛 경합으로 생긴 (소유자, 이름, 플랫폼) 중복 행
        db_session.add(RemoteDevice(owner_id=ALICE.id, name="PC", platform="win32", host_secret_hash=svc.sha256("x")))
    await db_session.commit()
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "PC", "platform": "win32"})
    assert r.status_code == 201, r.text


async def test_rename_clash_conflict(db_session):
    a = (await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "A", "platform": "win32"})).json()["device"]
    await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "B", "platform": "win32"})
    r = await _req(ALICE, db_session, "PATCH", f"/api/remote/devices/{a['id']}", json={"name": "B"})
    assert r.status_code == 409
    r = await _req(ALICE, db_session, "PATCH", f"/api/remote/devices/{a['id']}", json={"name": "A"})
    assert r.status_code == 200  # 자기 이름 그대로는 충돌 아님


async def test_reap_cleans_unread_sessions(db_session, _env):
    j, _ = await _code(db_session)  # 지원 프로그램이 끝내기 호출 없이 사라짐
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    for k in (j["session_id"], sid):
        row = await _fresh(db_session, RemoteSession, k)
        row.expires_at = svc.now() - timedelta(seconds=5)
        await db_session.commit()
    room = (await _fresh(db_session, RemoteSession, sid)).room
    async with rr.async_session() as db:
        assert await rr.reap(db) == 2
    w = await _fresh(db_session, RemoteSession, j["session_id"])
    assert w.status == "expired" and w.end_reason == "waiting_code_timeout" and w.code_hash is None
    a = await _fresh(db_session, RemoteSession, sid)
    assert a.status == "ended" and a.end_reason == "host_lost" and a.ended_at is not None
    assert room in _env["deleted"]
    assert await _audits(db_session, "session.expired", j["session_id"])
    assert await _audits(db_session, "session.ended", sid)
    async with rr.async_session() as db:
        assert await rr.reap(db) == 0  # 다시 돌려도 중복 처리 없음


async def test_reap_keeps_live_heartbeat(db_session):
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    async with rr.async_session() as db:
        assert await rr.reap(db) == 0
    assert (await _fresh(db_session, RemoteSession, sid)).status == "active"


async def test_revoked_device_not_revived_by_auto_reregister(db_session):
    dev, hdr = await _register(db_session, unattended=True)
    r = await _req(ADMIN, db_session, "DELETE", f"/api/remote/devices/{dev['id']}")
    assert r.status_code == 200
    # 앱의 자동 재등록(401 뒤) — 되살리지 않는다
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "내 PC", "platform": "win32"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "device_revoked"
    row = await _fresh(db_session, RemoteDevice, dev["id"])
    assert row.revoked_at is not None and row.allow_remote is False
    assert (await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)).status_code == 401
    r = await _req(ALICE, db_session, "GET", "/api/remote/devices")
    assert r.json()["devices"] == []
    # 사용자가 직접 다시 켜면 새 기기로, 허용·무인 접속은 꺼진 채 시작
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "내 PC", "platform": "win32", "reenable": True})
    assert r.status_code == 201
    d = r.json()["device"]
    assert d["id"] != dev["id"] and d["allow_remote"] is False and d["unattended"] is False
    assert await _audits(db_session, "device.reenabled")


async def test_revoked_install_id_not_revived(db_session):
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                   json={"name": "PC", "platform": "win32", "install_id": "dddddddd-4444"})
    did = r.json()["device"]["id"]
    await _req(ALICE, db_session, "DELETE", f"/api/remote/devices/{did}")
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                   json={"name": "다른이름", "platform": "win32", "install_id": "dddddddd-4444"})
    assert r.status_code == 409


async def test_requester_deactivated_ends_session(db_session, _env):
    dev, hdr = await _register(db_session)
    # 남의 기기에 요청할 수 있는 관리자를 요청자로 시험
    sid = (await _req(ADMIN, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    room = (await _fresh(db_session, RemoteSession, sid)).room
    await _set_user(db_session, ADMIN.id, is_active=False)
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.status_code == 200 and r.json()["sessions"] == []
    row = await _fresh(db_session, RemoteSession, sid)
    assert row.status == "ended" and row.end_reason == "requester_inactive" and room in _env["deleted"]


async def test_requester_loses_group_grant_ends_session(db_session, monkeypatch):
    j, hdr = await _code(db_session)
    await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    await _req(None, db_session, "POST", "/api/remote/support/decision", headers=hdr, json={"allow": True})
    from app.groups import service as gs

    async def deny(db, user_id, module_id, is_admin=False):  # noqa: ARG001
        return user_id != BOB.id
    monkeypatch.setattr(gs, "user_can_access", deny)
    async with rr.async_session() as db:
        assert await rr.reap(db) == 1
    row = await _fresh(db_session, RemoteSession, j["session_id"])
    assert row.status == "ended" and row.end_reason == "requester_inactive"


async def test_owner_deactivated_host_refused(db_session):
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _set_user(db_session, ALICE.id, is_active=False)
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.status_code == 403
    assert (await _fresh(db_session, RemoteSession, sid)).end_reason == "owner_inactive"


async def test_module_disable_ends_live_sessions(db_session, monkeypatch, _env):
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    j, _ = await _code(db_session)
    async with rr.async_session() as db:
        await rr.on_disable(db)
    for k in (sid, j["session_id"]):
        row = await _fresh(db_session, RemoteSession, k)
        assert row.status == "ended" and row.end_reason == "module_disabled"
    # 다른 워커: 주기 정리도 모듈이 꺼져 있으면 모두 끝낸다
    from app.modules import registry
    sid2 = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    monkeypatch.setitem(registry._module_states, "remote-desktop", False)
    async with rr.async_session() as db:
        assert await rr.reap(db) == 1
    assert (await _fresh(db_session, RemoteSession, sid2)).end_reason == "module_disabled"


async def test_active_session_max_duration(db_session):
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    row = await _fresh(db_session, RemoteSession, sid)
    row.started_at = svc.now() - svc.ACTIVE_MAX - timedelta(minutes=1)
    await db_session.commit()
    r = await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)
    assert r.json()["sessions"] == []
    assert (await _fresh(db_session, RemoteSession, sid)).end_reason == "max_duration"


async def test_admin_paths_skip_stepup_for_plugin_api(db_session, monkeypatch):
    """플러그인 자체 API 는 재인증 없이 관리자 여부만 판정한다(admin_guard._NO_STEPUP).
    관리자가 아니면 관리자 분기는 계속 차단된다."""
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    from fastapi import HTTPException
    from app.auth import stepup
    calls = []

    async def need_mfa(request, db, user, admin_scope=False):  # noqa: ARG001
        calls.append(user.id)
        raise HTTPException(403, "재인증 필요", headers={"X-Stepup-Required": "1"})
    monkeypatch.setattr(stepup, "require_recent_mfa_for", need_mfa)
    r = await _req(ADMIN, db_session, "GET", "/api/remote/devices?all=1")
    assert r.status_code == 200
    r = await _req(ADMIN, db_session, "GET", f"/api/remote/sessions/{sid}")
    assert r.status_code == 200
    r = await _req(BOB, db_session, "GET", "/api/remote/devices?all=1")
    assert all(d["id"] != dev["id"] for d in r.json().get("devices", []))  # 관리자가 아니면 남의 기기가 안 보인다
    assert (await _fresh(db_session, RemoteSession, sid)).status == "pending"
    assert (await _fresh(db_session, RemoteDevice, dev["id"])).revoked_at is None


async def test_added_column_migration(db_session):
    """1.1.0 의 테이블(install_id 열 없음)에 _ensure_tables 가 열을 추가한다. 다시 실행해도 변경이 없다."""
    from sqlalchemy import text as sql
    async with engine.begin() as conn:
        await conn.execute(sql("DROP TABLE plugin_remote_devices"))
        await conn.execute(sql(
            "CREATE TABLE plugin_remote_devices (id VARCHAR(36) PRIMARY KEY, owner_id VARCHAR(36), name VARCHAR(100), "
            "platform VARCHAR(32), os_name VARCHAR(64), allow_remote BOOLEAN, unattended BOOLEAN, "
            "host_secret_hash VARCHAR(64), created_at TIMESTAMP, last_seen_at TIMESTAMP, revoked_at TIMESTAMP)"))
    for _ in range(2):
        rr._tables_ready = False
        await rr._ensure_tables()
    async with engine.begin() as conn:
        cols = await conn.run_sync(lambda c: {x["name"] for x in rr.sa_inspect(c).get_columns("plugin_remote_devices")})
    assert "install_id" in cols
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices",
                   json={"name": "PC", "platform": "win32", "install_id": "eeeeeeee-5555"})
    assert r.status_code == 201


async def test_room_closed_only_after_commit(db_session, monkeypatch, _env):
    """LiveKit 방 닫기(네트워크 왕복)는 종료를 커밋한 뒤에 한다 — 행 잠금을 쥔 채 기다리지 않는다."""
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    seen = []

    async def _delete(name):
        async with rr.async_session() as other:  # 다른 연결에서 보이면 이미 커밋된 것
            seen.append((name, (await other.get(RemoteSession, sid)).status))
    monkeypatch.setattr(rr.lk, "delete_room", _delete)
    row = await _fresh(db_session, RemoteSession, sid)
    row.expires_at = svc.now() - timedelta(seconds=5)
    await db_session.commit()
    async with rr.async_session() as db:
        assert await rr.reap(db) == 1
    assert seen == [(row.room, "ended")]
    # 뷰어 종료 경로도 같다
    sid2 = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid2}/decision", headers=hdr, json={"allow": True})
    room2 = (await _fresh(db_session, RemoteSession, sid2)).room
    seen.clear()

    async def _delete2(name):
        async with rr.async_session() as other:
            seen.append((name, (await other.get(RemoteSession, sid2)).status))
    monkeypatch.setattr(rr.lk, "delete_room", _delete2)
    assert (await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid2}/end")).status_code == 200
    assert seen == [(room2, "ended")]


async def test_reaper_started_by_request_and_startup_does_not_block(db_session, monkeypatch):
    """모듈이 꺼진 채 기동한 워커도 첫 요청에서 주기 정리를 띄운다. on_startup 은 정리를 기다리지 않는다."""
    import asyncio
    old = rr._reaper_task
    if old is not None and not old.done():
        old.cancel()
    rr._reaper_task = None
    try:
        await _req(ALICE, db_session, "GET", "/api/remote/devices")
        t = rr._reaper_task
        assert t is not None and not t.done() and t.get_loop() is asyncio.get_running_loop()
        await rr.on_startup(None)
        assert rr._reaper_task is t  # 이미 돌고 있으면 새로 띄우지 않는다
        t.cancel()
        rr._reaper_task = None

        called = []

        async def _reap(db):  # noqa: ARG001
            called.append(1)
            return 0
        monkeypatch.setattr(rr, "reap", _reap)
        await rr.on_startup(None)
        assert called == []  # 기동 훅 자체는 정리를 기다리지 않는다
        for _ in range(50):
            if called:
                break
            await asyncio.sleep(0.02)
        assert called  # 첫 정리는 곧바로 백그라운드에서
    finally:
        if rr._reaper_task is not None:
            rr._reaper_task.cancel()
        rr._reaper_task = None


# ── 구버전 앱(0.5.6)과의 조합 ──

async def _support_active(db, heartbeat: bool | None):
    r = await _req(None, db, "POST", "/api/remote/support/code")
    c = r.json()
    hdr = {"X-Remote-Support": f"{c['session_id']}:{c['host_secret']}"}
    assert (await _req(ALICE, db, "POST", "/api/remote/support/join", json={"code": c["code"]})).status_code == 201
    body = {"allow": True} if heartbeat is None else {"allow": True, "heartbeat": heartbeat}
    r = await _req(None, db, "POST", "/api/remote/support/decision", headers=hdr, json=body)
    assert r.status_code == 200, r.text
    return c["session_id"], hdr


async def test_support_program_056_not_ended_by_heartbeat_deadline(db_session, monkeypatch):
    """0.5.6 의 지원 프로그램은 연결 후 폴링하지 않는다 — 90초 하트비트 만료를 적용하지 않고 최대 지속 시간만 적용한다."""
    old, _ = await _support_active(db_session, None)
    new, _ = await _support_active(db_session, True)
    real = svc.now
    monkeypatch.setattr(svc, "now", lambda: real() + timedelta(minutes=10))
    async with rr.async_session() as db:
        assert await rr.reap(db) == 1
    assert (await _fresh(db_session, RemoteSession, old)).status == "active"
    assert (await _fresh(db_session, RemoteSession, new)).end_reason == "host_lost"
    # 뷰어의 상태 조회로도 종료되지 않는다
    r = await _req(ALICE, db_session, "GET", f"/api/remote/sessions/{old}")
    assert r.json()["session"]["status"] == "active"
    monkeypatch.setattr(svc, "now", lambda: real() + svc.ACTIVE_MAX + timedelta(minutes=1))
    async with rr.async_session() as db:
        await rr.reap(db)
    assert (await _fresh(db_session, RemoteSession, old)).status == "ended"


async def test_desktop_056_register_and_revoked(db_session):
    """0.5.6 은 install_id·reenable 을 전송하지 않는다 — 등록과 재등록은 동작하고, 해지된 기기는 스스로 복원하지 못한다."""
    dev, _ = await _register(db_session)
    again, hdr = await _register(db_session)
    assert again["id"] == dev["id"]
    assert (await _req(ALICE, db_session, "DELETE", f"/api/remote/devices/{dev['id']}")).status_code == 200
    assert (await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)).status_code == 401
    r = await _req(ALICE, db_session, "POST", "/api/remote/devices", json={"name": "내 PC", "platform": "win32"})
    assert r.status_code == 409 and r.json()["detail"]["code"] == "device_revoked"


# ── 다른 사용자의 기기·세션 ──

async def test_other_user_cannot_use_device_or_session(db_session):
    """다른 사용자의 기기와 세션은 존재하지 않는 것과 같은 404 로 응답하고 상태가 변경되지 않는다."""
    dev, hdr = await _register(db_session)
    d = f"/api/remote/devices/{dev['id']}"
    for method, url, body in (("PATCH", d, {"allow_remote": False}), ("DELETE", d, None), ("GET", f"{d}/sessions", None),
                              ("POST", f"{d}/connect", None)):
        r = await _req(BOB, db_session, method, url, **({"json": body} if body else {}))
        assert r.status_code == 404, (method, url, r.text)
    # 관리자도 다른 사용자의 기기 설정과 접속 기록은 사용할 수 없다
    assert (await _req(ADMIN, db_session, "PATCH", d, json={"unattended": True})).status_code == 404
    assert (await _req(ADMIN, db_session, "GET", f"{d}/sessions")).status_code == 404
    sid = (await _req(ALICE, db_session, "POST", f"{d}/connect")).json()["session"]["id"]
    s = f"/api/remote/sessions/{sid}"
    assert (await _req(BOB, db_session, "GET", f"{s}?token=1")).status_code == 404
    assert (await _req(BOB, db_session, "POST", f"{s}/end")).status_code == 404
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    # 관리자는 세션을 종료할 수 있으나 화면에는 들어갈 수 없다
    assert (await _req(ADMIN, db_session, "GET", f"{s}?token=1")).status_code == 403
    row = await _fresh(db_session, RemoteSession, sid)
    assert row.status == "active"
    assert (await _fresh(db_session, RemoteDevice, dev["id"])).allow_remote is True


# ── 계정 삭제 ──

async def test_user_delete_hooks(db_session, _env):
    """계정 삭제: 기기와 접속 기록을 삭제하고, 진행 중인 세션의 방은 커밋 후에만 닫는다. 롤백하면 유지된다."""
    import asyncio
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    await _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True})
    other, _ = await _register(db_session, user=BOB)
    room = (await _fresh(db_session, RemoteSession, sid)).room
    async with rr.async_session() as db:
        assert await rr.user_data_count(db, ALICE.id) == {
            "plugin_remote_devices.owner_id": 1, "plugin_remote_sessions.requester_id": 1}
        await rr.on_user_delete(db, ALICE.id)
        await db.rollback()
    await asyncio.sleep(0.05)
    assert _env["deleted"] == []
    assert (await _fresh(db_session, RemoteSession, sid)).status == "active"
    await db_session.commit()
    async with rr.async_session() as db:
        await rr.on_user_delete(db, ALICE.id)
        await db.commit()
    for _ in range(100):
        if _env["deleted"]:
            break
        await asyncio.sleep(0.02)
    assert _env["deleted"] == [room]
    assert await _fresh(db_session, RemoteSession, sid) is None
    assert await _fresh(db_session, RemoteDevice, dev["id"]) is None
    assert await _fresh(db_session, RemoteDevice, other["id"]) is not None
    assert (await db_session.scalar(rr.select(rr.func.count()).select_from(RemoteAudit).where(RemoteAudit.session_id == sid))) >= 1
    # 삭제된 계정의 앱은 인증에 실패한다
    assert (await _req(None, db_session, "GET", "/api/remote/host/poll", headers=hdr)).status_code == 401



@pytest.mark.skipif(not _PG, reason="실제 행 잠금은 PostgreSQL 에서만 재현된다")
@pytest.mark.parametrize("other,expected", [(ADMIN, [201, 409]), (ALICE, [201, 201])])
async def test_pg_concurrent_connect_one_pending(db_session, monkeypatch, other, expected):
    """두 접속 요청이 겹쳐도 pending 은 하나이다. 다른 요청자는 거부되고, 같은 요청자의 나중 요청은 앞의 요청을 대체한다."""
    import asyncio
    dev, _ = await _register(db_session)
    orig = rr._audit
    first = asyncio.Event()

    async def slow_audit(db, request, action, **kw):
        await orig(db, request, action, **kw)
        if action == "session.requested" and not first.is_set():
            first.set()
            await asyncio.sleep(0.5)  # 기기 행 잠금을 쥔 채 커밋을 늦춘다
    monkeypatch.setattr(rr, "_audit", slow_audit)

    async def second():
        await first.wait()
        return await _req(other, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")
    r1, r2 = await asyncio.gather(_req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect"), second())
    assert [r1.status_code, r2.status_code] == expected, (r1.text, r2.text)
    db_session.expire_all()
    if other is ALICE:
        assert (await db_session.get(RemoteSession, r1.json()["session"]["id"])).end_reason == "replaced"
    n = await db_session.scalar(rr.select(rr.func.count()).select_from(RemoteSession).where(
        RemoteSession.device_id == dev["id"], RemoteSession.status == "pending"))
    assert n == 1


@pytest.mark.skipif(not _PG, reason="실제 행 잠금은 PostgreSQL 에서만 재현된다")
async def test_pg_concurrent_join_one_winner(db_session, monkeypatch):
    """같은 코드를 동시에 넣으면 조건부 UPDATE 로 한 요청만 이긴다(READ COMMITTED 재평가)."""
    import asyncio
    j, _ = await _code(db_session)
    orig = rr._transition
    first = asyncio.Event()

    async def slow_transition(db, s, from_status, *conds, **values):
        ok = await orig(db, s, from_status, *conds, **values)
        if from_status == "waiting_code" and values.get("status") == "pending" and not first.is_set():
            first.set()
            await asyncio.sleep(0.5)  # 행 잠금을 쥔 채 커밋을 늦춘다 — 둘째 UPDATE 는 기다렸다 재평가한다
        return ok
    monkeypatch.setattr(rr, "_transition", slow_transition)

    async def second():
        await first.wait()
        return await _req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]})
    r1, r2 = await asyncio.gather(_req(BOB, db_session, "POST", "/api/remote/support/join", json={"code": j["code"]}), second())
    codes = sorted([r1.status_code, r2.status_code])
    assert codes[0] == 201 and codes[1] != 201, (r1.text, r2.text)
    assert len(await _audits(db_session, "support.joined", j["session_id"])) == 1


@pytest.mark.skipif(not _PG, reason="실제 행 잠금은 PostgreSQL 에서만 재현된다")
async def test_pg_viewer_end_during_approval_wins(db_session, monkeypatch):
    """호스트가 허용하는 사이 뷰어가 취소를 커밋하면 허용이 종료를 덮어쓰지 않는다(조건부 전이 → 409)."""
    import asyncio
    dev, hdr = await _register(db_session)
    sid = (await _req(ALICE, db_session, "POST", f"/api/remote/devices/{dev['id']}/connect")).json()["session"]["id"]
    orig = rr._activate
    reached, ended = asyncio.Event(), asyncio.Event()

    async def gated(db, s):
        reached.set()
        await ended.wait()  # pending 을 읽은 뒤, 전이 직전에 다른 연결의 종료 커밋을 기다린다
        return await orig(db, s)
    monkeypatch.setattr(rr, "_activate", gated)

    async def viewer_end():
        await reached.wait()
        r = await _req(ALICE, db_session, "POST", f"/api/remote/sessions/{sid}/end")
        ended.set()
        return r
    rd, re_ = await asyncio.gather(
        _req(None, db_session, "POST", f"/api/remote/host/sessions/{sid}/decision", headers=hdr, json={"allow": True}),
        viewer_end())
    assert re_.status_code == 200 and rd.status_code == 409, (rd.text, re_.text)
    row = await _fresh(db_session, RemoteSession, sid)
    assert row.status == "ended" and row.end_reason == "viewer_end" and row.room is None
