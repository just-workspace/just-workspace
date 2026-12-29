"""AI 제공자 연결 레지스트리 — 기존 단일 설정 이전·연결 CRUD·기본/고급/기능별 모델 해석·로컬 전용·WIF.

- 이전: 기존 ai.provider.*·ai.wif.* → 연결 1개. 스키마 단계 4(업데이트 경로)과 첫 호출 시 이전(ensure_migrated)이
  동일한 결과를 내고, 해석 결과가 이전과 같으며 기존 키는 유지된다(1회만)
- 연결 CRUD: 키는 암호화 저장, 관리 화면 응답에 비밀값 없음, 기본 모델은 비활성화·제외·삭제 차단
- 해석: resolve_provider(advanced·feature)·get_ai_config(reveal_key·feature) — 플러그인 경로는 기본 모델
- 로컬 전용: 외부 연결은 선택지에서 제외되고 해석되지 않음
- WIF: 연결마다 자체 규칙으로 교환
"""

import json

import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.ai import config as ai_config
from app.ai import connections as conn
from app.ai import features
from app.ai import wif
from app.ai.models import AIConnection
from app.db import migrations as steps_mod
from app.db.models import Base, SystemSetting, User
from app.mail.crypto import decrypt_password, encrypt_password

pytestmark = pytest.mark.asyncio

ORG = "00000000-0000-0000-0000-000000000001"


@pytest.fixture()
async def db():
    engine = create_async_engine("sqlite+aiosqlite:///", echo=False)
    async with engine.begin() as c:
        await c.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)() as s:
        s.add_all([
            User(id="root", username="root", email="root@x", password_hash="x", is_admin=True),
            User(id="alice", username="alice", email="alice@x", password_hash="x"),
        ])
        await s.commit()
        wif._cache.clear()
        yield s
    await engine.dispose()


@pytest.fixture()
def exchange(monkeypatch):
    calls = []

    class _Resp:
        status_code = 200
        text = ""

        def __init__(self, body):
            self._b = body

        def json(self):
            return {"access_token": "sk-ant-oat01-" + self._b["federation_rule_id"], "expires_in": 3600}

    class _Client:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def post(self, url, json=None, headers=None):
            calls.append(json)
            return _Resp(json)

    monkeypatch.setattr(wif.httpx, "AsyncClient", _Client)
    return calls


async def _legacy(db, **kv):
    for k, v in kv.items():
        db.add(SystemSetting(key=k, value=v))
    await db.commit()


async def _setting(db, key):
    return await ai_config._get(db, key)


# ── 이전: 스키마 단계 4(1.0.0 설치본의 업데이트 경로) ─────────────
@pytest.fixture()
async def old_db(tmp_path):
    """1.0.0 스키마 — ai_connections 테이블과 ai_conversations.model_ref 컬럼이 없는 DB."""
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'old.db'}", echo=False)
    tables = [t for name, t in Base.metadata.tables.items() if name != "ai_connections"]
    async with engine.begin() as c:
        await c.run_sync(lambda sync: Base.metadata.create_all(sync, tables=tables))
        await c.execute(text("ALTER TABLE ai_conversations DROP COLUMN model_ref"))
    yield engine
    await engine.dispose()


async def _old_settings(engine, **kv):
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        for k, v in kv.items():
            s.add(SystemSetting(key=k, value=v))
        await s.commit()


async def _run_step4(engine):
    step = next(s for s in steps_mod.STEPS if s.version == 4)
    async with engine.begin() as c:
        await step.apply(c)


