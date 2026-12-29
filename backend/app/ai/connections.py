"""AI 제공자 연결 레지스트리 — 관리자가 복수의 연결을 등록하고, 사용자는 대화별로 모델을 선택한다.

- 연결(ai_connections): 종류·주소·인증(API 키 암호화 저장 또는 Anthropic ID 페더레이션)·노출 모델·옵션.
- 모델 참조(ref): "<연결 id>:<모델 id>". 모델 id 에 ":" 가 포함될 수 있으므로(ollama "llama3:8b") 첫 ":" 에서만 분리한다.
  개인 API 키는 ref "personal" 로 표현한다(app.ai.config 의 개인 제공자).
- 워크스페이스 기본·고급 모델: SystemSetting ``ai.models.default`` · ``ai.models.advanced`` 에 ref 로 저장한다.
- 기존 단일 제공자 설정(``ai.provider.*`` · ``ai.wif.*``)은 스키마 단계 3(app/db/migrations.py)이 연결 하나로 이전한다.
  단계가 실행되지 않은 경로(테스트·단독 실행)를 위해 첫 AI 호출 시 ensure_migrated 가 동일하게 이전한다.
  기존 키는 삭제하지 않는다 — 이전 버전으로 롤백하면 기존 설정 그대로 동작한다.
- 비밀값(API 키·단기 토큰)은 ProviderConfig.api_key 로만 본 모듈 외부에 전달한다. 관리 화면 응답에는 마스킹 값만 포함한다.
"""
from __future__ import annotations

import json
import logging
import re
import uuid
from urllib.parse import urlsplit

from sqlalchemy import select

from app.ai.models import AIConnection
from app.ai.providers import DEFAULT_BASE, EFFORT_LEVELS, SUPPORTED, ProviderConfig, supports_vision
from app.mail.crypto import decrypt_password, encrypt_password

logger = logging.getLogger(__name__)

DEFAULT_KEY = "ai.models.default"
ADVANCED_KEY = "ai.models.advanced"
MIGRATED_KEY = "ai.connections.migrated"
LEGACY_ID_KEY = "ai.connections.legacy_id"
PERSONAL_REF = "personal"

KIND_LABELS = {
    "anthropic": "Anthropic",
    "openai": "OpenAI",
    "gemini": "Google Gemini",
    "ollama": "Ollama",
    "compatible": "OpenAI 호환",
}

# Anthropic ID 페더레이션 식별자 형식(비밀 아님)
WIF_PATTERNS = {"org": r"^[0-9a-fA-F-]{36}$", "rule": r"^fdrl_[A-Za-z0-9]+$",
                "workspace": r"^wrkspc_[A-Za-z0-9]+$", "account": r"^svac_[A-Za-z0-9]+$"}
WIF_NAMES = {"org": "조직 ID", "rule": "페더레이션 규칙 ID", "workspace": "워크스페이스 ID", "account": "서비스 계정 ID"}

MAX_MODELS = 100
MAX_MODEL_ID = 200
MAX_LABEL = 100
MAX_NAME = 100
MAX_TOKENS_LIMIT = 1_000_000

# 기존 단일 제공자 설정 키 — 이전(legacy_values)이 읽는다
LEGACY_KEYS = (
    "ai.provider.kind", "ai.provider.model", "ai.provider.advanced_model", "ai.provider.base_url",
    "ai.provider.api_key", "ai.provider.max_tokens", "ai.provider.effort", "ai.provider.refusal_fallback",
    "ai.provider.auth_mode", "ai.wif.organization_id", "ai.wif.federation_rule_id", "ai.wif.workspace_id",
    "ai.wif.service_account_id",
)


class ConnectionError_(ValueError):
    """입력 검증 실패 — 화면에 그대로 표시할 문구."""


# ─── 참조 ───
def make_ref(connection_id: str, model_id: str) -> str:
    return f"{connection_id}:{model_id}"


def parse_ref(ref: str | None) -> tuple[str, str] | None:
    if not ref or ":" not in ref:
        return None
    cid, model = ref.split(":", 1)
    if not cid or not model:
        return None
    return cid, model


