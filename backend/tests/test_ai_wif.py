"""Anthropic ID 페더레이션(WIF) — 워크스페이스 OIDC 발급자 서명 JWT → 단기 토큰 교환.

- 교환 요청 형식(RFC 7523 jwt-bearer·규칙/조직/워크스페이스 ID)과 JWT 클레임(iss·sub·aud·type·jti·수명)
- 토큰 캐시(만료 전 재사용·force 재교환)와 교환 실패 처리
- 설정 저장 검증, get_ai_config/resolve_provider 가 단기 토큰을 넘기는지, 헤더가 Bearer 로 바뀌는지
"""

import jwt
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai import config as ai_config
from app.ai import providers as prov
from app.ai import wif
from app.db.models import Base, SystemSetting

pytestmark = pytest.mark.asyncio

ORG = "00000000-0000-0000-0000-000000000001"


@pytest.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add_all([
            SystemSetting(key="ai.provider.kind", value="anthropic"),
            SystemSetting(key="ai.provider.model", value="claude-opus-5-5"),
        ])
        await s.commit()
        wif._cache.clear()
        yield s
    await engine.dispose()


class _Resp:
    def __init__(self, status, data):
        self.status_code, self._d, self.text = status, data, str(data)

    def json(self):
        return self._d


@pytest.fixture()
def exchange(monkeypatch):
    calls = []
    state = {"status": 200, "data": {"access_token": "sk-ant-oat01-abc", "token_type": "Bearer", "expires_in": 3600, "scope": "workspace:inference"}}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append({"url": url, "json": json})
            return _Resp(state["status"], state["data"])

    monkeypatch.setattr(wif.httpx, "AsyncClient", _Client)
    return calls, state


async def _configure(db, **extra):
    await ai_config.set_ai_config(db, auth_mode="wif", wif={"org": ORG, "rule": "fdrl_01abc", **extra})


async def test_exchange_request_and_claims(db, exchange):
    calls, _ = exchange
    await _configure(db, workspace="wrkspc_01xyz")
    tok = await wif.access_token(db)
    assert tok == "sk-ant-oat01-abc"
    body = calls[0]["json"]
    assert calls[0]["url"] == "https://api.anthropic.com/v1/oauth/token"
    assert body["grant_type"] == "urn:ietf:params:oauth:grant-type:jwt-bearer"
    assert body["federation_rule_id"] == "fdrl_01abc" and body["organization_id"] == ORG
    assert body["workspace_id"] == "wrkspc_01xyz" and "service_account_id" not in body
    hdr = jwt.get_unverified_header(body["assertion"])
    claims = jwt.decode(body["assertion"], options={"verify_signature": False})
    assert hdr["alg"] == "RS256" and hdr.get("kid")
    assert claims["sub"] == wif.WIF_SUBJECT and claims["aud"] == wif.WIF_AUDIENCE
    assert claims["type"] == wif.WIF_TOKEN_TYPE and claims["jti"]
    assert 0 < claims["exp"] - claims["iat"] <= 3600


async def test_cache_and_force(db, exchange):
    calls, _ = exchange
    await _configure(db)
    await wif.access_token(db)
    await wif.access_token(db)
    assert len(calls) == 1
    await wif.access_token(db, force=True)
    assert len(calls) == 2
    a1 = jwt.decode(calls[0]["json"]["assertion"], options={"verify_signature": False})["jti"]
    a2 = jwt.decode(calls[1]["json"]["assertion"], options={"verify_signature": False})["jti"]
    assert a1 != a2   # 1회용 jti — 재교환마다 새 JWT


async def test_short_lifetime_still_cached(db, exchange):
    calls, state = exchange
    state["data"] = {**state["data"], "expires_in": 600}
    await _configure(db)
    await wif.access_token(db)
    await wif.access_token(db)
    assert len(calls) == 1   # 수명 600초여도 여유(150초) 전까지는 재사용


async def test_exchange_failure_is_empty_secret(db, exchange):
    _, state = exchange
    state.update(status=401, data={"type": "error", "error": {"type": "authentication_error", "message": "Authentication failed"}})
    await _configure(db)
    with pytest.raises(wif.WifError, match="401"):
        await wif.access_token(db)
    assert await ai_config.provider_secret(db, "anthropic") == ""


async def test_settings_validation(db):
    with pytest.raises(ValueError):
        await ai_config.set_ai_config(db, auth_mode="oauth")
    with pytest.raises(ValueError):
        await ai_config.set_ai_config(db, wif={"rule": "rule-1"})
    with pytest.raises(ValueError):
        await ai_config.set_ai_config(db, wif={"org": "not-a-uuid"})


async def test_config_and_resolve_use_token(db, exchange):
    await ai_config.set_ai_config(db, api_key="sk-ant-api03-static")
    await _configure(db)
    shown = await ai_config.get_ai_config(db)
    assert shown["auth_mode"] == "wif" and shown["has_key"] and shown["api_key"] == "***"
    assert shown["wif"]["federation_rule_id"] == "fdrl_01abc"
    revealed = await ai_config.get_ai_config(db, reveal_key=True)
    assert revealed["api_key"] == "sk-ant-oat01-abc"
    cfg = await ai_config.resolve_provider(db)
    assert cfg.api_key == "sk-ant-oat01-abc"
    # 되돌리면 저장된 정적 키
    await ai_config.set_ai_config(db, auth_mode="api_key")
    assert (await ai_config.resolve_provider(db)).api_key == "sk-ant-api03-static"


