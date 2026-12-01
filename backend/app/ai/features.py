"""기능별 모델 지정 — 관리자가 AI 를 사용하는 기능마다 등록 연결의 모델을 선택한다(비우면 워크스페이스 기본 모델).

저장: SystemSetting ``ai.feature.<키>`` = 모델 참조("<연결 id>:<모델 id>"). 빈 값 = 기본 모델 사용.
해석: app.ai.config.resolve_provider(feature=…) · get_ai_config(feature=…) · resolve_provider_for_user(feature=…).
지정한 모델이 삭제·비활성화되었거나 로컬 모델만 쓰기로 차단되었으면 기본 모델로 대체한다.

plugin 값이 있는 항목은 해당 플러그인이 로드되어 있을 때만 관리 화면에 표시한다(해석은 플러그인 로드 여부와 무관).
플러그인은 get_ai_config(db, reveal_key=True, feature="<키>") 로 지정 모델의 설정을 받는다. 플러그인 기능을 추가하려면
아래 FEATURES 에 {"key": "<플러그인 id>.<기능>", "plugin": "<플러그인 id>"} 항목을 추가한다.
"""
from __future__ import annotations

FEATURE_PREFIX = "ai.feature."

FEATURES: tuple[dict, ...] = (
    {"key": "chat", "label": "AI 채팅", "plugin": None,
     "description": "AI 채팅의 기본 모델입니다. 사용자가 대화마다 다른 모델을 선택하면 해당 선택이 우선합니다."},
    {"key": "inline", "label": "화면 내 AI(쓰기 도우미)", "plugin": None,
     "description": "메일·문서·노트 등에서 요약·다듬기·초안을 작성하는 화면 내 AI 입니다."},
    {"key": "briefing", "label": "대시보드 브리핑", "plugin": None,
     "description": "대시보드의 오늘 브리핑(일정·메일·할 일 요약)을 작성합니다."},
)
FEATURE_KEYS = tuple(f["key"] for f in FEATURES)


def setting_key(feature: str) -> str:
    return FEATURE_PREFIX + feature


def known(feature: str | None) -> bool:
    return bool(feature) and feature in FEATURE_KEYS


async def feature_ref(db, feature: str | None) -> str:
    if not known(feature):
        return ""
    from app.ai.config import _get

    return (await _get(db, setting_key(feature))).strip()


async def get_feature_refs(db) -> dict[str, str]:
    from app.ai.config import _get

    return {k: (await _get(db, setting_key(k))).strip() for k in FEATURE_KEYS}


async def set_feature_refs(db, refs: dict[str, str], *, commit: bool = True) -> None:
    """{기능 키: 모델 참조 | ""}. 알 수 없는 키·선택할 수 없는 모델은 ValueError."""
    from app.ai import connections as conn
    from app.ai.config import _set

    clean: dict[str, str] = {}
    for k, ref in (refs or {}).items():
        if k not in FEATURE_KEYS:
            raise ValueError(f"알 수 없는 기능입니다: {k}")
        ref = (ref or "").strip()
        if ref and await conn.ref_target(db, ref) is None:
            raise ValueError("기능별 모델은 활성 연결의 노출 모델 중에서 선택해야 합니다")
        clean[k] = ref
    for k, ref in clean.items():   # 전부 검사한 뒤에 기록한다(일부만 저장되지 않도록)
        await _set(db, setting_key(k), ref)
    if commit:
        await db.commit()


def visible_features() -> list[dict]:
    """관리 화면에 표시할 기능 — 플러그인 기능은 해당 플러그인이 로드되어 있을 때만."""
    try:
        from app.plugins.loader import get_loaded_plugins

        loaded = {p.get("id") for p in get_loaded_plugins()}
    except Exception:  # noqa: BLE001
        loaded = set()
    return [dict(f) for f in FEATURES if not f["plugin"] or f["plugin"] in loaded]