# ─── 열 해석 ───
def _loads(raw, default):
    if not raw:
        return default
    try:
        v = json.loads(raw)
    except (TypeError, ValueError):
        return default
    return v if isinstance(v, type(default)) else default


def _models_from_raw(raw) -> list[dict]:
    out: list[dict] = []
    for m in _loads(raw, []):
        if isinstance(m, str):
            m = {"id": m}
        if not isinstance(m, dict) or not str(m.get("id") or "").strip():
            continue
        e = {"id": str(m["id"]).strip(), "label": str(m.get("label") or "").strip()}
        if m.get("vision") is not None:
            e["vision"] = bool(m["vision"])
        out.append(e)
    return out


def conn_models(c: AIConnection) -> list[dict]:
    return _models_from_raw(c.models)


def conn_options(c: AIConnection) -> dict:
    o = _loads(c.options, {})
    try:
        mt = max(0, int(o.get("max_tokens") or 0))
    except (TypeError, ValueError):
        mt = 0
    effort = str(o.get("effort") or "")
    return {
        "max_tokens": mt,
        "effort": effort if effort in EFFORT_LEVELS else "",
        "refusal_fallback": o.get("refusal_fallback", True) is not False,
    }


def conn_wif(c: AIConnection) -> dict:
    w = _loads(c.wif, {})
    return {k: str(w.get(k) or "").strip() for k in ("org", "rule", "workspace", "account")}


def _model_entry(c: AIConnection, model_id: str) -> dict | None:
    return next((m for m in conn_models(c) if m["id"] == model_id), None)


def _decrypt(enc: str) -> str:
    if not enc:
        return ""
    try:
        return decrypt_password(enc)
    except Exception:  # noqa: BLE001 — 키가 변경되었거나 손상 → 키 없음으로 처리
        return ""


def is_external(c: AIConnection, model_id: str = "") -> bool:
    """외부 상용 AI 여부 — 판정 기준은 app.ai.config._is_external(종류·주소)과 동일하다. model_id 는 호출부 호환용."""
    from app.ai.config import _is_external

    return _is_external(c.kind, c.base_url or "")


def uses_wif(c: AIConnection) -> bool:
    return c.kind == "anthropic" and c.auth_mode == "wif"


def wif_ready(c: AIConnection) -> bool:
    w = conn_wif(c)
    return uses_wif(c) and bool(w["org"] and w["rule"])


# ─── 조회 ───
async def list_connections(db) -> list[AIConnection]:
    return list((await db.execute(
        select(AIConnection).order_by(AIConnection.sort, AIConnection.created_at)
    )).scalars().all())


async def get_connection(db, cid: str) -> AIConnection | None:
    if not cid:
        return None
    return await db.get(AIConnection, cid)


async def default_ref(db, *, advanced: bool = False) -> str:
    from app.ai.config import _get

    return (await _get(db, ADVANCED_KEY if advanced else DEFAULT_KEY)).strip()


async def ref_target(db, ref: str | None) -> tuple[AIConnection, str] | None:
    """ref 가 가리키는 (연결, 모델) — 연결이 활성화되어 있고 모델이 노출된 경우에만. 로컬 전용 정책은 확인하지 않는다."""
    p = parse_ref(ref)
    if p is None:
        return None
    c = await get_connection(db, p[0])
    if c is None or not c.enabled or c.kind not in SUPPORTED or _model_entry(c, p[1]) is None:
        return None
    return c, p[1]


# ─── 비밀값·설정 조립 ───
async def connection_secret(db, c: AIConnection) -> str:
    """제공자 호출에 사용할 자격 — Anthropic + ID 페더레이션이면 단기 토큰, 그 외는 저장된 API 키.

    교환 실패는 빈 값과 경고 로그로 처리한다(호출부가 "키 없음"으로 처리).
    """
    if uses_wif(c):
        from app.ai import wif

        try:
            return await wif.access_token(db, {"mode": "wif", **conn_wif(c)})
        except wif.WifError as e:
            logger.warning("[ai] ID 페더레이션 토큰 실패(연결 %s): %s", c.id, e)
            return ""
    return _decrypt(c.api_key_enc)


