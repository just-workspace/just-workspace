"""외부 주소로 나가는 읽기 도구(web_fetch 등)의 유출 관문.

web_fetch 는 읽기 도구이나, 모델이 선택한 URL 로 서버가 GET 요청을 전송한다. 외부 내용(메일·웹·타인이 작성한 글)에
주입된 지시를 읽은 모델이 ``https://공격자/?q=<워크스페이스 데이터>`` 를 호출하면 승인 없이 데이터가 쿼리 문자열이나
경로에 포함되어 전송된다. 본 모듈은 해당 경로를 차단한다.

판정(:func:`gate`):
  1. 도구에 ``Tool.egress`` 가 지정되어 있고, 호출이 내장 AI 또는 MCP 커넥터에서 온 경우에만 적용한다
     (플러그인 등 프로세스 내 호출은 대상이 아니다).
  2. 같은 대화(내장 AI) 또는 같은 연결(MCP 15분 창)에서 외부 내용을 읽은 표시가 없으면 그대로 실행한다.
  3. 읽은 표시가 있어도 요청 URL 이 확인된 주소와 정확히 같으면 그대로 실행한다. 확인된 주소는 사용자가 이 대화에
     직접 입력한 메시지의 URL, 같은 대화·연결의 web_search 결과 URL, web_fetch 가 실제로 요청한 주소(요청·최종 주소)
     이다. 이러한 주소는 모델이 데이터를 삽입하여 생성한 것이 아니다.
     web_fetch 결과의 링크(include_links)는 기록하지 않는다. 링크는 외부 페이지가 정한 내용이므로
     https://evil.example/a … /z 와 같은 열거형 링크를 포함하면, 어느 링크를 여는지로 데이터를 승인 없이 전송할 수 있다.
  4. 그 외의 주소는 승인 흐름(writes.request_write)으로 전달한다 — 내장 AI 는 채팅 카드, MCP 는 승인 대기함.
     권한 모드·허용 규칙으로 생략할 수 없다(사유 코드 ``writes.GATE_EGRESS``).

관리자 설정 ``ai.gov.web_fetch_gate``(기본 활성화)로 비활성화할 수 있다. Redis 를 조회하지 못하면 확인된 주소가 없는
것으로 처리한다(fail-closed). 형식이 잘못된 주소(http·https 아님, 호스트 없음 등)는 관문의 대상이 아니다 — 도구가
접속 전에 같은 검사(safe_fetch.check_url)로 거절하므로 불필요한 승인 요청만 발생한다.

한계(MCP 커넥터): MCP 호출에는 대화 단위 표시가 없으므로 연결 단위 15분 창(recent_untrusted)에만 의존한다. 15분이
지나면 확인되지 않은 URL 의 web_fetch 가 즉시 실행된다. 확인된 주소의 집합도 MCP 에서는 연결(client) 단위로 30일 동안
모든 대화가 공유한다. 쓰기 관문과 동일한 구조적 한계이다.
"""

from __future__ import annotations

import logging
import re
from urllib.parse import urlsplit, urlunsplit

logger = logging.getLogger(__name__)

GATE_SETTING = "ai.gov.web_fetch_gate"
SEEN_TTL = 30 * 86400            # 대화 단위 표시·대화 허용 규칙과 동일한 30일
SEEN_MAX_ADD = 200               # 한 번에 기록하는 주소 수 상한
USER_MSG_SCAN = 200              # 사용자 메시지에서 주소를 찾을 최근 메시지 수

_URL_RE = re.compile(r"https?://[^\s<>\"'`\])}]+", re.IGNORECASE)
_TRAIL = ".,;:!?。、"


def norm_url(u: object) -> str | None:
    """비교용 정규형 — 앞뒤 공백과 프래그먼트(#…)를 제거하고 스킴·호스트를 소문자로 변환한다. http(s) 가 아니면 None.
    프래그먼트는 서버로 전송되지 않으므로 비교에서 제외한다. 끝의 문장 부호는 제거하지 않는다(실제 요청 주소와 일치해야 한다)."""
    if not isinstance(u, str):
        return None
    s = u.strip()
    if not s:
        return None
    try:
        p = urlsplit(s)
    except ValueError:
        return None
    if p.scheme.lower() not in ("http", "https") or not p.netloc:
        return None
    path = p.path or "/"
    return urlunsplit((p.scheme.lower(), p.netloc.lower(), path, p.query, ""))


def urls_in_text(text: object) -> set[str]:
    if not isinstance(text, str) or "http" not in text.lower():
        return set()
    out = set()
    for m in _URL_RE.finditer(text):
        n = norm_url(m.group(0).rstrip(_TRAIL))   # 문장 끝의 마침표·쉼표는 주소에 포함하지 않는다
        if n:
            out.add(n)
    return out


