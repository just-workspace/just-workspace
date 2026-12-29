"""대화별 모델 선택 — 저장·사용·대체(삭제된 모델)·검사, 상태 응답의 피커 선택지, 외부 여부(도구 정책)는 선택한 모델 기준.

실제 연결 레지스트리(app.ai.connections)를 사용하고 제공자 호출(chat_stream)만 대체한다.
"""

import json
from contextlib import asynccontextmanager

import pytest
from fastapi import HTTPException

from app.ai import config as ai_config
from app.ai import connections as conn
from app.ai import features
from app.ai import router as ai_router
from app.ai.models import AIConversation, AIMessage
from app.db.models import User
from tests.test_settings_security_p8 import db  # noqa: F401 (픽스처 재사용)

pytestmark = pytest.mark.asyncio


def _events(chunks: list[str]) -> list[tuple[str, dict]]:
    out = []
    for c in chunks:
        for block in c.strip().split("\n\n"):
            ev, data = "message", {}
            for line in block.split("\n"):
                if line.startswith("event:"):
                    ev = line[6:].strip()
                elif line.startswith("data:"):
                    data = json.loads(line[5:].strip())
            if block:
                out.append((ev, data))
    return out


async def _run(resp) -> list[tuple[str, dict]]:
    chunks = []
    async for c in resp.body_iterator:
        chunks.append(c if isinstance(c, str) else c.decode())
    return _events(chunks)


@pytest.fixture()
async def env(db, monkeypatch):
    @asynccontextmanager
    async def _session():
        yield db
    monkeypatch.setattr(ai_router, "async_session", _session)
    seen: list = []

    async def fake_stream(cfg, msgs, system=None, tools=None):
        seen.append(cfg)
        yield {"type": "text", "text": f"답({cfg.model})"}
    monkeypatch.setattr(ai_router, "chat_stream", fake_stream)
    local = await conn.create_connection(db, {"name": "사내 GPU", "kind": "ollama", "base_url": "http://127.0.0.1:11434",
                                              "models": [{"id": "qwen3:32b", "label": "Qwen3 32B"}, "llama3"]})
    ext = await conn.create_connection(db, {"name": "Anthropic", "kind": "anthropic", "api_key": "sk-ant-api03-x",
                                            "models": [{"id": "claude-opus-5-5", "label": "Claude Opus 5.5"}]})
    c = AIConversation(user_id="alice", title="t", tools_enabled=False)
    db.add(c)
    await db.commit()
    return {"db": db, "conv": c, "alice": await db.get(User, "alice"), "seen": seen, "local": local, "ext": ext}


async def _chat(env, content="안녕", **kw):
    return await _run(await ai_router.chat_send.__wrapped__(
        env["conv"].id, ai_router.ChatRequest(content=content, **kw), user=env["alice"], db=env["db"]))


async def test_default_then_selected_model_persisted_and_used(env):
    db, local, ext = env["db"], env["local"], env["ext"]
    evs = await _chat(env)
    assert env["seen"][-1].model == "qwen3:32b"          # 첫 연결의 첫 모델 = 기본
    assert dict(evs)["meta"]["model"] == "qwen3:32b"
    # 보내면서 고르기 — 대화에 저장되고 이번 답부터
    evs = await _chat(env, model_ref=f"{ext.id}:claude-opus-5-5")
    assert env["seen"][-1].kind == "anthropic" and env["seen"][-1].api_key == "sk-ant-api03-x"
    assert dict(evs)["meta"]["model"] == "claude-opus-5-5"
    await db.refresh(env["conv"])
    assert env["conv"].model_ref == f"{ext.id}:claude-opus-5-5"
    # 다음 질문은 저장된 선택을 그대로
    await _chat(env, content="다음")
    assert env["seen"][-1].model == "claude-opus-5-5"
    msgs = [m for m in (await ai_router._branch_messages(db, env["alice"], env["conv"].id)) if m["role"] == "assistant"]
    assert [m["model"] for m in msgs] == ["qwen3:32b", "claude-opus-5-5", "claude-opus-5-5"]
    # 다시 만들기도 대화 모델
    await _run(await ai_router.chat_regenerate.__wrapped__(env["conv"].id, user=env["alice"], db=db))
    assert env["seen"][-1].model == "claude-opus-5-5"
    # PATCH 로 기본 모델로 되돌리기
    res = await ai_router.patch_conversation.__wrapped__(env["conv"].id, ai_router.ConversationPatch(model_ref=""),
                                                         user=env["alice"], db=db)
    assert res["model_ref"] == ""
    await _chat(env, content="또")
    assert env["seen"][-1].ref == f"{local.id}:qwen3:32b"


async def test_invalid_ref_rejected(env):
    with pytest.raises(HTTPException) as ei:
        await _chat(env, model_ref="nope:model")
    assert ei.value.status_code == 400
    with pytest.raises(HTTPException):
        await ai_router.patch_conversation.__wrapped__(env["conv"].id, ai_router.ConversationPatch(model_ref=f"{env['local'].id}:gone"),
                                                       user=env["alice"], db=env["db"])
    # 개인 키는 관리자가 허용하지 않으면 못 고른다
    with pytest.raises(HTTPException):
        await _chat(env, model_ref="personal")