async def build_config(db, c: AIConnection, model_id: str, *, with_secret: bool = True) -> ProviderConfig:
    opts = conn_options(c)
    extra: dict = {"effort": opts["effort"], "refusal_fallback": opts["refusal_fallback"]}
    entry = _model_entry(c, model_id)
    if entry and "vision" in entry:
        extra["vision"] = entry["vision"]
    return ProviderConfig(
        kind=c.kind, model=model_id, base_url=c.base_url or "",
        api_key=(await connection_secret(db, c)) if with_secret else "",
        max_tokens=opts["max_tokens"], extra=extra, ref=make_ref(c.id, model_id),
    )


async def resolve_model(db, connection_id: str, model_id: str, *,
                        enforce_local_only: bool = True) -> ProviderConfig | None:
    """연결의 노출 모델 하나를 ProviderConfig 로 반환. 연결이 없거나 비활성이거나 모델이 노출되지 않았으면 None.

    로컬 모델만 쓰기가 활성화되어 있으면 외부 연결·모델도 None(없는 것으로 간주).
    """
    t = await ref_target(db, make_ref(connection_id, model_id))
    if t is None:
        return None
    c, model = t
    if enforce_local_only:
        from app.ai.config import local_only

        if is_external(c, model) and await local_only(db):
            return None
    return await build_config(db, c, model)


async def resolve_ref(db, ref: str | None, **kw) -> ProviderConfig | None:
    p = parse_ref(ref)
    if p is None:
        return None
    return await resolve_model(db, p[0], p[1], **kw)


# ─── 사용자 선택지(모델 피커) ───
def _vision(c: AIConnection, m: dict) -> bool:
    extra = {"vision": m["vision"]} if "vision" in m else {}
    return supports_vision(ProviderConfig(kind=c.kind, model=m["id"], base_url=c.base_url or "", extra=extra))


async def catalog(db) -> list[dict]:
    """선택 가능한 모델 — 활성 연결의 노출 모델을 연결별로 묶는다. 로컬 전용이면 외부 연결·모델은 제외한다."""
    from app.ai.config import local_only

    lo = await local_only(db)
    dref, aref = await default_ref(db), await default_ref(db, advanced=True)
    groups: list[dict] = []
    for c in await list_connections(db):
        if not c.enabled or c.kind not in SUPPORTED:
            continue
        models = []
        for m in conn_models(c):
            ext = is_external(c, m["id"])
            if ext and lo:
                continue
            ref = make_ref(c.id, m["id"])
            models.append({"ref": ref, "id": m["id"], "label": m["label"] or m["id"], "external": ext,
                           "vision": _vision(c, m), "is_default": ref == dref, "is_advanced": ref == aref})
        if models:
            groups.append({"connection_id": c.id, "name": c.name or KIND_LABELS.get(c.kind, c.kind),
                           "kind": c.kind, "external": is_external(c), "models": models})
    return groups


async def first_available(db) -> ProviderConfig | None:
    """기본 모델을 사용할 수 없을 때(비활성·삭제·로컬 전용) 선택 가능한 첫 모델."""
    for g in await catalog(db):
        for m in g["models"]:
            cfg = await resolve_ref(db, m["ref"])
            if cfg is not None:
                return cfg
    return None


