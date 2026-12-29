"""/git/ 공개 범위 관문(app/git/gate.py) — Git 공개 설정=비공개이면 익명 열람을 차단한다."""

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from starlette.requests import Request

import app.groups.models  # noqa: F401
from app.db.models import Base, SystemSetting, User
from app.git import gate

UID_A = "11111111-1111-4111-8111-111111111111"


@pytest.fixture()
async def db():
    eng = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    maker = async_sessionmaker(eng, class_=AsyncSession, expire_on_commit=False)
    async with maker() as s:
        s.add(User(id=UID_A, username="alice", email="a@x.test", password_hash="x"))
        await s.commit()
        yield s
    await eng.dispose()


def _gate_req(uri, headers=None, cookies=None):
    h = [(b"x-original-uri", uri.encode())]
    for k, v in (headers or {}).items():
        h.append((k.lower().encode(), v.encode()))
    if cookies:
        h.append((b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode()))
    return Request({"type": "http", "method": "GET", "path": "/api/internal/git/gate", "query_string": b"",
                    "headers": h, "client": ("10.0.0.1", 1), "server": ("t", 80), "scheme": "http"})


async def test_gate_private_blocks_anonymous_enumeration(db, monkeypatch):
    gate.reset_caches()
    for uri in ("/git/explore/users", "/git/api/v1/users/search?q=", "/git/api/v1/repos/search", "/git/boss/site"):
        assert await gate.allowed(_gate_req(uri), db) is False, uri
    for uri in ("/git/user/login", "/git/user/oauth2/workspace/callback?code=x", "/git/assets/css/index.css",
                "/git/api/actions/runner.v1.RunnerService/FetchTask"):
        assert await gate.allowed(_gate_req(uri), db) is True, uri
    # 토큰·기본 인증은 Gitea 에서 실제로 유효할 때만(아래 test_gate_authorization_is_verified)
    _mock_gate_gitea(monkeypatch)
    assert await gate.allowed(_gate_req("/git/api/v1/user", {"Authorization": "token good"}), db) is True
    # 공개 저장소 익명 clone 은 기본 허용, 끄면 막힌다
    assert await gate.allowed(_gate_req("/git/boss/site.git/info/refs?service=git-upload-pack"), db) is True
    db.add(SystemSetting(key="general.git_anon_clone", value="false"))
    await db.commit()
    gate.reset_caches()
    assert await gate.allowed(_gate_req("/git/boss/site.git/info/refs?service=git-upload-pack"), db) is False


def _mock_gate_gitea(monkeypatch, seen=None):
    """관문의 Gitea 확인(/api/v1/user) 모사 — token good 은 200, token noscope 는 범위 부족 403, 나머지는 401."""
    def handler(req):
        if seen is not None:
            seen.append(req.headers.get("authorization"))
        a = req.headers.get("authorization", "")
        if a == "token good":
            return httpx.Response(200, json={"login": "u"})
        if a == "token noscope":
            return httpx.Response(403, json={"message": "token does not have at least one of required scope(s), required=[read:user]"})
        return httpx.Response(401, json={"message": "invalid"})
    real_client = httpx.AsyncClient

    def client_factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **kw)
    monkeypatch.setattr(gate.httpx, "AsyncClient", client_factory)


async def test_gate_authorization_is_verified(db, monkeypatch):
    """Authorization 헤더만으로 통과하지 않는다 — 웹 경로는 대상 아님, API·git HTTP 는 Gitea 에서 유효할 때만."""
    gate.reset_caches()
    seen: list = []
    _mock_gate_gitea(monkeypatch, seen)
    # 웹 경로: Gitea 가 Authorization 을 보지 않는다 — 어떤 값이든 통과시키지 않는다
    for v in ("x", "Basic Zm9vOmJhcg==", "token good"):
        assert await gate.allowed(_gate_req("/git/explore/users", {"Authorization": v}), db) is False, v
    assert seen == []
    # API: 풀 수 없는 값·틀린 값은 거절, 유효한 토큰·범위만 부족한 토큰은 허용
    for v in ("x", "Basic !!!", "token bad"):
        assert await gate.allowed(_gate_req("/git/api/v1/users/search?q=", {"Authorization": v}), db) is False, v
    assert await gate.allowed(_gate_req("/git/api/v1/users/search?q=", {"Authorization": "token good"}), db) is True
    assert await gate.allowed(_gate_req("/git/api/v1/repos/a/b", {"Authorization": "token noscope"}), db) is True
    # git HTTP(익명 clone 끔): 자격 증명이 유효할 때만
    db.add(SystemSetting(key="general.git_anon_clone", value="false"))
    await db.commit()
    gate.reset_caches()
    u = "/git/boss/site.git/info/refs?service=git-upload-pack"
    assert await gate.allowed(_gate_req(u, {"Authorization": "Basic !!!"}), db) is False
    assert await gate.allowed(_gate_req(u, {"Authorization": "token good"}), db) is True
    # 같은 값은 짧게 캐시한다
    n = len(seen)
    assert await gate.allowed(_gate_req(u, {"Authorization": "token good"}), db) is True
    assert len(seen) == n


