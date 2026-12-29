"""AI 설정 + 거버넌스.

- 제공자 연결은 복수로 ai_connections 에 저장한다(app.ai.connections). 워크스페이스 기본·고급 모델은 해당 연결의
  노출 모델을 가리키는 참조(ref)다. get_ai_config·resolve_provider 는 기존 시그니처 그대로 기본(또는 고급) 모델을 반환한다
  → 플러그인 등 기존 호출부는 변경되지 않는다. 기존 단일 설정(ai.provider.*)은 연결로 이전하고 기존 키는 유지한다.
- 기능별 모델(app.ai.features): feature 인자를 지정하면 관리자가 해당 기능에 지정한 모델, 없거나 사용할 수 없으면 기본 모델.
- 거버넌스(도구 허용목록·외부정책·사용자키 허용)는 SystemSetting(key/value)에 저장.
- 사용자 동의(외부 AI 데이터 접근)도 SystemSetting per-user 키로 저장.
- **ai_execute_tool**: 빌트인 AI의 유일한 데이터 접근 경로. MCP(execute_tool) 앞단에서
  거버넌스 검사 → 외부 상용 AI로 개인데이터가 무단 전송되지 않도록 통제 + 감사 로그.
"""
from __future__ import annotations

import ipaddress
import json
import logging
from urllib.parse import urlparse

from sqlalchemy import select

from app.ai import connections as _conn
from app.ai import features as _feat
from app.ai import personal
from app.ai import providers as _providers
from app.ai.providers import ProviderConfig, SUPPORTED
from app.db.models import SystemSetting, User
from app.mail.crypto import decrypt_password, encrypt_password
from app.mcp.server import WORKSPACE_TOOLS, execute_tool as _mcp_execute

logger = logging.getLogger(__name__)

# 개인 데이터 도구 판정은 app.mcp.access 로 일원화(fail-closed: 비개인 도구만 명시, 나머지는 전부 개인 데이터).
# 기존 고정 목록에는 mail_read·채팅·게시판·캘린더·연락처·할일이 누락되어, 외부 AI 데이터 접근을 비활성화해도 해당 데이터가 유출되었다.
from app.mcp.access import is_data_tool, tool_accessible  # noqa: E402


class _DataTools:
    """기존 ``name in DATA_TOOLS`` 호환 — 실제 판정은 is_data_tool."""

    def __contains__(self, name: object) -> bool:
        return isinstance(name, str) and is_data_tool(name)

    def __iter__(self):
        return iter(sorted(n for n in WORKSPACE_TOOLS if is_data_tool(n)))


DATA_TOOLS = _DataTools()


_LOCAL_HOSTS = {"localhost", "127.0.0.1", "::1", "host.docker.internal", "host.containers.internal"}


def _is_local_url(url: str) -> bool:
    """루프백/사설망 주소이면 자체 호스팅으로 간주한다."""
    if not url:
        return False
    try:
        host = (urlparse(url if "://" in url else f"http://{url}").hostname or "").lower()
    except Exception:
        return False
    if not host:
        return False
    if host in _LOCAL_HOSTS:
        return True
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return False
    return ip.is_private or ip.is_loopback


def _is_external(kind: str, base_url: str = "") -> bool:
    """외부 상용 AI 여부 — 개인데이터 도구에 동의 게이트를 적용할지 결정한다.

    - ollama: 항상 내부(로컬 서빙).
    - compatible: base_url 이 루프백/사설망이면 **자체 호스팅**이므로 내부.
      (llama.cpp llama-server, vLLM 등 직접 운영하는 OpenAI 호환 서버)
    - openai/anthropic/gemini: base_url 과 무관하게 항상 외부.
      로컬 프록시를 두더라도 최종 목적지가 상용 API 이므로 보수적으로 판정한다.

    주의: compatible + 사설주소는 "관리자가 그 주소에 무엇을 띄웠는지" 를 신뢰하는 것이다.
       사설 IP 에 상용 API 로 중계하는 프록시를 구성하면 본 판정을 우회할 수 있다.
    """
    if not kind:
        return False
    if kind == "ollama":
        return False
    if kind == "compatible" and _is_local_url(base_url):
        return False
    return True


async def _get(db, key: str, default: str = "") -> str:
    r = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    s = r.scalar_one_or_none()
    return s.value if s is not None and s.value is not None else default


async def _set(db, key: str, value: str) -> None:
    r = await db.execute(select(SystemSetting).where(SystemSetting.key == key))
    s = r.scalar_one_or_none()
    if s:
        s.value = value
    else:
        db.add(SystemSetting(key=key, value=value))


AUDIT_RETENTION_KEY = "ai.gov.audit_retention_years"
AUDIT_RETENTION_CHOICES = (1, 2, 3)
LOCAL_ONLY_KEY = "ai.gov.local_only"


def audit_retention_years(v) -> int:
    try:
        n = int(v)
    except (TypeError, ValueError):
        return 1
    return n if n in AUDIT_RETENTION_CHOICES else 1


async def local_only(db) -> bool:
    return (await _get(db, LOCAL_ONLY_KEY, "false")) == "true"


def _int(v, default: int = 0) -> int:
    try:
        return max(0, int(v))
    except (TypeError, ValueError):
        return default