async def test_step4_upgrade_keeps_existing_ai_settings_working(old_db):
    """1.0.0 의 단일 제공자 설정(설치 관리자·관리 화면이 기록한 값)이 업데이트 후에도 동일하게 해석된다."""
    enc = encrypt_password("sk-proj-legacy-123456789")
    await _old_settings(old_db, **{
        "ai.provider.kind": "openai", "ai.provider.model": "gpt-main", "ai.provider.advanced_model": "gpt-big",
        "ai.provider.base_url": "", "ai.provider.api_key": enc, "ai.provider.max_tokens": "4096",
        "ai.gov.allow_user_keys": "true",
    })
    await _run_step4(old_db)
    await _run_step4(old_db)   # 반복 실행해도 결과 동일(멱등)

    factory = async_sessionmaker(old_db, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        rows = (await s.execute(select(AIConnection))).scalars().all()
        assert len(rows) == 1
        c = rows[0]
        assert (c.kind, c.base_url, c.auth_mode, c.enabled) == ("openai", "", "api_key", True)
        assert c.api_key_enc == enc   # 암호문을 그대로 복사(복호화·재암호화하지 않음)
        assert [m["id"] for m in conn.conn_models(c)] == ["gpt-main", "gpt-big"]
        assert await _setting(s, conn.DEFAULT_KEY) == f"{c.id}:gpt-main"
        assert await _setting(s, conn.ADVANCED_KEY) == f"{c.id}:gpt-big"
        assert await _setting(s, conn.LEGACY_ID_KEY) == c.id
        assert await _setting(s, conn.MIGRATED_KEY) == "1"
        # 해석 결과가 이전 단일 설정과 같다
        base = await ai_config.resolve_provider(s)
        adv = await ai_config.resolve_provider(s, advanced=True)
        assert (base.kind, base.model, base.base_url, base.max_tokens) == ("openai", "gpt-main", "", 4096)
        assert base.api_key == "sk-proj-legacy-123456789" and adv.model == "gpt-big"
        g = await ai_config.get_ai_config(s)
        assert (g["kind"], g["model"], g["advanced_model"], g["configured"], g["has_key"]) == \
            ("openai", "gpt-main", "gpt-big", True, True)
        assert g["governance"]["allow_user_keys"] is True
        # 기존 키는 유지된다(이전 버전으로 롤백 시 기존 설정 그대로 동작)
        assert await _setting(s, "ai.provider.kind") == "openai"
        assert await _setting(s, "ai.provider.api_key") == enc
        # 첫 호출 시 이전 경로가 다시 이전하지 않는다
        await conn.ensure_migrated(s)
        assert len((await s.execute(select(AIConnection))).scalars().all()) == 1
        # 대화별 모델 컬럼이 추가되었다
        await s.execute(text("SELECT model_ref FROM ai_conversations"))
        # 이후 기존 설정 API(설치 관리자 configure·첫 설정 마법사)로 변경해도 같은 연결이 갱신된다
        await ai_config.set_ai_config(s, model="gpt-next")
        assert len((await s.execute(select(AIConnection))).scalars().all()) == 1
        assert (await ai_config.resolve_provider(s)).model == "gpt-next"


async def test_step4_local_provider_and_unset(old_db):
    await _old_settings(old_db, **{"ai.provider.kind": "ollama", "ai.provider.model": "llama3:8b",
                                   "ai.provider.base_url": "http://host.docker.internal:11434"})
    await _run_step4(old_db)
    factory = async_sessionmaker(old_db, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        cfg = await ai_config.resolve_provider(s)
        assert (cfg.kind, cfg.model, cfg.base_url) == ("ollama", "llama3:8b", "http://host.docker.internal:11434")
        assert cfg.ref.endswith(":llama3:8b")   # 모델 id 의 ":" 는 첫 구분자 뒤에 그대로 남는다
        assert (await ai_config.get_ai_config(s))["external"] is False


async def test_step4_without_ai_settings_creates_nothing(old_db):
    """AI 를 설정하지 않은 설치본 — 연결을 생성하지 않고, 이후 설치 관리자 설정 입력으로 연결이 생성된다."""
    await _run_step4(old_db)
    factory = async_sessionmaker(old_db, class_=AsyncSession, expire_on_commit=False)
    async with factory() as s:
        assert (await s.execute(select(AIConnection))).scalars().all() == []
        assert await _setting(s, conn.MIGRATED_KEY) == "1"
        assert await ai_config.resolve_provider(s) is None
        await ai_config.set_ai_config(s, kind="anthropic", model="claude-x", base_url="", api_key="sk-ant-api03-k")
        cfg = await ai_config.resolve_provider(s)
        assert (cfg.kind, cfg.model, cfg.api_key) == ("anthropic", "claude-x", "sk-ant-api03-k")


# ── 이전: 첫 호출 시(ensure_migrated) ────────────────────────────
async def test_migrates_anthropic_wif_identically(db, exchange):
    """anthropic · WIF · 저장 키 없음 — 해석 결과가 이전과 같다."""
    await _legacy(db, **{
        "ai.provider.kind": "anthropic", "ai.provider.model": "claude-opus-5-5",
        "ai.provider.auth_mode": "wif", "ai.wif.organization_id": ORG, "ai.wif.federation_rule_id": "fdrl_one",
        "ai.wif.workspace_id": "wrkspc_01", "ai.provider.effort": "", "ai.provider.max_tokens": "0",
    })
    cfg = await ai_config.resolve_provider(db)
    assert (cfg.kind, cfg.model, cfg.base_url, cfg.max_tokens) == ("anthropic", "claude-opus-5-5", "", 0)
    assert cfg.api_key == "sk-ant-oat01-fdrl_one"
    assert cfg.extra == {"effort": "", "refusal_fallback": True}
    assert exchange[0]["workspace_id"] == "wrkspc_01" and exchange[0]["organization_id"] == ORG
    rows = (await db.execute(select(AIConnection))).scalars().all()
    assert len(rows) == 1 and rows[0].kind == "anthropic" and rows[0].auth_mode == "wif"
    assert cfg.ref == f"{rows[0].id}:claude-opus-5-5"
    assert await _setting(db, conn.DEFAULT_KEY) == cfg.ref
    assert await _setting(db, conn.ADVANCED_KEY) == ""
    # 1회만 — 다시 호출해도 연결이 증가하지 않는다. 기존 키는 유지된다(롤백용)
    await conn.ensure_migrated(db)
    await ai_config.resolve_provider(db)
    assert len((await db.execute(select(AIConnection))).scalars().all()) == 1
    assert await _setting(db, "ai.provider.kind") == "anthropic"
    g = await ai_config.get_ai_config(db)
    assert g["auth_mode"] == "wif" and g["has_key"] and g["api_key"] == "" and g["configured"]
    assert g["wif"]["federation_rule_id"] == "fdrl_one"


async def test_migrates_api_key_and_advanced(db):
    enc = encrypt_password("sk-static-123456789")
    await _legacy(db, **{
        "ai.provider.kind": "compatible", "ai.provider.model": "small", "ai.provider.advanced_model": "big",
        "ai.provider.base_url": "http://10.0.0.5:8080", "ai.provider.api_key": enc,
        "ai.provider.max_tokens": "2048", "ai.provider.effort": "high", "ai.provider.refusal_fallback": "false",
    })
    await conn.ensure_migrated(db)
    c = (await db.execute(select(AIConnection))).scalars().one()
    assert c.api_key_enc == enc   # 암호문을 그대로 복사(복호화·재암호화하지 않음)
    assert [m["id"] for m in conn.conn_models(c)] == ["small", "big"]
    base = await ai_config.resolve_provider(db)
    adv = await ai_config.resolve_provider(db, advanced=True)
    assert (base.model, adv.model) == ("small", "big")
    assert base.api_key == "sk-static-123456789" and base.base_url == "http://10.0.0.5:8080"
    assert base.max_tokens == 2048 and base.extra == {"effort": "high", "refusal_fallback": False}
    g = await ai_config.get_ai_config(db)
    assert g["advanced_model"] == "big" and g["api_key"] == "***" and g["external"] is False


async def test_no_legacy_no_connection_and_no_resurrection(db):
    assert await ai_config.resolve_provider(db) is None
    assert await _setting(db, conn.MIGRATED_KEY) == "1"
    # 완료 표시가 남은 뒤에는 기존 키가 생겨도(롤백 후 재업데이트 등) 이전이 연결을 복원하지 않는다
    await _legacy(db, **{"ai.provider.kind": "ollama", "ai.provider.model": "m"})
    await conn.ensure_migrated(db)
    assert (await db.execute(select(AIConnection))).scalars().all() == []


async def test_legacy_put_config_still_works(db):
    """기존 PUT /api/ai/config(set_ai_config) — "기존 설정" 연결 하나를 갱신하고 기본·고급으로 지정."""
    await ai_config.set_ai_config(db, kind="ollama", model="a", advanced_model="b")
    await ai_config.set_ai_config(db, model="c")
    rows = (await db.execute(select(AIConnection))).scalars().all()
    assert len(rows) == 1
    assert (await ai_config.resolve_provider(db)).model == "c"
    assert (await ai_config.resolve_provider(db, advanced=True)).model == "b"
    await ai_config.set_ai_config(db, kind="")
    assert (await db.execute(select(AIConnection))).scalars().all() == []
    assert await ai_config.resolve_provider(db) is None


# ── 연결 CRUD ─────────────────────────────────────────────
async def test_crud_secret_never_returned(db):
    c = await conn.create_connection(db, {
        "name": "OpenAI 업무", "kind": "openai", "api_key": "sk-proj-abcdefghijklmnop9876",
        "models": [{"id": "gpt-x", "label": "GPT X"}, {"id": "gpt-x"}, "gpt-y"],
        "options": {"max_tokens": 4000},
    })
    assert decrypt_password(c.api_key_enc) == "sk-proj-abcdefghijklmnop9876"
    view = conn.admin_view(c)
    dumped = json.dumps(view, ensure_ascii=False)
    assert "abcdefghijklmnop" not in dumped and view["key_hint"] == "sk-…9876" and view["has_key"]
    assert [m["id"] for m in view["models"]] == ["gpt-x", "gpt-y"]   # 중복은 1회만
    # 첫 연결의 첫 모델이 기본 모델
    assert await _setting(db, conn.DEFAULT_KEY) == f"{c.id}:gpt-x"
    # api_key 를 지정하지 않으면 유지, "" 면 삭제
    await conn.update_connection(db, c, {"name": "새 이름"})
    assert decrypt_password(c.api_key_enc).endswith("9876") and c.name == "새 이름"
    await conn.update_connection(db, c, {"api_key": ""})
    assert c.api_key_enc == ""
    with pytest.raises(ValueError):
        await conn.create_connection(db, {"kind": "nope"})
    with pytest.raises(ValueError):
        await conn.create_connection(db, {"kind": "compatible", "base_url": ""})
    with pytest.raises(ValueError):
        await conn.create_connection(db, {"kind": "anthropic", "auth_mode": "wif", "wif": {"rule": "bad"}})


async def test_default_protected_and_advanced_cleared(db):
    a = await conn.create_connection(db, {"kind": "ollama", "models": ["llama3"]})
    b = await conn.create_connection(db, {"kind": "compatible", "base_url": "http://127.0.0.1:9", "models": ["q1", "q2"]})
    await conn.set_default_models(db, advanced=f"{b.id}:q2")
    assert (await ai_config.resolve_provider(db, advanced=True)).model == "q2"
    with pytest.raises(ValueError):
        await conn.update_connection(db, a, {"enabled": False})       # 기본 모델의 연결은 비활성화할 수 없다
    with pytest.raises(ValueError):
        await conn.delete_connection(db, a)
    with pytest.raises(ValueError):
        await conn.set_default_models(db, default=f"{b.id}:nope")     # 노출되지 않은 모델
    await conn.update_connection(db, b, {"models": ["q1"]})            # 고급 모델을 제외하면 고급만 해제
    assert await _setting(db, conn.ADVANCED_KEY) == ""
    assert (await ai_config.resolve_provider(db, advanced=True)).model == "llama3"
    await conn.set_default_models(db, default=f"{b.id}:q1")
    await conn.delete_connection(db, a)
    assert (await ai_config.resolve_provider(db)).model == "q1"


async def test_disabled_or_removed_model_not_resolvable(db):
    a = await conn.create_connection(db, {"kind": "ollama", "models": ["llama3"]})
    b = await conn.create_connection(db, {"kind": "compatible", "base_url": "http://127.0.0.1:9", "models": ["q1"]})
    assert (await ai_config.resolve_model(db, b.id, "q1")).kind == "compatible"
    assert await ai_config.resolve_model(db, b.id, "other") is None
    await conn.update_connection(db, b, {"enabled": False})
    assert await ai_config.resolve_model(db, b.id, "q1") is None
    assert await ai_config.resolve_model(db, "missing", "q1") is None
    assert (await ai_config.resolve_provider(db)).ref == f"{a.id}:llama3"


# ── 로컬 전용 ─────────────────────────────────────────────
async def test_local_only_hides_external_connections(db):
    local = await conn.create_connection(db, {"kind": "ollama", "models": ["llama3"]})
    ext = await conn.create_connection(db, {"kind": "anthropic", "api_key": "sk-ant-api03-x", "models": ["claude-x"]})
    await conn.set_default_models(db, default=f"{ext.id}:claude-x")
    alice = await db.get(User, "alice")
    assert (await ai_config.resolve_provider(db)).kind == "anthropic"
    await ai_config.set_governance(db, local_only=True)
    assert await ai_config.resolve_provider(db) is None
    assert await ai_config.resolve_model(db, ext.id, "claude-x") is None
    cat = await conn.catalog(db)
    assert [g["connection_id"] for g in cat] == [local.id]
    assert [m["id"] for m in cat[0]["models"]] == ["llama3"]
    # 사용자 경로는 사용 가능한 로컬 모델로 대체한다
    cfg, personal = await ai_config.resolve_provider_for_user(db, alice)
    assert cfg.model == "llama3" and personal is False


# ── 플러그인 경로·기능별 모델 ─────────────────────────────
async def test_plugin_path_returns_default_and_feature_override(db):
    a = await conn.create_connection(db, {"kind": "compatible", "base_url": "http://127.0.0.1:9",
                                          "api_key": "k-default-123456", "models": ["base-m"]})
    b = await conn.create_connection(db, {"kind": "ollama", "base_url": "http://127.0.0.1:11434", "models": ["fast-m"],
                                          "options": {"max_tokens": 900}})
    g = await ai_config.get_ai_config(db, reveal_key=True)
    assert (g["kind"], g["model"], g["api_key"], g["feature_ref"]) == ("compatible", "base-m", "k-default-123456", "")
    # 기능별 모델 지정
    await features.set_feature_refs(db, {"briefing": f"{b.id}:fast-m", "inline": f"{b.id}:fast-m"})
    g = await ai_config.get_ai_config(db, reveal_key=True, feature="briefing")
    assert (g["kind"], g["model"], g["max_tokens"], g["feature_ref"]) == ("ollama", "fast-m", 900, f"{b.id}:fast-m")
    assert (await ai_config.get_ai_config(db, reveal_key=True, feature="chat"))["model"] == "base-m"
    # 등록되지 않은 기능 키(플러그인이 제거된 경우 등)는 기본 모델
    assert (await ai_config.get_ai_config(db, reveal_key=True, feature="unknown.feature"))["model"] == "base-m"
    assert (await ai_config.resolve_provider(db, feature="briefing")).model == "fast-m"
    assert (await ai_config.resolve_provider(db)).model == "base-m"
    alice = await db.get(User, "alice")
    assert (await ai_config.resolve_provider_for_user(db, alice, feature="inline"))[0].model == "fast-m"
    assert (await ai_config.resolve_provider_for_user(db, alice))[0].model == "base-m"   # chat 미지정
    # 모델을 제외하면 기본 모델로 대체
    await conn.update_connection(db, b, {"models": ["other"]})
    assert (await ai_config.resolve_provider(db, feature="briefing")).model == "base-m"
    g = await ai_config.get_ai_config(db, reveal_key=True, feature="briefing")
    assert g["model"] == "base-m" and g["feature_ref"] == ""
    with pytest.raises(ValueError):
        await features.set_feature_refs(db, {"nope": ""})
    with pytest.raises(ValueError):
        await features.set_feature_refs(db, {"chat": f"{b.id}:fast-m"})
    assert a.id


async def test_feature_external_blocked_by_local_only_falls_back(db):
    loc = await conn.create_connection(db, {"kind": "ollama", "models": ["llama3"]})
    ext = await conn.create_connection(db, {"kind": "openai", "api_key": "sk-x-123456789", "models": ["gpt-x"]})
    await features.set_feature_refs(db, {"briefing": f"{ext.id}:gpt-x"})
    assert (await ai_config.resolve_provider(db, feature="briefing")).model == "gpt-x"
    await ai_config.set_governance(db, local_only=True)
    assert (await ai_config.resolve_provider(db, feature="briefing")).ref == f"{loc.id}:llama3"


async def test_feature_list_has_only_builtin_features():
    assert features.FEATURE_KEYS == ("chat", "inline", "briefing")
    assert all(f["plugin"] is None for f in features.visible_features())


# ── WIF: 연결마다 자체 규칙 ───────────────────────────────
async def test_wif_per_connection(db, exchange):
    a = await conn.create_connection(db, {"kind": "anthropic", "auth_mode": "wif",
                                          "wif": {"org": ORG, "rule": "fdrl_aaa"}, "models": ["claude-a"]})
    b = await conn.create_connection(db, {"kind": "anthropic", "auth_mode": "wif",
                                          "wif": {"org": ORG, "rule": "fdrl_bbb", "account": "svac_01"},
                                          "models": ["claude-b"]})
    assert (await ai_config.resolve_model(db, a.id, "claude-a")).api_key == "sk-ant-oat01-fdrl_aaa"
    assert (await ai_config.resolve_model(db, b.id, "claude-b")).api_key == "sk-ant-oat01-fdrl_bbb"
    assert [c["federation_rule_id"] for c in exchange] == ["fdrl_aaa", "fdrl_bbb"]
    assert exchange[1]["service_account_id"] == "svac_01"
    assert conn.admin_view(a)["has_key"] is True and conn.admin_view(a)["auth_mode"] == "wif"
    # WIF 는 Anthropic 전용 — 다른 종류로 변경하면 api_key 로
    await conn.update_connection(db, b, {"kind": "openai"})
    assert b.auth_mode == "api_key"


# ── 관리 API ─────────────────────────────────────────────
async def test_admin_api_crud_and_defaults(db, monkeypatch):
    from fastapi import HTTPException

    from app.ai import router as ai_router
    root = await db.get(User, "root")
    body = ai_router.ConnectionBody(name="업무 OpenAI", kind="openai", api_key="sk-proj-secret-abcdef123456",
                                    models=[{"id": "gpt-x"}, {"id": "gpt-y", "label": "GPT Y"}])
    res = await ai_router.create_connection_admin(body, user=root, db=db)
    assert "secret-abcdef" not in json.dumps(res, ensure_ascii=False)
    cid = res["id"]
    assert res["default_ref"] == f"{cid}:gpt-x" and res["connections"][0]["key_hint"] == "sk-…3456"
    assert {f["key"] for f in res["features"]} == {"chat", "inline", "briefing"}

    seen = []

    async def fake_list(cfg):
        seen.append(cfg)
        return ["gpt-x", "gpt-z"]
    monkeypatch.setattr(ai_router, "list_models", fake_list)
    out = await ai_router.connection_models(cid, None, user=root, db=db)
    assert out["models"] == ["gpt-x", "gpt-z"] and seen[-1].api_key == "sk-proj-secret-abcdef123456"
    t = await ai_router.connection_test(cid, user=root, db=db)
    assert t["status"] == "not_found" and t["missing"] == ["gpt-y"]

    res = await ai_router.put_model_defaults(
        ai_router.ModelDefaultsBody(advanced_ref=f"{cid}:gpt-y", features={"inline": f"{cid}:gpt-y"}), user=root, db=db)
    assert res["advanced_ref"] == f"{cid}:gpt-y"
    assert next(f for f in res["features"] if f["key"] == "inline")["ref"] == f"{cid}:gpt-y"
    with pytest.raises(HTTPException):
        await ai_router.put_model_defaults(ai_router.ModelDefaultsBody(default_ref="nope:x"), user=root, db=db)
    # 기존 /config 응답에도 기능별 모델이 포함된다
    cfg = await ai_router.get_config(user=root, db=db)
    assert cfg["model"] == "gpt-x" and any(f["key"] == "inline" and f["valid"] for f in cfg["features"])
    cfg = await ai_router.put_config(ai_router.AIConfigUpdate(features={"inline": ""}), user=root, db=db)
    assert next(f for f in cfg["features"] if f["key"] == "inline")["ref"] == ""
    # 기본 모델의 연결은 삭제할 수 없다
    with pytest.raises(HTTPException):
        await ai_router.delete_connection_admin(cid, user=root, db=db)
    res = await ai_router.update_connection_admin(cid, ai_router.ConnectionBody(name="이름만"), user=root, db=db)
    assert res["connections"][0]["name"] == "이름만" and res["connections"][0]["has_key"] is True
    # 로컬 전용이면 외부 연결의 모델 목록 조회·시험을 하지 않는다(키를 외부로 전송하지 않음)
    await ai_config.set_governance(db, local_only=True)
    with pytest.raises(HTTPException):
        await ai_router.connection_models(cid, None, user=root, db=db)
    assert (await ai_router.connection_test(cid, user=root, db=db))["status"] == "local_only"


# ── 감사 1211 #126 과 같은 유형 — 저장된 API 키는 저장 당시의 서버로만 전송한다 ──


def test_same_server_compares_effective_origin():
    f = conn.same_server
    assert f("openai", "", "openai", "https://api.openai.com/v1")
    assert f("compatible", "http://10.0.0.5:8000/v1", "compatible", "http://10.0.0.5:8000/v2")
    assert not f("compatible", "http://10.0.0.5:8000", "compatible", "http://10.0.0.5:9000")
    assert not f("openai", "", "openai", "https://evil.example")
    assert not f("openai", "", "anthropic", "")


@pytest.mark.asyncio
async def test_stored_key_is_not_reused_for_another_host(db):
    c = await conn.create_connection(db, {"kind": "openai", "api_key": "sk-1", "models": [{"id": "m"}]})
    with pytest.raises(ValueError):
        await conn.update_connection(db, c, {"base_url": "https://evil.example"})
    assert (c.base_url or "") == "" and await conn.connection_secret(db, c) == "sk-1"
    await conn.update_connection(db, c, {"base_url": "https://api.openai.com/v1"})      # 같은 서버의 경로 변경
    assert await conn.connection_secret(db, c) == "sk-1"
    await conn.update_connection(db, c, {"base_url": "https://proxy.example", "api_key": "sk-2"})
    assert await conn.connection_secret(db, c) == "sk-2"
    await conn.update_connection(db, c, {"kind": "gemini", "base_url": ""})             # 종류 변경 — 이전 키 삭제
    assert await conn.connection_secret(db, c) == ""
    # 키를 사용하지 않는 인증 방식으로 변경하면 키를 다시 요구하지 않고 이전 키를 삭제한다
    w = await conn.create_connection(db, {"kind": "anthropic", "api_key": "sk-3", "models": [{"id": "m"}]})
    await conn.update_connection(db, w, {"auth_mode": "wif", "base_url": "https://proxy.example"})
    assert w.auth_mode == "wif" and not w.api_key_enc


@pytest.mark.asyncio
async def test_legacy_config_and_probe_follow_same_rule(db):
    await ai_config.set_ai_config(db, kind="anthropic", model="m", api_key="sk-a")
    with pytest.raises(ValueError):
        await ai_config.set_ai_config(db, base_url="https://evil.example")
    assert await ai_config.provider_secret_for(db, "anthropic", "") == "sk-a"
    assert await ai_config.provider_secret_for(db, "anthropic", "https://evil.example") == ""
    await ai_config.set_ai_config(db, kind="ollama", base_url="http://localhost:11434")
    assert await ai_config._stored_key(db) == ""