# ─── 기존 단일 설정 → 연결 ───
def legacy_values(s: dict[str, str]) -> dict | None:
    """기존 ``ai.provider.*`` · ``ai.wif.*`` 값(키 → 문자열) → 연결 열 값과 기본·고급 모델 id.

    종류가 비었거나 지원하지 않으면 None. 암호화된 키는 복호화하지 않고 그대로 복사한다.
    스키마 단계(app/db/migrations.py)와 sync_legacy 가 함께 사용한다 — 두 경로의 결과가 동일해야 한다.
    """
    def g(k: str, default: str = "") -> str:
        v = s.get(k)
        return default if v is None else str(v)

    kind = g("ai.provider.kind").strip()
    if not kind or kind not in SUPPORTED:
        return None
    model = g("ai.provider.model").strip()
    adv = g("ai.provider.advanced_model").strip()
    try:
        mt = max(0, int(g("ai.provider.max_tokens", "0") or 0))
    except ValueError:
        mt = 0
    effort = g("ai.provider.effort").strip()
    mode = g("ai.provider.auth_mode").strip()
    return {
        "kind": kind,
        "base_url": g("ai.provider.base_url"),
        "auth_mode": "wif" if (kind == "anthropic" and mode == "wif") else "api_key",
        "api_key_enc": g("ai.provider.api_key"),
        "wif": json.dumps({
            "org": g("ai.wif.organization_id").strip(), "rule": g("ai.wif.federation_rule_id").strip(),
            "workspace": g("ai.wif.workspace_id").strip(), "account": g("ai.wif.service_account_id").strip(),
        }),
        "options": json.dumps({
            "max_tokens": mt,
            "effort": effort if effort in EFFORT_LEVELS else "",
            "refusal_fallback": g("ai.provider.refusal_fallback", "true") != "false",
        }),
        "model": model,
        "advanced": adv,
        "model_ids": [x for x in dict.fromkeys([model, adv]) if x],
    }


async def _legacy_settings(db) -> dict[str, str]:
    from app.ai.config import _get

    return {k: await _get(db, k) for k in LEGACY_KEYS}


async def sync_legacy(db, *, commit: bool = True) -> AIConnection | None:
    """기존 ``ai.provider.*`` · ``ai.wif.*`` 를 "기존 설정" 연결 하나에 그대로 반영하고 기본·고급 모델로 지정한다.

    첫 AI 호출 시의 이전(ensure_migrated)과 기존 PUT /api/ai/config(set_ai_config)·설치 관리자 설정 입력
    (python -m app.cli configure) 호환 경로가 사용한다. 기존 종류가 비면(제공자 해제) 해당 연결을 삭제한다.
    """
    from app.ai.config import _get, _set

    v = legacy_values(await _legacy_settings(db))
    lid = await _get(db, LEGACY_ID_KEY)
    c = await get_connection(db, lid) if lid else None
    if v is None:
        if c is not None:
            for key in (DEFAULT_KEY, ADVANCED_KEY):
                p = parse_ref(await _get(db, key))
                if p and p[0] == c.id:
                    await _set(db, key, "")
            await db.delete(c)
        if commit:
            await db.commit()
        return None
    kind = v["kind"]
    if c is None:
        c = AIConnection(id=str(uuid.uuid4()), name=KIND_LABELS.get(kind, kind), kind=kind, sort=0,
                         base_url="", auth_mode="api_key", api_key_enc="", wif="{}", enabled=True,
                         models="[]", options="{}")
        db.add(c)
        await _set(db, LEGACY_ID_KEY, c.id)
    elif c.kind != kind:
        c.name = KIND_LABELS.get(kind, kind)
    c.kind = kind
    c.base_url = v["base_url"]
    c.auth_mode = v["auth_mode"]
    c.api_key_enc = v["api_key_enc"]
    c.wif = v["wif"]
    c.enabled = True
    c.options = v["options"]
    labels = {m["id"]: m for m in conn_models(c)} if c.models else {}
    c.models = json.dumps([labels.get(i) or {"id": i, "label": ""} for i in v["model_ids"]], ensure_ascii=False)
    await _set(db, DEFAULT_KEY, make_ref(c.id, v["model"]) if v["model"] else "")
    await _set(db, ADVANCED_KEY, make_ref(c.id, v["advanced"]) if v["advanced"] else "")
    if commit:
        await db.commit()
    return c