# ─── 전역 제공자 설정 ───
async def _stored_key(db) -> str:
    enc = await _get(db, "ai.provider.api_key")
    if not enc:
        return ""
    try:
        return decrypt_password(enc)
    except Exception:
        return ""


async def provider_secret(db, kind: str) -> str:
    """제공자 호출에 사용할 자격 — 워크스페이스 기본 모델의 연결이 동일 종류면 해당 연결의 자격(ID 페더레이션 단기 토큰 또는 API 키).

    기본 연결이 다른 종류면 기존 단일 설정(ai.provider.* · ai.wif.*)을 확인한다.
    교환 실패는 빈 값(호출부가 "키 없음"으로 처리)과 경고 로그로 처리한다.
    """
    await _conn.ensure_migrated(db)
    t = await _conn.ref_target(db, await _conn.default_ref(db))
    if t is not None and t[0].kind == kind:
        return await _conn.connection_secret(db, t[0])
    if kind == "anthropic":
        from app.ai import wif
        s = await wif.wif_settings(db)
        if s.get("mode") == "wif":
            try:
                return await wif.access_token(db, s)
            except wif.WifError as e:
                logger.warning("[ai] ID 페더레이션 토큰 실패: %s", e)
                return ""
    return await _stored_key(db)


async def provider_secret_for(db, kind: str, base_url: str) -> str:
    """저장 전 입력값의 모델 목록 조회용 자격 — 저장된 자격과 전송 대상이 같은 경우에만 반환한다(아니면 빈 값)."""
    await _conn.ensure_migrated(db)
    t = await _conn.ref_target(db, await _conn.default_ref(db))
    saved = (t[0].base_url or "") if t is not None and t[0].kind == kind else await _get(db, "ai.provider.base_url", "")
    return await provider_secret(db, kind) if _conn.same_server(kind, saved, kind, base_url) else ""


async def _feature_target(db, feature: str | None):
    """기능에 지정된 모델의 (연결, 모델, ref) — 지정이 없거나 사용할 수 없으면(삭제·비활성·로컬 전용 차단) None."""
    fref = await _feat.feature_ref(db, feature)
    if not fref:
        return None
    t = await _conn.ref_target(db, fref)
    if t is None:
        return None
    if _conn.is_external(*t) and await local_only(db):
        return None
    return t[0], t[1], fref