async def test_auth_header_switch():
    assert prov.anthropic_auth("sk-ant-oat01-x") == {"Authorization": "Bearer sk-ant-oat01-x"}
    assert prov.anthropic_auth("sk-ant-api03-x") == {"x-api-key": "sk-ant-api03-x"}


async def test_workload_token_files(db, tmp_path, monkeypatch):
    monkeypatch.setenv("JW_WIF_WORKLOADS", "game-a, BAD NAME ,svc2")
    monkeypatch.setenv("JW_WIF_TOKEN_DIR", str(tmp_path))
    assert await wif.write_workload_tokens(db) == 2
    claims = jwt.decode((tmp_path / "game-a.jwt").read_text(), options={"verify_signature": False})
    assert claims["sub"] == "svc:game-a" and claims["aud"] == wif.WIF_AUDIENCE and claims["type"] == wif.WIF_TOKEN_TYPE
    first = claims["jti"]
    await wif.write_workload_tokens(db)
    again = jwt.decode((tmp_path / "game-a.jwt").read_text(), options={"verify_signature": False})
    assert again["jti"] != first   # 매번 새 1회용 JWT
    assert not list(tmp_path.glob("*.tmp"))


# ── 서버측 폴백·추론 강도 ──


def _sse_client(monkeypatch, events, seen):
    class _Resp:
        status_code = 200

        async def aiter_lines(self):
            import json as _j
            for e in events:
                yield "data: " + _j.dumps(e)

        async def aread(self):
            return b""

    class _Ctx:
        async def __aenter__(self):
            return _Resp()

        async def __aexit__(self, *a):
            return False

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        def stream(self, method, url, headers=None, json=None):
            seen.update(headers=headers, json=json)
            return _Ctx()

    monkeypatch.setattr(prov.httpx, "AsyncClient", _Client)


async def test_fallback_and_effort_payload(monkeypatch):
    seen = {}
    events = [
        {"type": "content_block_start", "content_block": {"type": "fallback", "from": {"model": "claude-opus-5-5"}, "to": {"model": "claude-opus-4-8"}}},
        {"type": "content_block_delta", "delta": {"type": "text_delta", "text": "안녕"}},
        {"type": "message_stop"},
    ]
    _sse_client(monkeypatch, events, seen)
    cfg = prov.ProviderConfig(kind="anthropic", model="claude-opus-5-5", api_key="sk-ant-oat01-x",
                              extra={"effort": "high"})
    out = [e async for e in prov._anthropic_stream(cfg, [{"role": "user", "content": "hi"}], None)]
    assert seen["json"]["fallbacks"] == "default" and seen["json"]["output_config"] == {"effort": "high"}
    assert seen["headers"]["anthropic-beta"] == prov.FALLBACK_BETA
    assert seen["headers"]["Authorization"].startswith("Bearer ")
    assert {"type": "model_switch", "from": "claude-opus-5-5", "to": "claude-opus-4-8"} in out
    assert any(e.get("text") == "안녕" for e in out)


async def test_no_fallback_for_unsupported_or_disabled(monkeypatch):
    for model, extra in (("claude-haiku-4-5", {}), ("claude-opus-5-5", {"refusal_fallback": False})):
        seen = {}
        _sse_client(monkeypatch, [{"type": "message_stop"}], seen)
        cfg = prov.ProviderConfig(kind="anthropic", model=model, api_key="k", extra=extra)
        [e async for e in prov._anthropic_stream(cfg, [{"role": "user", "content": "hi"}], None)]
        assert "fallbacks" not in seen["json"] and "anthropic-beta" not in seen["headers"]
        assert "output_config" not in seen["json"]


async def test_refusal_becomes_error(monkeypatch):
    seen = {}
    _sse_client(monkeypatch, [{"type": "message_delta", "delta": {"stop_reason": "refusal", "stop_details": {"category": "cyber"}}},
                              {"type": "message_stop"}], seen)
    cfg = prov.ProviderConfig(kind="anthropic", model="claude-opus-5-5", api_key="k")
    out = [e async for e in prov._anthropic_stream(cfg, [{"role": "user", "content": "hi"}], None)]
    assert any(e["type"] == "error" and e.get("code") == "refusal" for e in out)


async def test_settings_effort_fallback(db):
    await ai_config.set_ai_config(db, effort="xhigh", refusal_fallback=False)
    g = await ai_config.get_ai_config(db)
    assert g["effort"] == "xhigh" and g["refusal_fallback"] is False
    cfg = await ai_config.resolve_provider(db)
    assert cfg.extra == {"effort": "xhigh", "refusal_fallback": False}
    with pytest.raises(ValueError):
        await ai_config.set_ai_config(db, effort="ultra")