async def ensure_migrated(db, *, commit: bool = True) -> None:
    """기존 단일 설정을 연결로 이전한다(1회). 완료 표시가 있으면 아무것도 하지 않는다.

    보통은 스키마 단계 3 이 이미 이전하여 완료 표시가 남아 있다. 연결이 하나도 없고 기존 ``ai.provider.kind`` 가
    있을 때만 이전한다. 관리자가 연결을 모두 삭제한 뒤 기존 설정이 복원되지 않도록 완료 후 ``ai.connections.migrated`` 를 남긴다.
    """
    from app.ai.config import _get, _set

    if (await _get(db, MIGRATED_KEY)) == "1":
        return
    if (await _get(db, "ai.provider.kind")).strip() and not await list_connections(db):
        c = await sync_legacy(db, commit=False)
        if c is not None:
            logger.info("[ai] 기존 단일 제공자 설정을 연결로 이전: id=%s kind=%s", c.id, c.kind)
    await _set(db, MIGRATED_KEY, "1")
    if commit:
        await db.commit()


# ─── 관리: 검증·저장 ───
def mask_key(key: str) -> str:
    from app.ai.config import mask_key as _mask

    return _mask(key)


def _clean_models(raw) -> list[dict]:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConnectionError_("모델 목록 형식이 올바르지 않습니다")
    if len(raw) > MAX_MODELS:
        raise ConnectionError_(f"노출 모델은 {MAX_MODELS}개까지 지정할 수 있습니다")
    out: list[dict] = []
    seen: set[str] = set()
    for m in raw:
        if isinstance(m, str):
            m = {"id": m}
        if not isinstance(m, dict):
            raise ConnectionError_("모델 목록 형식이 올바르지 않습니다")
        mid = str(m.get("id") or "").strip()
        if not mid:
            continue
        if len(mid) > MAX_MODEL_ID or any(ch in mid for ch in "\r\n\t"):
            raise ConnectionError_("모델 ID 가 올바르지 않습니다")
        if mid in seen:
            continue
        seen.add(mid)
        e = {"id": mid, "label": str(m.get("label") or "").strip()[:MAX_LABEL]}
        if m.get("vision") is not None:
            e["vision"] = bool(m["vision"])
        out.append(e)
    return out


def _clean_wif(raw: dict | None) -> dict:
    out = {}
    for k in ("org", "rule", "workspace", "account"):
        v = str((raw or {}).get(k) or "").strip()
        if v and not re.match(WIF_PATTERNS[k], v):
            raise ConnectionError_(f"{WIF_NAMES[k]} 형식이 올바르지 않습니다")
        out[k] = v
    return out


def _clean_options(raw: dict | None, cur: dict) -> dict:
    o = dict(cur)
    raw = raw or {}
    if "max_tokens" in raw and raw["max_tokens"] is not None:
        try:
            mt = int(raw["max_tokens"])
        except (TypeError, ValueError) as e:
            raise ConnectionError_("최대 출력 토큰은 숫자여야 합니다") from e
        if not 0 <= mt <= MAX_TOKENS_LIMIT:
            raise ConnectionError_("최대 출력 토큰 값이 범위를 벗어났습니다")
        o["max_tokens"] = mt
    if "effort" in raw and raw["effort"] is not None:
        eff = str(raw["effort"])
        if eff and eff not in EFFORT_LEVELS:
            raise ConnectionError_("추론 강도는 low·medium·high·xhigh·max 중 하나입니다")
        o["effort"] = eff
    if "refusal_fallback" in raw and raw["refusal_fallback"] is not None:
        o["refusal_fallback"] = bool(raw["refusal_fallback"])
    return o


def same_server(kind_a: str, base_a: str | None, kind_b: str, base_b: str | None) -> bool:
    """두 설정의 전송 대상(제공자 종류와 주소의 출처)이 같은지 판정한다. 주소가 비어 있으면 제공자의 기본 주소로 비교한다."""
    def origin(kind: str, base: str | None):
        v = (base or "").strip() or DEFAULT_BASE.get(kind, "")
        p = urlsplit(v if "://" in v else "http://" + v)
        return p.scheme.lower(), (p.hostname or "").lower(), p.port or {"https": 443, "http": 80}.get(p.scheme.lower())
    try:
        return kind_a == kind_b and origin(kind_a, base_a) == origin(kind_b, base_b)
    except ValueError:
        return False