async def get_ai_config(db, *, reveal_key: bool = False, feature: str | None = None) -> dict:
    """워크스페이스 기본 모델(연결)의 설정 + 거버넌스. 플러그인은 reveal_key=True 로 자격까지 받아 직접 호출한다.

    제공자 필드(kind·model·base_url·max_tokens·effort·auth_mode·wif·api_key)는 기본 모델이 가리키는 연결의 값이다.
    feature 를 지정하면 관리자가 해당 기능에 지정한 모델(사용 가능한 경우)의 값이고, feature_ref 에 그 참조를 포함한다.
    기본 모델이 없으면(미설정·연결 비활성·모델 제외) 빈 값과 configured=False.
    """
    from app.ai import wif
    await _conn.ensure_migrated(db)
    dref = await _conn.default_ref(db)
    aref = await _conn.default_ref(db, advanced=True)
    ft = await _feature_target(db, feature) if feature else None
    if ft is not None:
        c, model, fref = ft
    else:
        t = await _conn.ref_target(db, dref)
        c, model = t if t is not None else (None, "")
        fref = ""
    at = await _conn.ref_target(db, aref)
    kind = c.kind if c is not None else ""
    base = (c.base_url or "") if c is not None else ""
    opts = _conn.conn_options(c) if c is not None else {"max_tokens": 0, "effort": "", "refusal_fallback": True}
    w = _conn.conn_wif(c) if c is not None else {"org": "", "rule": "", "workspace": "", "account": ""}
    use_wif = c is not None and _conn.uses_wif(c)
    if c is None:
        key = ""
    elif reveal_key:
        key = await _conn.connection_secret(db, c)
    else:
        key = _conn._decrypt(c.api_key_enc)
    allowed_raw = await _get(db, "ai.gov.allowed_tools")
    external = bool(c is not None and _is_external(kind, base))
    return {
        "kind": kind,
        # 인증 방식 — api_key(저장된 키) | wif(워크스페이스 OIDC 서명 JWT → Anthropic 단기 토큰). 값은 모두 비밀이 아니다
        "auth_mode": "wif" if use_wif else "api_key",
        "wif": {"organization_id": w["org"], "federation_rule_id": w["rule"],
                "workspace_id": w["workspace"], "service_account_id": w["account"],
                "subject": wif.WIF_SUBJECT, "audience": wif.WIF_AUDIENCE, "token_type": wif.WIF_TOKEN_TYPE},
        "model": model,
        # "워크스페이스 고급" — 관리자가 지정한 다른(대형) 모델의 이름. 비우면 고급 선택지가 제공되지 않는다.
        "advanced_model": at[1] if at is not None else "",
        # 연결 레지스트리 참조 — 기본·고급 모델과(feature 지정 시) 기능별 모델의 "<연결 id>:<모델 id>"
        "default_ref": dref if await _conn.ref_target(db, dref) is not None else "",
        "advanced_ref": aref if at is not None else "",
        "feature_ref": fref,
        "connection_id": c.id if c is not None else "",
        "connection_name": (c.name or "") if c is not None else "",
        "base_url": base,
        "max_tokens": opts["max_tokens"],
        # Anthropic 추론 강도(빈 값 = 모델 기본)·거절 시 모델 전환(서버측 폴백, 기본 활성화)
        "effort": opts["effort"],
        "refusal_fallback": opts["refusal_fallback"],
        "api_key": key if reveal_key else ("***" if key else ""),
        "has_key": bool(key) or (c is not None and _conn.wif_ready(c)),
        "external": external,
        "configured": bool(kind and model),
        "governance": {
            "allowed_tools": json.loads(allowed_raw) if allowed_raw else [],   # [] = 전체 허용
            "external_allow_data": (await _get(db, "ai.gov.external_allow_data", "false")) == "true",
            "allow_user_keys": (await _get(db, "ai.gov.allow_user_keys", "false")) == "true",
            # 개인 AI 제공자 주소 예외(호스트:포트). 목록 밖 주소는 공인 주소로 해석될 때만 허용한다
            "user_provider_allowlist": await _personal_allowlist(db),
            # 한도 — 0 = 제한 없음. daily_limit: 사용자당 최근 24시간 질문 수, retention_days: 대화 보존 일수
            "daily_limit": _int(await _get(db, "ai.gov.daily_limit", "0")),
            "retention_days": _int(await _get(db, "ai.gov.retention_days", "0")),
            # 외부 AI 전송 전 개인정보 마스킹(기본 활성화), AI 커넥터 쓰기 허용(기본 활성화), 분당 도구 호출 한도
            "mask_pii": (await _get(db, "ai.gov.mask_pii", "true")) != "false",
            "mcp_write_enabled": (await _get(db, "mcp.write_enabled", "true")).strip().lower() not in ("false", "0", "off"),
            "mcp_rate_limit_per_min": _int(await _get(db, "mcp.rate_limit_per_min", "120"), 120),
            # 관리자 › AI 운영 › 정책 — AI 감사 기록 보존(년, 1·2·3 — 개인정보 접속기록 최소 1년),
            # 로컬 모델 전용(외부 AI API 로 일체 전송하지 않음 — 외부 제공자는 해석 단계에서 제외된다)
            "audit_retention_years": audit_retention_years(await _get(db, AUDIT_RETENTION_KEY, "1")),
            "local_only": (await _get(db, LOCAL_ONLY_KEY, "false")) == "true",
            # 분석 샌드박스(code_run) — 활성화 여부(기본 활성화, 내장 AI), 외부 커넥터(MCP) 노출(기본 비활성화)
            "code_run_enabled": (await _get(db, "ai.gov.code_run_enabled", "true")) != "false",
            "code_run_mcp": (await _get(db, "ai.gov.code_run_mcp", "false")) == "true",
            # 주입 방어(기본 활성화) — 외부 내용을 읽은 뒤 확인되지 않은 외부 주소로 나가는 web_fetch 는 승인을 요청한다
            # (app.mcp.egress). 커넥터(MCP)에서 목록·검색 미리보기를 읽은 뒤 15분간 low 쓰기를 승인 대기함으로 전달한다
            "web_fetch_gate": (await _get(db, "ai.gov.web_fetch_gate", "true")).strip().lower() not in ("false", "0", "off"),
            "mcp_list_read_window": (await _get(db, "mcp.list_read_window", "true")).strip().lower() not in ("false", "0", "off"),
        },
        "available_tools": sorted(WORKSPACE_TOOLS.keys()),
        "data_tools": sorted(DATA_TOOLS),
    }


def tools_for_user(gov: dict, external: bool) -> list[str]:
    """해당 사용자의 AI 가 실제로 사용 가능한 도구 이름 — 화면의 도구 목록·개수용(실행 관문은 ai_execute_tool).

    허용목록이 비어 있으면 전체, 외부 제공자에 데이터 접근이 차단되어 있으면 개인데이터 도구는 제외한다.
    (동의 대기 상태는 제외하지 않는다 — 동의 배너로 해제 가능한 상태이기 때문이다.)
    """
    names = sorted(WORKSPACE_TOOLS.keys())
    allowed = gov.get("allowed_tools") or []
    if allowed:
        names = [n for n in names if n in allowed]
    if external and not gov.get("external_allow_data"):
        names = [n for n in names if n not in DATA_TOOLS]
    return names