async def test_gate_release_download_takes_verified_token(db, monkeypatch):
    """Gitea 가 토큰을 받는 웹 경로(릴리스 첨부·raw·첨부 파일)는 유효한 토큰이면 통과 — 앱 자체 업데이트."""
    gate.reset_caches()
    _mock_gate_gitea(monkeypatch)
    for uri in ("/git/boss/app/releases/download/v1.0/app.apk", "/git/boss/app/raw/branch/main/x",
                "/git/attachments/0123abcd", "/git/boss/app/archive/main.zip"):
        assert await gate.allowed(_gate_req(uri, {"Authorization": "token good"}), db) is True, uri
        assert await gate.allowed(_gate_req(uri, {"Authorization": "token bad"}), db) is False, uri
        assert await gate.allowed(_gate_req(uri), db) is False, uri
    # 그 밖의 웹 화면은 여전히 토큰으로 열리지 않는다
    assert await gate.allowed(_gate_req("/git/boss/app/releases", {"Authorization": "token good"}), db) is False


async def test_gate_rejects_encoded_dot_segments(db):
    """원문 경로의 인코딩된 점 구간으로 열린 접두어를 모사 내는 우회를 막는다."""
    gate.reset_caches()
    for uri in ("/git/assets/%2e%2e/explore/users", "/git/user/login/%2E%2E/%2E%2E/api/v1/users/search?q=",
                "/git/user/login/%252e%252e/explore/users", "/git/api/actions/./../v1/users/search",
                "/git/boss/site.git/info/refs/%2e%2e/%2e%2e/%2e%2e/explore/users"):
        assert await gate.allowed(_gate_req(uri), db) is False, uri
    # info/refs 뒤에 다른 경로를 붙여 익명 clone 허용을 빌리지 못한다
    assert await gate.allowed(_gate_req("/git/boss/site/info/refs/x"), db) is False


async def test_gate_public_allows_everything(db):
    db.add(SystemSetting(key="general.git_visibility", value="public"))
    await db.commit()
    gate.reset_caches()
    assert await gate.allowed(_gate_req("/git/explore/users"), db) is True


async def test_gate_sessions(db, monkeypatch):
    gate.reset_caches()
    import app.auth.deps as deps

    async def verify(_db, data):
        if data.get("user_id") != UID_A:
            raise deps.SessionInvalid()
        return None
    monkeypatch.setattr(deps, "verify_session_data", verify)
    good = deps.signer.dumps({"user_id": UID_A, "sid": "s", "tv": 0})
    bad = deps.signer.dumps({"user_id": "nobody", "sid": "s", "tv": 0})
    assert await gate.allowed(_gate_req("/git/explore/users", cookies={"ws_session": good}), db) is True
    assert await gate.allowed(_gate_req("/git/explore/users", cookies={"ws_session": bad}), db) is False
    assert await gate.allowed(_gate_req("/git/explore/users", cookies={"ws_session": "forged"}), db) is False

    def handler(req):
        ok = "i_like_gitea=live" in req.headers.get("cookie", "")
        return httpx.Response(200 if ok else 401, json={})
    real_client = httpx.AsyncClient

    def client_factory(*a, **kw):
        kw["transport"] = httpx.MockTransport(handler)
        return real_client(*a, **kw)
    monkeypatch.setattr(gate.httpx, "AsyncClient", client_factory)
    assert await gate.allowed(_gate_req("/git/boss/site", cookies={"i_like_gitea": "live"}), db) is True
    assert await gate.allowed(_gate_req("/git/boss/site", cookies={"i_like_gitea": "stale"}), db) is False


def _nginx_conf() -> str:
    from pathlib import Path

    p = Path(__file__).resolve().parents[2] / "nginx" / "nginx.conf"
    if not p.is_file():
        pytest.skip("nginx.conf 가 시험 사본에 없다")
    return p.read_text(encoding="utf-8")


def _block(conf: str, head: str) -> str:
    out = conf[conf.index(head):]
    return out[:out.index("\n    }")]


def test_nginx_git_location_uses_gate():
    conf = _nginx_conf()
    block = _block(conf, "location /git/ {")
    assert "auth_request /_git_gate;" in block and "error_page 500 = @git_gate_down;" in block
    # 관문에는 rewrite 로 변경되기 전의 정규화 경로를 전달한다($request_uri 원문 금지)
    assert block.index("set $git_gate_uri $uri;") < block.index("rewrite ^/git/")
    gate_block = _block(conf, "location = /_git_gate {")
    assert "internal;" in gate_block and "/api/internal/git/gate;" in gate_block
    assert "X-Original-URI $git_gate_uri;" in gate_block and "$request_uri" not in gate_block
    assert "client_max_body_size 0;" in gate_block


def test_gate_is_served_without_the_git_zone(monkeypatch):
    """Git 구역이 없는 설치에서도 관문이 응답해야 /git/ 이 404(설치되지 않은 기능)로 끝난다."""
    from app import zones

    monkeypatch.setenv(zones.ENV_VAR, "core")
    paths = {r.path for rt in zones.active_routers() for r in rt.routes}
    assert "/api/internal/git/gate" in paths and "/api/git/repos" not in paths