def result_urls(tool_name: str, result: object) -> set[str]:
    """도구 결과에서 확인된 주소로 기록할 URL(web_search 결과, web_fetch 의 요청·최종 주소).

    web_fetch 결과의 links 는 외부 페이지가 정한 목록이므로 기록하지 않는다(모듈 설명 참고)."""
    data = result.get("data") if isinstance(result, dict) and result.get("untrusted") else result
    if not isinstance(data, dict):
        return set()
    raw: list = []
    if tool_name == "web_search":
        raw = [r.get("url") for r in (data.get("results") or []) if isinstance(r, dict)]
    elif tool_name == "web_fetch":
        raw = [data.get("url"), data.get("final_url")]
    out = set()
    for u in raw[:SEEN_MAX_ADD]:
        n = norm_url(u)
        if n:
            out.add(n)
    return out


def _seen_key(user_id: str, key: str | None) -> str:
    return f"ai:egress:seen:{user_id}:{key or '-'}"


async def note_seen(user_id: str, key: str | None, urls: set[str]) -> None:
    if not urls:
        return
    try:
        from app.chat.redis_client import get_redis

        r = await get_redis()
        k = _seen_key(user_id, key)
        await r.sadd(k, *list(urls)[:SEEN_MAX_ADD])
        await r.expire(k, SEEN_TTL)
    except Exception:  # noqa: BLE001 — 기록 실패 시 다음 호출에서 사용자 확인을 요청한다
        logger.debug("[mcp-egress] seen note failed", exc_info=True)


async def _seen(user_id: str, key: str | None, url: str) -> bool:
    try:
        from app.chat.redis_client import get_redis

        r = await get_redis()
        return bool(await r.sismember(_seen_key(user_id, key), url))
    except Exception:  # noqa: BLE001 — 판정 불가 시 확인되지 않은 주소로 처리한다
        return False


async def _user_message_urls(user_id: str, conv_id: str | None) -> set[str]:
    """이 대화에서 사용자가 직접 입력한 메시지의 URL."""
    if not conv_id:
        return set()
    try:
        from sqlalchemy import select

        from app.ai.models import AIMessage
        from app.mcp import writes

        async with writes.session() as db:
            rows = (await db.execute(
                select(AIMessage.content).where(AIMessage.conversation_id == conv_id,
                                                AIMessage.user_id == user_id, AIMessage.role == "user")
                .order_by(AIMessage.created_at.desc()).limit(USER_MSG_SCAN))).scalars().all()
    except Exception:  # noqa: BLE001
        logger.debug("[mcp-egress] user message lookup failed", exc_info=True)
        return set()
    out: set[str] = set()
    for c in rows:
        out |= urls_in_text(c)
    return out


async def gate_enabled() -> bool:
    try:
        from app.mcp import access, writes

        async with writes.session() as db:
            return await access._bool_setting(db, GATE_SETTING, True)
    except Exception:  # noqa: BLE001
        return True


def _url_well_formed(url: object) -> bool:
    """도구가 접속 전에 거절하지 않을 주소인지 판정한다(safe_fetch.check_url 과 동일한 검사, 이름 해석 없음)."""
    from app.mcp.filetools import safe_fetch

    try:
        safe_fetch.check_url(url)  # type: ignore[arg-type]
    except safe_fetch.FetchError:
        return False
    return True


def _seen_scope(ctx) -> str | None:
    return ctx.conversation_id or ctx.client_key


async def gate(tool, args: dict | None, user) -> dict | None:
    """승인이 필요하면 승인 카드에 포함할 hint(gate 포함), 아니면 None."""
    from app.mcp import writes

    if not getattr(tool, "egress", False) or user is None:
        return None
    if not _url_well_formed((args or {}).get("url")):
        return None   # 도구가 접속 전에 같은 사유로 거절한다 — 승인 요청을 생성하지 않는다
    ctx = writes.call_context.get()
    if ctx is None or ctx.source not in ("ai", "mcp"):
        return None
    hint = await writes.recent_untrusted(user.id, ctx.client_key)
    if not hint and ctx.source == "ai":
        hint = await writes.conv_untrusted(user.id, ctx.conversation_id)
    if not hint:
        return None
    if not await gate_enabled():
        return None
    url = norm_url((args or {}).get("url"))
    if url:
        if await _seen(user.id, _seen_scope(ctx), url):
            return None
        if ctx.source == "ai" and url in await _user_message_urls(user.id, ctx.conversation_id):
            return None
    return {**hint, "gate": writes.GATE_EGRESS, "egress_url": (args or {}).get("url")}


async def note_result(tool_name: str, result: object, user, *, ctx=None, scope: str | None = None) -> None:
    """성공한 web_search·web_fetch 결과의 주소를 확인된 주소로 기록한다."""
    if user is None or tool_name not in ("web_search", "web_fetch"):
        return
    if scope is None:
        from app.mcp import writes

        ctx = ctx or writes.call_context.get()
        if ctx is None:
            return
        scope = _seen_scope(ctx)
    await note_seen(user.id, scope, result_urls(tool_name, result))