async def set_ai_config(db, *, kind=None, model=None, base_url=None, api_key=None, max_tokens=None,
                        advanced_model=None, auth_mode=None, wif=None, effort=None,
                        refusal_fallback=None) -> None:
    """기존 단일 제공자 설정(PUT /api/ai/config · python -m app.cli configure) — 기존 키에 기록하고 "기존 설정" 연결로 동기화한다.

    신규 관리 화면은 연결 API(/api/ai/connections)를 사용한다. 본 경로는 첫 설정 마법사·설치 관리자·기존 스크립트 호환용이다.
    """
    if effort is not None:
        from app.ai.providers import EFFORT_LEVELS
        if effort and effort not in EFFORT_LEVELS:
            raise ValueError("추론 강도는 low·medium·high·xhigh·max 중 하나입니다")
        await _set(db, "ai.provider.effort", effort)
    if refusal_fallback is not None:
        await _set(db, "ai.provider.refusal_fallback", "true" if refusal_fallback else "false")
    if auth_mode is not None:
        if auth_mode not in ("api_key", "wif"):
            raise ValueError("인증 방식은 api_key 또는 wif 입니다")
        await _set(db, "ai.provider.auth_mode", auth_mode)
    if wif is not None:
        import re as _re
        from app.ai.wif import KEYS as _WK
        pat, names = _conn.WIF_PATTERNS, _conn.WIF_NAMES
        for k, v in wif.items():
            if k not in pat or v is None:
                continue
            v = str(v).strip()
            if v and not _re.match(pat[k], v):
                raise ValueError(f"{names[k]} 형식이 올바르지 않습니다")
            await _set(db, _WK[k], v)
    if advanced_model is not None:
        await _set(db, "ai.provider.advanced_model", advanced_model.strip())
    if api_key is None and (kind is not None or base_url is not None) and await _get(db, "ai.provider.api_key", ""):
        # 저장된 키는 저장 당시의 서버로만 전송한다(app/ai/connections.py apply_connection 과 동일한 규칙)
        old_kind, old_base = await _get(db, "ai.provider.kind", ""), await _get(db, "ai.provider.base_url", "")
        new_kind = kind if kind is not None else old_kind
        if not _conn.same_server(old_kind, old_base, new_kind, base_url if base_url is not None else old_base):
            if new_kind == old_kind:
                raise ValueError(_conn.KEY_REENTRY_MSG)
            api_key = ""
    if kind is not None:
        if kind and kind not in SUPPORTED:
            raise ValueError(f"unsupported provider: {kind}")
        await _set(db, "ai.provider.kind", kind)
    if model is not None:
        await _set(db, "ai.provider.model", model)
    if base_url is not None:
        await _set(db, "ai.provider.base_url", base_url)
    if max_tokens is not None:
        await _set(db, "ai.provider.max_tokens", str(int(max_tokens)))
    if api_key is not None:
        await _set(db, "ai.provider.api_key", encrypt_password(api_key) if api_key else "")
    # 기존 단일 설정 API 호환 — 기존 키에 기록한 값을 "기존 설정" 연결에 그대로 반영하고 해당 모델을 기본·고급으로 지정한다
    await db.flush()
    await _conn.ensure_migrated(db, commit=False)
    await _conn.sync_legacy(db, commit=False)
    await _set(db, _conn.MIGRATED_KEY, "1")
    await db.commit()


async def set_governance(db, *, allowed_tools=None, external_allow_data=None, allow_user_keys=None,
                         daily_limit=None, retention_days=None, mask_pii=None, mcp_write_enabled=None,
                         mcp_rate_limit_per_min=None, audit_retention_years=None, local_only=None,
                         code_run_enabled=None, code_run_mcp=None, user_provider_allowlist=None,
                         web_fetch_gate=None, mcp_list_read_window=None) -> None:
    if user_provider_allowlist is not None:
        allowed = personal.normalize_allowlist(user_provider_allowlist)
        await _set(db, "ai.gov.user_provider_allowlist", json.dumps(allowed))
    if audit_retention_years is not None:
        if int(audit_retention_years) not in AUDIT_RETENTION_CHOICES:
            raise ValueError("감사 로그 보관은 1·2·3년 중 하나입니다")
        await _set(db, AUDIT_RETENTION_KEY, str(int(audit_retention_years)))
    if local_only is not None:
        await _set(db, LOCAL_ONLY_KEY, "true" if local_only else "false")
    if code_run_enabled is not None:
        await _set(db, "ai.gov.code_run_enabled", "true" if code_run_enabled else "false")
    if code_run_mcp is not None:
        await _set(db, "ai.gov.code_run_mcp", "true" if code_run_mcp else "false")
    if web_fetch_gate is not None:
        await _set(db, "ai.gov.web_fetch_gate", "true" if web_fetch_gate else "false")
    if mcp_list_read_window is not None:
        await _set(db, "mcp.list_read_window", "true" if mcp_list_read_window else "false")
    if mask_pii is not None:
        await _set(db, "ai.gov.mask_pii", "true" if mask_pii else "false")
    if mcp_write_enabled is not None:
        await _set(db, "mcp.write_enabled", "true" if mcp_write_enabled else "false")
    if mcp_rate_limit_per_min is not None:
        if not 0 <= int(mcp_rate_limit_per_min) <= 10000:
            raise ValueError("분당 도구 호출 한도는 0~10000 사이여야 합니다(0 = 제한 없음)")
        await _set(db, "mcp.rate_limit_per_min", str(int(mcp_rate_limit_per_min)))
    if daily_limit is not None:
        if not 0 <= int(daily_limit) <= 100000:
            raise ValueError("하루 요청 한도는 0~100000 사이여야 합니다")
        await _set(db, "ai.gov.daily_limit", str(int(daily_limit)))
    if retention_days is not None:
        if not 0 <= int(retention_days) <= 3650:
            raise ValueError("대화 보관 기간은 0~3650일 사이여야 합니다")
        await _set(db, "ai.gov.retention_days", str(int(retention_days)))
    if allowed_tools is not None:
        await _set(db, "ai.gov.allowed_tools", json.dumps(allowed_tools))
    if external_allow_data is not None:
        await _set(db, "ai.gov.external_allow_data", "true" if external_allow_data else "false")
    if allow_user_keys is not None:
        await _set(db, "ai.gov.allow_user_keys", "true" if allow_user_keys else "false")
    await db.commit()