KEY_REENTRY_MSG = "제공자 주소의 호스트를 변경하려면 API 키를 다시 입력하십시오(저장된 키는 새 주소로 전송하지 않습니다)"


async def apply_connection(db, c: AIConnection, data: dict, *, creating: bool) -> AIConnection:
    """data 의 값만 변경한다(None·누락 키는 유지). api_key: None = 유지, "" = 삭제."""
    from app.ai.config import _get, _set

    before = None if creating else (c.kind, c.base_url)
    kind = data.get("kind")
    if kind is not None or creating:
        kind = (kind or "").strip()
        if kind not in SUPPORTED:
            raise ConnectionError_(f"지원하지 않는 제공자입니다: {kind or '(없음)'}")
        c.kind = kind
    if data.get("name") is not None or creating:
        name = str(data.get("name") or "").strip()[:MAX_NAME]
        c.name = name or KIND_LABELS.get(c.kind, c.kind)
    if data.get("base_url") is not None:
        c.base_url = str(data["base_url"]).strip()[:500]
    elif creating:
        c.base_url = ""
    if c.kind == "compatible" and not (c.base_url or "").strip():
        raise ConnectionError_("OpenAI 호환 연결은 주소가 필요합니다")
    mode = data.get("auth_mode")
    if mode is not None:
        if mode not in ("api_key", "wif"):
            raise ConnectionError_("인증 방식은 api_key 또는 wif 입니다")
        c.auth_mode = mode
    elif creating:
        c.auth_mode = "api_key"
    if c.kind != "anthropic":
        c.auth_mode = "api_key"   # ID 페더레이션은 Anthropic 전용
    if data.get("wif") is not None:
        c.wif = json.dumps(_clean_wif(data["wif"]))
    elif creating:
        c.wif = json.dumps(_clean_wif(None))
    if data.get("api_key") is not None:
        key = str(data["api_key"])
        c.api_key_enc = encrypt_password(key) if key else ""
    elif creating:
        c.api_key_enc = ""
    elif c.api_key_enc and not same_server(*before, c.kind, c.base_url):
        # 저장된 키는 저장 당시의 서버로만 전송한다(감사 126 과 같은 유형). 제공자 종류를 변경했거나 키를 사용하지 않는 인증 방식이면
        # 이전 키는 필요하지 않으므로 삭제한다
        if c.kind == before[0] and c.auth_mode == "api_key":
            raise ConnectionError_(KEY_REENTRY_MSG)
        c.api_key_enc = ""
    if data.get("options") is not None or creating:
        cur = conn_options(c) if not creating else {"max_tokens": 0, "effort": "", "refusal_fallback": True}
        c.options = json.dumps(_clean_options(data.get("options"), cur))
    if data.get("enabled") is not None:
        c.enabled = bool(data["enabled"])
    elif creating:
        c.enabled = True
    if data.get("models") is not None:
        c.models = json.dumps(_clean_models(data["models"]), ensure_ascii=False)
    elif creating:
        c.models = "[]"
    if not creating:
        # 워크스페이스 기본 모델을 비활성화하거나 제외하면 모든 대화가 중단된다 — 다른 기본 모델을 먼저 지정하도록 한다
        p = parse_ref(await _get(db, DEFAULT_KEY))
        if p and p[0] == c.id and (not c.enabled or _model_entry(c, p[1]) is None):
            raise ConnectionError_("워크스페이스 기본 모델이 이 연결에 있습니다. 다른 기본 모델을 먼저 지정하십시오")
        p = parse_ref(await _get(db, ADVANCED_KEY))
        if p and p[0] == c.id and (not c.enabled or _model_entry(c, p[1]) is None):
            await _set(db, ADVANCED_KEY, "")
    return c