async def test_removed_model_falls_back_with_notice(env):
    db, local, ext = env["db"], env["local"], env["ext"]
    env["conv"].model_ref = f"{ext.id}:claude-opus-5-5"
    await db.commit()
    await conn.update_connection(db, ext, {"enabled": False})
    evs = await _chat(env)
    meta = dict(evs)["meta"]
    assert meta["model"] == "qwen3:32b" and meta["model_notice"] == ai_config.MODEL_GONE_MSG
    await db.refresh(env["conv"])
    assert env["conv"].model_ref is None            # 선택은 지워져 피커가 기본 모델을 보인다
    evs = await _chat(env, content="다음")
    assert "model_notice" not in dict(evs)["meta"]
    assert local.id


async def test_local_only_blocks_selected_external(env):
    db, ext = env["db"], env["ext"]
    env["conv"].model_ref = f"{ext.id}:claude-opus-5-5"
    await db.commit()
    await ai_config.set_governance(db, local_only=True)
    evs = await _chat(env)
    assert env["seen"][-1].kind == "ollama" and dict(evs)["meta"]["model_notice"]
    with pytest.raises(HTTPException):
        await _chat(env, model_ref=f"{ext.id}:claude-opus-5-5")
    st = await ai_router.ai_status(conversation_id=env["conv"].id, user=env["alice"], db=db)
    assert [g["name"] for g in st["model_groups"]] == ["사내 GPU"]   # 외부 연결은 숨김


async def test_status_payload_shape(env):
    db, local, ext = env["db"], env["local"], env["ext"]
    await features.set_feature_refs(db, {"chat": f"{local.id}:llama3"})
    st = await ai_router.ai_status(user=env["alice"], db=db)
    # 기존 필드 유지
    for k in ("configured", "model", "workspace_model", "workspace_advanced_model", "tools", "vision"):
        assert k in st
    assert st["model"] == "llama3" and st["default_ref"] == f"{local.id}:llama3"   # 기능별 모델 "AI 채팅"
    assert st["workspace_model"] == "qwen3:32b"
    groups = {g["name"]: g for g in st["model_groups"]}
    assert set(groups) == {"사내 GPU", "Anthropic"}
    q = groups["사내 GPU"]["models"][0]
    assert q == {"ref": f"{local.id}:qwen3:32b", "id": "qwen3:32b", "label": "Qwen3 32B", "external": False,
                 "vision": False, "is_default": True, "is_advanced": False}
    assert groups["Anthropic"]["external"] is True and groups["Anthropic"]["models"][0]["vision"] is True
    assert st["selected_ref"] == "" and st["personal_model"] is None
    # 대화 기준
    env["conv"].model_ref = f"{ext.id}:claude-opus-5-5"
    await db.commit()
    st = await ai_router.ai_status(conversation_id=env["conv"].id, user=env["alice"], db=db)
    assert st["selected_ref"] == f"{ext.id}:claude-opus-5-5" and st["effective_ref"] == st["selected_ref"]
    assert st["model"] == "claude-opus-5-5" and st["external"] is True
    # 남의 대화 id 는 무시
    other = AIConversation(user_id="bob", title="b", model_ref=f"{ext.id}:claude-opus-5-5")
    db.add(other)
    await db.commit()
    st = await ai_router.ai_status(conversation_id=other.id, user=env["alice"], db=db)
    assert st["selected_ref"] == "" and st["model"] == "llama3"


async def test_personal_key_option(env):
    db = env["db"]
    await ai_config.set_governance(db, allow_user_keys=True, user_provider_allowlist=["localhost:9000"])
    await ai_config.set_user_provider(db, "alice", kind="compatible", base_url="http://localhost:9000", model="my-m",
                                      api_key="k-personal-123456")
    await ai_config.set_user_ai_prefs(db, "alice", default_model="workspace")
    await _chat(env)
    assert env["seen"][-1].model == "qwen3:32b"
    await _chat(env, model_ref="personal")
    assert env["seen"][-1].model == "my-m" and env["seen"][-1].api_key == "k-personal-123456"
    st = await ai_router.ai_status(conversation_id=env["conv"].id, user=env["alice"], db=db)
    assert st["personal_model"]["configured"] and st["effective_ref"] == "personal"
    assert "k-personal" not in json.dumps(st, ensure_ascii=False)


async def test_external_flag_follows_selected_model(env, monkeypatch):
    """도구 정책(외부 AI 개인데이터)은 대화에서 고른 모델 기준 — 외부 모델을 고르면 데이터 도구가 막힌다."""
    db, ext = env["db"], env["ext"]
    seen_ext = []
    real = ai_router._start_chat

    async def spy(conv_id, user, cfg, external, *a, **kw):
        seen_ext.append(external)
        return await real(conv_id, user, cfg, external, *a, **kw)
    monkeypatch.setattr(ai_router, "_start_chat", spy)
    await _chat(env)
    await _chat(env, model_ref=f"{ext.id}:claude-opus-5-5")
    assert seen_ext == [False, True]


async def test_create_conversation_with_model(env):
    db, ext = env["db"], env["ext"]
    res = await ai_router.create_conversation.__wrapped__(
        ai_router.ConversationCreate(title="새", model_ref=f"{ext.id}:claude-opus-5-5"), user=env["alice"], db=db)
    assert res["model_ref"] == f"{ext.id}:claude-opus-5-5"
    c = await db.get(AIConversation, res["id"])
    cfg, personal, notice = await ai_config.resolve_for_conversation(db, env["alice"], c)
    assert cfg.model == "claude-opus-5-5" and personal is False and notice is None
    assert (await db.get(AIMessage, "x")) is None