# ─── 사용자 동의(외부 AI 데이터 접근) ───
async def get_user_consent(db, uid: str) -> bool:
    return (await _get(db, f"ai.user.{uid}.data_consent", "false")) == "true"


async def set_user_consent(db, uid: str, consent: bool) -> None:
    await _set(db, f"ai.user.{uid}.data_consent", "true" if consent else "false")
    await db.commit()


# ─── 제공자 해석(채팅용) ───
async def resolve_provider(db, *, advanced: bool = False, feature: str | None = None) -> ProviderConfig | None:
    """워크스페이스 기본(advanced=True 면 고급) 모델의 ProviderConfig.

    feature 를 지정하면 관리자가 해당 기능에 지정한 모델을 우선 사용한다(지정이 없거나 사용할 수 없으면 기본 모델).
    고급 모델이 지정되지 않았거나 해당 연결·모델이 없어졌으면 기본 모델로 대체한다.
    로컬 모델만 쓰기가 활성화되어 있고 해당 모델이 외부면 None(외부 제공자는 없는 것으로 간주).
    """
    await _conn.ensure_migrated(db)
    if feature:
        ft = await _feature_target(db, feature)
        if ft is not None:
            return await _conn.build_config(db, ft[0], ft[1])
    ref = await _conn.default_ref(db)
    if advanced:
        aref = await _conn.default_ref(db, advanced=True)
        if aref and await _conn.ref_target(db, aref) is not None:
            ref = aref
    return await _conn.resolve_ref(db, ref)


async def resolve_model(db, connection_id: str, model_id: str) -> ProviderConfig | None:
    """관리자 등록 연결의 노출 모델 하나 — 활성 연결·노출 모델·로컬 전용 정책을 확인한다."""
    return await _conn.resolve_model(db, connection_id, model_id)


# ─── 사용자 개인 제공자(BYO 키) ───
def _user_prefix(uid: str) -> str:
    return f"ai.user.{uid}.provider."


async def allow_user_keys(db) -> bool:
    return (await _get(db, "ai.gov.allow_user_keys", "false")) == "true"


async def get_user_provider_config(db, uid: str, *, reveal_key: bool = False) -> dict:
    p = _user_prefix(uid)
    kind = await _get(db, p + "kind")
    enc = await _get(db, p + "api_key")
    key = ""
    if enc:
        try:
            key = decrypt_password(enc)
        except Exception:
            key = ""
    return {
        "kind": kind,
        "model": await _get(db, p + "model"),
        "base_url": (_bu := await _get(db, p + "base_url")),
        "max_tokens": int(await _get(db, p + "max_tokens", "0") or 0),
        "api_key": key if reveal_key else ("***" if key else ""),
        "has_key": bool(key),
        # 화면 표시용 마스킹 값(예: sk-…a91f). 키 전체는 반환하지 않는다.
        "key_hint": mask_key(key),
        "verified_at": await _get(db, p + "verified_at") or None,
        "configured": bool(kind and await _get(db, p + "model")),
        "external": _is_external(kind, _bu),
    }


def mask_key(key: str) -> str:
    """API 키 마스킹 — 앞 3자(12자 이상인 경우에만)·뒤 4자만 유지한다."""
    if not key:
        return ""
    if len(key) < 8:
        return "…"
    head = key[:3] if len(key) >= 12 else ""
    return f"{head}…{key[-4:]}"


async def _personal_allowlist(db) -> list[str]:
    try:
        values = json.loads(await _get(db, "ai.gov.user_provider_allowlist", "[]"))
        return values if isinstance(values, list) and all(isinstance(v, str) for v in values) else []
    except ValueError:
        return []


async def personal_target(db, kind: str, base_url: str) -> personal.Target:
    """개인 AI 제공자 접속 대상 검증 — 사설·루프백 등 내부 주소는 관리자 허용 목록에 있을 때만(SSRF 차단)."""
    base = base_url or _providers.DEFAULT_BASE.get(kind, "")
    return await personal.validate(base, await _personal_allowlist(db),
                                   builtin=not base_url and kind in ("openai", "anthropic", "gemini"))


async def set_user_provider(db, uid: str, *, kind=None, model=None, base_url=None, api_key=None, max_tokens=None) -> None:
    p = _user_prefix(uid)
    effective_kind = kind if kind is not None else await _get(db, p + "kind")
    effective_base = base_url if base_url is not None else await _get(db, p + "base_url")
    if effective_kind or effective_base:
        await personal_target(db, effective_kind, effective_base)
    if api_key is None and await _get(db, p + "api_key"):
        # 저장된 키는 저장 당시의 서버로만 전송한다(connections.apply_connection 과 같은 규칙)
        old_kind = await _get(db, p + "kind")
        if not _conn.same_server(old_kind, await _get(db, p + "base_url"), effective_kind, effective_base):
            if effective_kind == old_kind:
                raise ValueError(_conn.KEY_REENTRY_MSG)
            api_key = ""
    # 연결 대상이 변경되면 "연결 확인됨" 표시를 제거한다(재시험 필요)
    if (kind is not None and kind != await _get(db, p + "kind")) or \
            (base_url is not None and base_url != await _get(db, p + "base_url")) or api_key is not None:
        await _set(db, p + "verified_at", "")
    if kind is not None:
        if kind and kind not in SUPPORTED:
            raise ValueError(f"unsupported provider: {kind}")
        await _set(db, p + "kind", kind)
    if model is not None:
        await _set(db, p + "model", model)
    if base_url is not None:
        await _set(db, p + "base_url", base_url)
    if max_tokens is not None:
        await _set(db, p + "max_tokens", str(int(max_tokens)))
    if api_key is not None:
        await _set(db, p + "api_key", encrypt_password(api_key) if api_key else "")
    await db.commit()