async def create_connection(db, data: dict) -> AIConnection:
    from app.ai.config import _get, _set

    conns = await list_connections(db)
    c = AIConnection(id=str(uuid.uuid4()), sort=(max((x.sort for x in conns), default=-1) + 1))
    await apply_connection(db, c, data, creating=True)
    db.add(c)
    await db.flush()
    # 첫 연결이면 첫 노출 모델을 워크스페이스 기본으로 지정
    if not (await _get(db, DEFAULT_KEY)) and c.enabled:
        ms = conn_models(c)
        if ms:
            await _set(db, DEFAULT_KEY, make_ref(c.id, ms[0]["id"]))
    await _set(db, MIGRATED_KEY, "1")
    await db.commit()
    return c


async def update_connection(db, c: AIConnection, data: dict) -> AIConnection:
    cols = ("name", "kind", "base_url", "auth_mode", "api_key_enc", "wif", "enabled", "models", "options")
    before = {k: getattr(c, k) for k in cols}
    try:
        with db.no_autoflush:
            await apply_connection(db, c, data, creating=False)
    except ConnectionError_:
        for k, v in before.items():   # 검증 실패 시 변경한 열을 복원한다(다음 질의의 자동 flush 로 저장되지 않도록)
            setattr(c, k, v)
        raise
    await db.commit()
    return c


async def delete_connection(db, c: AIConnection) -> None:
    from app.ai.config import _get, _set

    p = parse_ref(await _get(db, DEFAULT_KEY))
    if p and p[0] == c.id:
        raise ConnectionError_("워크스페이스 기본 모델이 이 연결에 있습니다. 다른 기본 모델을 먼저 지정하십시오")
    p = parse_ref(await _get(db, ADVANCED_KEY))
    if p and p[0] == c.id:
        await _set(db, ADVANCED_KEY, "")
    if (await _get(db, LEGACY_ID_KEY)) == c.id:
        await _set(db, LEGACY_ID_KEY, "")
    await db.delete(c)
    await db.commit()


async def set_default_models(db, *, default: str | None = None, advanced: str | None = None) -> None:
    """워크스페이스 기본·고급 모델 지정. 기본은 비울 수 없고, 고급은 "" 로 해제한다."""
    from app.ai.config import _set

    if default is not None:
        if await ref_target(db, default) is None:
            raise ConnectionError_("기본 모델은 활성 연결의 노출 모델 중에서 선택해야 합니다")
        await _set(db, DEFAULT_KEY, default)
    if advanced is not None:
        if advanced and await ref_target(db, advanced) is None:
            raise ConnectionError_("고급 모델은 활성 연결의 노출 모델 중에서 선택해야 합니다")
        await _set(db, ADVANCED_KEY, advanced)
    await db.commit()


def admin_view(c: AIConnection, *, dref: str = "", aref: str = "") -> dict:
    """관리 화면용 — 비밀값은 포함하지 않는다(has_key·key_hint 만)."""
    from app.ai import wif as _wif

    key = _decrypt(c.api_key_enc)
    w = conn_wif(c)
    return {
        "id": c.id,
        "name": c.name or KIND_LABELS.get(c.kind, c.kind),
        "kind": c.kind,
        "base_url": c.base_url or "",
        "auth_mode": c.auth_mode if c.kind == "anthropic" else "api_key",
        "wif": {"organization_id": w["org"], "federation_rule_id": w["rule"], "workspace_id": w["workspace"],
                "service_account_id": w["account"], "subject": _wif.WIF_SUBJECT, "audience": _wif.WIF_AUDIENCE,
                "token_type": _wif.WIF_TOKEN_TYPE},
        "enabled": bool(c.enabled),
        "models": [{**m, "ref": make_ref(c.id, m["id"]), "external": is_external(c, m["id"]),
                    "is_default": make_ref(c.id, m["id"]) == dref,
                    "is_advanced": make_ref(c.id, m["id"]) == aref} for m in conn_models(c)],
        "options": conn_options(c),
        "has_key": bool(key) or wif_ready(c),
        "key_hint": mask_key(key),
        "external": is_external(c),
        "sort": c.sort,
    }
