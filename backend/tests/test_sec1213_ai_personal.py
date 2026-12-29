"""보안 감사 1213 SEC-06 — 개인 AI 제공자(BYO 키) base_url 검증과 접속 주소 고정.

코어 tests/test_ai_local_only.py 의 SEC-06 시험을 옮겼다(배포판에는 해당 파일이 없다).
"""

import pytest
from fastapi import HTTPException

from app.ai import config as ai_config
from app.ai import providers as prov
from app.ai import router as ai_router
from app.db.models import User
from app.modules import registry
from tests.test_settings_security_p8 import db  # noqa: F401 (픽스처 재사용)


@pytest.fixture(autouse=True)
def _ai_module_on(monkeypatch):
    monkeypatch.setitem(registry._module_states, "ai", True)


@pytest.mark.parametrize("base", [
    "http://localhost", "https://example.com/path?", "https://example.com/#",
    "https://user@example.com", "https://example.com/a/../b", "https://example.com/%2e",
    "http://localhost:8080", "http://example.com:1234",
])
async def test_personal_rejects_invalid_base_before_save_and_probe(db, monkeypatch, base):
    from unittest.mock import AsyncMock

    probe = AsyncMock()
    monkeypatch.setattr(ai_router, "list_models", probe)
    await ai_config.set_governance(db, allow_user_keys=True, user_provider_allowlist=["localhost:9000"])
    alice = await db.get(User, "alice")
    with pytest.raises(HTTPException) as err:
        await ai_router.put_my_provider(ai_router.MyProviderUpdate(kind="compatible", model="m", base_url=base),
                                        user=alice, db=db)
    assert err.value.status_code == 400
    with pytest.raises(HTTPException) as err:
        await ai_router.test_my_provider(ai_router.MyProviderTest(kind="ollama", base_url=base), user=alice, db=db)
    assert err.value.status_code == 400
    probe.assert_not_awaited()


async def test_personal_allowlisted_internal_address(db):
    """사내 주소 호환 서버는 관리자가 정확한 호스트·포트를 허용해야 한다."""
    alice = await db.get(User, "alice")
    await ai_config.set_governance(db, allow_user_keys=True)
    with pytest.raises(HTTPException):
        await ai_router.put_my_provider(
            ai_router.MyProviderUpdate(kind="compatible", model="m1", base_url="http://localhost:8000"),
            user=alice, db=db)
    await ai_config.set_governance(db, user_provider_allowlist=["localhost:8000"])
    await ai_router.put_my_provider(
        ai_router.MyProviderUpdate(kind="compatible", model="m1", base_url="http://localhost:8000"), user=alice, db=db)
    cfg = await ai_config.resolve_user_provider(db, "alice")
    assert cfg is not None and cfg.personal_target.host == "localhost"
    # 허용을 거두면 저장값도 사용 직전에 다시 거부된다
    await ai_config.set_governance(db, user_provider_allowlist=[])
    assert await ai_config.resolve_user_provider(db, "alice") is None


async def test_personal_pins_public_address_and_masks_response(db, monkeypatch):
    import httpx
    from unittest.mock import AsyncMock
    from app.ai import personal
    from app.mcp.filetools import safe_fetch

    lookup = AsyncMock(return_value=["93.184.216.34"])
    monkeypatch.setattr(safe_fetch, "_lookup", lookup)
    await ai_config.set_governance(db, allow_user_keys=True)
    await ai_config.set_user_provider(db, "alice", kind="compatible", model="m", base_url="https://example.com/prefix")
    cfg = await ai_config.resolve_user_provider(db, "alice")
    assert cfg.personal_target is not None
    lookup.return_value = ["93.184.216.34", "::1"]
    assert await ai_config.resolve_user_provider(db, "alice") is None
    seen = []

    async def respond(request):
        seen.append((str(request.url), request.headers["host"], request.extensions["sni_hostname"]))
        return httpx.Response(400, json={"data": [{"id": "private"}]})

    client = httpx.AsyncClient
    monkeypatch.setattr(prov.httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(respond), **kw))
    assert await prov.list_models(cfg) == []
    assert [ev async for ev in prov.chat_stream(cfg, [])] == [{"type": "error", "message": personal.FAILED}]
    assert seen == [(f"https://93.184.216.34/prefix/v1/{path}", "example.com", "example.com")
                    for path in ("models", "chat/completions")]


async def test_personal_requires_explicit_exception_even_for_default_ollama(db):
    with pytest.raises(ValueError):
        await ai_config.set_user_provider(db, "alice", kind="ollama", model="m")
    with pytest.raises(ValueError):
        await ai_config.set_governance(db, user_provider_allowlist=["*.example.com:443"])


async def test_personal_stored_key_stays_with_its_server(db, monkeypatch):
    """저장된 개인 키는 저장 당시의 서버로만 전송한다 — 설정의 저장과 연결 시험에 모두 적용한다."""
    from unittest.mock import AsyncMock

    from app.mcp.filetools import safe_fetch

    monkeypatch.setattr(safe_fetch, "_lookup", AsyncMock(return_value=["93.184.216.34"]))
    probe = AsyncMock(return_value=[])
    monkeypatch.setattr(ai_router, "list_models", probe)
    await ai_config.set_governance(db, allow_user_keys=True)
    alice = await db.get(User, "alice")

    async def put(**kw):
        await ai_router.put_my_provider(ai_router.MyProviderUpdate(**kw), user=alice, db=db)

    async def probed(**kw) -> str:
        await ai_router.test_my_provider(ai_router.MyProviderTest(**kw), user=alice, db=db)
        return probe.await_args.args[0].api_key

    async def stored() -> str:
        return (await ai_config.get_user_provider_config(db, "alice", reveal_key=True))["api_key"]

    await put(kind="openai", model="m", api_key="sk-mine")
    assert await probed(kind="openai") == "sk-mine"
    assert await probed(kind="openai", base_url="https://other.example.com") == ""
    with pytest.raises(HTTPException) as e:
        await put(base_url="https://other.example.com")
    assert e.value.status_code == 400 and await stored() == "sk-mine"
    await put(base_url="https://other.example.com", api_key="sk-other")
    assert await stored() == "sk-other"
    await put(kind="anthropic", base_url="")                 # 제공자의 변경 — 이전 키는 사용할 수 없으므로 삭제한다
    assert await stored() == ""