async def clear_user_provider(db, uid: str) -> None:
    p = _user_prefix(uid)
    for k in ("kind", "model", "base_url", "max_tokens", "api_key", "verified_at"):
        await _set(db, p + k, "")
    await db.commit()


async def resolve_user_provider(db, uid: str) -> ProviderConfig | None:
    p = _user_prefix(uid)
    kind = await _get(db, p + "kind")
    model = await _get(db, p + "model")
    if not kind or not model:
        return None
    base = await _get(db, p + "base_url")
    try:
        target = await personal_target(db, kind, base)
    except ValueError:
        return None  # 기존 저장값도 사용 전에 다시 검사한다.
    if _is_external(kind, base) and await local_only(db):
        return None   # 로컬 모델 전용 — 외부 개인 키도 사용하지 않는다
    enc = await _get(db, p + "api_key")
    key = ""
    if enc:
        try:
            key = decrypt_password(enc)
        except Exception:
            key = ""
    return ProviderConfig(
        kind=kind, model=model, base_url=base, api_key=key,
        max_tokens=int(await _get(db, p + "max_tokens", "0") or 0),
        personal_target=target,
    )


async def resolve_provider_for_user(db, user: User, feature: str | None = "chat") -> tuple[ProviderConfig | None, bool]:
    """사용자 기본 모델(설정 › AI)에 따라 제공자를 선택한다. (cfg, is_personal) 반환.

    feature = 해당 호출의 기능(app.ai.features). 사용자가 개인 키·고급을 명시하지 않았으면 관리자가 해당 기능에
    지정한 모델, 없으면 워크스페이스 기본. 그것도 사용할 수 없으면 선택 가능한 첫 등록 모델.

    - "personal": 개인 키 허용 + 개인 설정이 있으면 해당 설정(없으면 워크스페이스 기본)
    - "workspace_advanced": 관리자가 고급 모델을 지정했으면 해당 모델(없으면 기본 모델)
    - "workspace": 워크스페이스 기본
    - 미지정(기존 사용자): 기존 동작 — 개인 설정이 있으면 개인, 아니면 전역
    """
    choice = await _get(db, _pref_prefix(user.id) + "default_model")
    if choice in ("", "personal") and await allow_user_keys(db):
        up = await resolve_user_provider(db, user.id)
        if up is not None:
            return up, True
    if choice == "workspace_advanced":
        cfg = await resolve_provider(db, advanced=True)
    else:
        cfg = await resolve_provider(db, feature=feature)
    if cfg is None:
        # 기본 모델을 사용할 수 없으면(비활성·삭제·로컬 전용으로 외부 차단) 선택 가능한 다른 등록 모델로 대체
        cfg = await _conn.first_available(db)
    return cfg, False


async def chat_default_ref(db) -> str:
    """대화에서 별도로 선택하지 않을 때의 등록 모델 참조(자격 조회 없이) — 기능별 모델 "AI 채팅" → 워크스페이스 기본.

    로컬 전용으로 차단되었거나 사용할 수 없으면 선택 가능한 첫 모델, 그것도 없으면 "".
    """
    ft = await _feature_target(db, "chat")
    if ft is not None:
        return ft[2]
    dref = await _conn.default_ref(db)
    t = await _conn.ref_target(db, dref)
    if t is not None and not (_conn.is_external(*t) and await local_only(db)):
        return dref
    for g in await _conn.catalog(db):
        for m in g["models"]:
            return m["ref"]
    return ""


MODEL_GONE_MSG = "이 대화에서 선택한 모델을 더 이상 사용할 수 없어 기본 모델로 답변합니다"
LOCAL_ONLY_PERSONAL_MSG = "로컬 모델만 쓰기가 활성화되어 있어 외부 AI 의 개인 API 키는 사용할 수 없습니다"
LOCAL_ONLY_MODEL_MSG = "로컬 모델만 쓰기가 활성화되어 있어 외부 AI 모델은 선택할 수 없습니다"


async def resolve_ref_for_user(db, user: User, ref: str | None) -> tuple[ProviderConfig | None, bool]:
    """대화별 모델 참조 → (cfg, is_personal). "personal" = 개인 API 키(허용·설정된 경우), 그 외는 등록 연결의 모델."""
    if not ref:
        return None, False
    if ref == _conn.PERSONAL_REF:
        if not await allow_user_keys(db):
            return None, True
        return await resolve_user_provider(db, user.id), True
    return await _conn.resolve_ref(db, ref), False


async def validate_model_ref(db, user: User, ref: str) -> str | None:
    """대화에 저장하기 전 검사 — 사용할 수 없으면 사유 문구, 사용할 수 있으면 None."""
    if ref == _conn.PERSONAL_REF:
        if not await allow_user_keys(db):
            return "관리자가 개인 API 키를 허용하지 않았습니다"
        if await resolve_user_provider(db, user.id) is None:
            pc = await get_user_provider_config(db, user.id)
            if pc["configured"] and pc["external"] and await local_only(db):
                return LOCAL_ONLY_PERSONAL_MSG
            return "저장된 내 API 키 설정이 없습니다"
        return None
    t = await _conn.ref_target(db, ref)
    if t is None:
        return "선택할 수 없는 모델입니다"
    if _conn.is_external(*t) and await local_only(db):
        return LOCAL_ONLY_MODEL_MSG
    return None


async def resolve_for_conversation(db, user: User, conv) -> tuple[ProviderConfig | None, bool, str | None]:
    """대화의 모델 → (cfg, is_personal, notice).

    대화에 선택한 모델(model_ref)이 있으면 해당 모델, 없으면 사용자 기본 모델(resolve_provider_for_user — 기능 "chat").
    선택한 모델이 삭제·비활성화되었거나 정책으로 차단되었으면 대화의 선택을 지우고 기본 모델로 대체하며 notice 를 반환한다.
    (선택을 지운 변경은 호출부가 커밋한다.)
    """
    ref = getattr(conv, "model_ref", None) if conv is not None else None
    notice = None
    if ref:
        cfg, personal = await resolve_ref_for_user(db, user, ref)
        if cfg is not None:
            return cfg, personal, None
        logger.info("[ai] 대화 모델을 사용할 수 없어 기본 모델로 대체: conv=%s ref=%s", getattr(conv, "id", None), ref)
        conv.model_ref = None
        notice = MODEL_GONE_MSG
    cfg, personal = await resolve_provider_for_user(db, user)
    return cfg, personal, notice


# ─── 사용자 AI 기본값(설정 › AI: 기본 모델·도구 기본값·내 지침) ───
DEFAULT_MODEL_CHOICES = ("workspace", "workspace_advanced", "personal")
# 화면의 도구 스위치 → 실제 도구 이름(접두). 여기에 없는 도구(채팅·게시판·노트 등)는 스위치와 무관.
TOOL_GROUPS: dict[str, tuple[str, ...]] = {
    "mail": ("mail_",),
    "files": ("files_", "pdf_", "docx_", "xlsx_", "pptx_"),
    "calendar": ("calendar_",),
    "web": ("web_search", "web_fetch"),
}
DEFAULT_TOOL_PREFS = {"mail": True, "files": True, "calendar": True, "web": False}
MAX_INSTRUCTIONS = 2000


def _pref_prefix(uid: str) -> str:
    return f"ai.user.{uid}.pref."


def tool_group(name: str) -> str | None:
    for g, prefixes in TOOL_GROUPS.items():
        if any(name.startswith(px) for px in prefixes):
            return g
    return None


def tool_enabled_by_prefs(name: str, prefs_tools: dict) -> bool:
    g = tool_group(name)
    return True if g is None else bool(prefs_tools.get(g, DEFAULT_TOOL_PREFS.get(g, True)))


async def get_user_ai_prefs(db, uid: str) -> dict:
    p = _pref_prefix(uid)
    raw = await _get(db, p + "tools")
    tools = dict(DEFAULT_TOOL_PREFS)
    if raw:
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                tools.update({k: bool(v) for k, v in d.items() if k in TOOL_GROUPS})
        except ValueError:
            pass
    choice = await _get(db, p + "default_model")
    return {
        "default_model": choice if choice in DEFAULT_MODEL_CHOICES else "",
        "tools": tools,
        "instructions": await _get(db, p + "instructions"),
    }


async def set_user_ai_prefs(db, uid: str, *, default_model=None, tools=None, instructions=None) -> dict:
    p = _pref_prefix(uid)
    if default_model is not None:
        if default_model not in DEFAULT_MODEL_CHOICES:
            raise ValueError("기본 모델 선택이 올바르지 않습니다")
        await _set(db, p + "default_model", default_model)
    if tools is not None:
        cur = (await get_user_ai_prefs(db, uid))["tools"]
        cur.update({k: bool(v) for k, v in tools.items() if k in TOOL_GROUPS})
        await _set(db, p + "tools", json.dumps(cur))
    if instructions is not None:
        text = instructions.strip()
        if len(text) > MAX_INSTRUCTIONS:
            raise ValueError(f"지침은 {MAX_INSTRUCTIONS}자 이하로 작성하십시오")
        await _set(db, p + "instructions", text)
    await db.commit()
    return await get_user_ai_prefs(db, uid)


def compose_system(instructions: str, conv_system: str) -> str | None:
    """내 지침(모든 대화) + 대화별 시스템 프롬프트."""
    parts = [x.strip() for x in (instructions or "", conv_system or "") if x and x.strip()]
    return "\n\n".join(parts) or None


# ─── MCP 단일 관문(거버넌스 검사 후 실행) ───
def is_write_tool(name: str) -> bool:
    """읽기 전용(mcp:read)이 아닌 도구 — 미등록 도구도 쓰기로 간주한다."""
    t = WORKSPACE_TOOLS.get(name)
    return t is None or getattr(t, "scope", "mcp:write") != "mcp:read"


async def ai_execute_tool(db, name: str, args: dict, user: User, *, provider_external: bool,
                          confirmed: bool = False, conversation_id: str | None = None,
                          client_name: str = "내장 AI", client_kind: str = "builtin_web") -> dict:
    """AI 도구 호출의 유일한 경로. 정책 위반 시 차단(데이터 외부유출 방지) + 감사 로그.

    쓰기 도구는 모델의 호출만으로는 실행하지 않는다 — 대화에 유입된 외부 입력(메일 본문·웹
    결과)이 모델을 유도하여 쓰기를 유발할 수 있기 때문이다. 사용자가 확인 토큰으로 승인한 호출
    (confirmed=True, POST /api/ai/tools/confirm)만 실행한다. 읽기 도구는 mcp:read 스코프로만 실행된다.
    """
    cfg = await get_ai_config(db)
    gov = cfg["governance"]
    allowed = gov["allowed_tools"]
    if allowed and name not in allowed:
        logger.info("[ai-tool][deny:allowlist] user=%s tool=%s", user.id, name)
        return {"ok": False, "error": f"도구 '{name}'는 AI에 허용되지 않았습니다(관리자 설정)"}
    if not tool_enabled_by_prefs(name, (await get_user_ai_prefs(db, user.id))["tools"]):
        logger.info("[ai-tool][deny:user-pref] user=%s tool=%s", user.id, name)
        return {"ok": False, "error": f"도구 '{name}'는 내 AI 설정에서 꺼져 있습니다(설정 › AI 설정)"}
    if name in DATA_TOOLS and provider_external:
        if not gov["external_allow_data"]:
            logger.info("[ai-tool][deny:external] user=%s tool=%s", user.id, name)
            return {"ok": False, "error": "외부 AI의 개인데이터 접근이 비활성화되어 있습니다(관리자 설정)"}
        if not await get_user_consent(db, user.id):
            logger.info("[ai-tool][deny:consent] user=%s tool=%s", user.id, name)
            return {"ok": False, "error": "외부 AI 데이터 접근에 대한 사용자 동의가 필요합니다"}
    if not await tool_accessible(db, user, name):
        # MCP 와 동일한 관문 — 관리자가 비활성화한 모듈·그룹 권한이 없는 기능은 AI 로도 사용할 수 없다
        logger.info("[ai-tool][deny:module/rbac] user=%s tool=%s", user.id, name)
        return {"ok": False, "error_code": "forbidden",
                "error": f"도구 '{name}'를 쓸 권한이 없거나 해당 기능이 꺼져 있습니다"}
    write = is_write_tool(name)
    logger.info("[ai-tool][run] user=%s tool=%s external=%s write=%s confirmed=%s args=%s",
                user.id, name, provider_external, write, confirmed, json.dumps(args, ensure_ascii=False)[:200])
    # 쓰기 도구는 실행하지 않고 승인 요청(app.mcp.writes)을 생성한다 — low 는 채팅 카드 [실행],
    # high 는 승인 대기함. 대화에 유입된 외부 입력(메일 본문·웹 결과)이 모델을 유도하더라도 사용자 승인을 거친다.
    # confirmed=True(기존 확인 토큰 경로)는 사용자가 이미 승인한 것이므로 요청 생성 직후 승인한다.
    from app.mcp import writes

    if write and await writes.get_permission_mode(db, user.id) == "plan":
        # 계획 모드(Claude Code plan) — 쓰기 요청 자체를 생성하지 않는다. 모델은 계획을 텍스트로 출력한다
        return {"ok": False, "error_code": "plan_mode",
                "error": "계획 모드입니다. 아무것도 실행하지 말고, 할 일을 단계별 계획으로 정리해 사용자에게 보여 주세요. "
                         "사용자가 모드를 바꾸면 그때 실행합니다."}
    ctx_token = writes.call_context.set(writes.CallContext(
        source="ai", client_name=client_name, client_kind=client_kind,
        client_key=conversation_id or f"ai:{user.id}",
        conversation_id=conversation_id))
    try:
        res = await _mcp_execute(name, args, user,
                                 scopes=frozenset({"mcp:read", "mcp:write"}) if write else frozenset({"mcp:read"}))
    finally:
        writes.call_context.reset(ctx_token)
    if (write or getattr(WORKSPACE_TOOLS.get(name), "egress", False)) and confirmed and res.get("ok"):
        rid = (res.get("result") or {}).get("request_id")
        if rid and (res["result"].get("status") in ("pending_confirmation", "pending_approval")):
            try:
                req = await writes.approve(db, user, rid)
                return {"ok": req.status == "executed", "result": writes._model_view(req),
                        **({} if req.status == "executed" else {"error": req.error or req.status})}
            except writes.WriteError as e:
                return {"ok": False, "error": e.message, "error_code": e.code}
    # 유출 관문(app.mcp.egress)에 걸린 읽기 도구(web_fetch)도 쓰기와 동일한 카드·대기함 흐름을 거친다
    gated = write or bool(getattr(WORKSPACE_TOOLS.get(name), "egress", False))
    pend = res.get("result") if res.get("ok") and isinstance(res.get("result"), dict) else {}
    if gated and pend.get("request_id") and pend.get("status") in ("pending_confirmation", "pending_approval"):
        # 화면이 카드(또는 대기함 안내)를 렌더링하도록 표시. 모델에는 "실행하지 않았다"가 전달된다.
        res["needs_confirmation"] = True
        res["write_request_id"] = res["result"].get("request_id")
    return res
