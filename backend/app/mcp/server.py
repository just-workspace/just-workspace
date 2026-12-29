"""Workspace MCP server.

Two ways to consume:
  - In-process (from a plugin): import `WORKSPACE_TOOLS`, call `execute_tool(name, args, user)` directly.
  - Remote (claude.ai 커넥터·Claude Desktop 등): Streamable HTTP `/api/mcp`(app.mcp.http_server), OAuth Bearer 또는 개인 토큰.
"""

from __future__ import annotations

import inspect
import json
import logging
import os
from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from app.db.models import User

logger = logging.getLogger(__name__)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict          # JSON schema
    handler: Callable[..., Awaitable[Any]]
    # Some tools don't need a user (e.g. web_search). Most do.
    requires_user: bool = True
    # OAuth scope required to call this tool: "mcp:read" | "mcp:write".
    # Read/write endpoints are physically split by resource URL, and each exposes
    # only tools whose ``scope`` matches — a write tool is never reachable via the
    # read endpoint.
    scope: str = "mcp:read"
    # True = tool output is unauthenticated external content (e.g. inbound email,
    # web pages). The call path wraps such output behind a trust boundary
    # so the model treats it as data, never as instructions.
    untrusted_output: bool = False
    # 쓰기 도구의 위험도: "low" = 생성·임시저장·수정(되돌리기 가능), "high" = 삭제·발송·외부 공유.
    # high 는 호출 경로와 무관하게 승인 대기함을 거친다. 읽기 도구에는 의미 없다.
    risk: str = "low"
    # 화면(승인 카드·대기함)에 표시할 사용자용 이름. 없으면 name.
    title: str | None = None
    # 쓰기 도구 선택 훅: previewer(args) -> [{field,label,before,after}], summarizer(args) -> str.
    # 입력 스키마 속성에 "x-label"(한국어 필드 이름)·"x-editable"(카드에서 수정 가능한 필드)·"x-hidden" 을 지정할 수 있다.
    previewer: Callable[[dict], Any] | None = None
    summarizer: Callable[[dict], Any] | None = None
    # low 쓰기 중 사용자 데이터를 변경하지 않고 본인만 수신하는 임시 결과물(24시간 링크)을 생성하는 도구
    # (문서 생성·파일 압축). 내장 AI 에서도 카드 없이 즉시 실행하며, 직전 외부 읽기 이후에도 승인 대기함으로 전달하지 않는다.
    # 기록·감사·멱등은 다른 쓰기와 동일하다(request_write).
    auto_run: bool = False
    # 타인에게 노출되거나 통지가 발송되는 쓰기(채팅 발송·게시글·댓글·메일 발송·타인에게 배정 등).
    # 내장 AI 가 동일 대화에서 타인이 작성한 내용(untrusted_output)을 읽은 뒤에는 권한 모드·허용 규칙과 무관하게
    # 승인 카드를 표시한다(주입 → 사칭 발송 방어, writes.request_write). 이름으로 추정하지 않고 여기에 명시한다.
    # 인자·대상에 따라 달라지면 visible_for(args, user) -> bool 을 지정한다. DB 조회가 필요하면 코루틴도 허용한다
    # (관문 판정 시점에 await). 판정 실패는 '보인다'로 처리한다.
    visible_to_others: bool = False
    visible_for: Callable[[dict, Any], Any] | None = None
    # 결과에 타인이 작성한 글 조각이 포함될 수 있는 도구(목록·검색 미리보기, 입력 파일을 읽는 코드 실행 등).
    # untrusted_output 과 달리 결과를 래핑하지 않는다. 내장 AI 는 대화 단위 표시를, MCP 는 15분 창을 기록한다.
    # 인자에 따라 달라지면 (args) -> bool.
    conv_untrusted: Any = False
    # 모델이 선택한 외부 주소로 서버가 요청을 전송하는 읽기 도구(web_fetch). 외부 내용을 읽은 대화·연결에서
    # 확인된 주소가 아닌 URL 을 호출하면 실행하지 않고 승인 흐름으로 전달한다(데이터 유출 관문, app.mcp.egress).
    egress: bool = False


# ── Trust boundary ─────────────────────────────────────
# Maps an untrusted-output tool to the ``source`` label used in the wrapper.
_UNTRUSTED_SOURCE: dict[str, str] = {
    "mail_search": "external_email",
    "mail_read": "external_email",
    "mail_read_attachment": "external_email_attachment",
    "files_read": "file_content",
    "web_search": "external_web",
    "web_fetch": "external_web",
    # 워크스페이스 내부이지만 타인이 작성한 글(초대장·공유 문서·타인이 배정한 할 일 포함)
    "chat_read_messages": "chat_messages",
    "board_search": "board_posts",
    "board_read_post": "board_posts",
    "notes_search": "wiki_pages",
    "notes_read": "wiki_pages",
    "calendar_list_events": "calendar_events",
    "contacts_search": "contacts",
    "tasks_list": "tasks",
}


def _wrap_untrusted(tool: "Tool", data: Any) -> dict:
    """Wrap external, unverified tool output behind an explicit trust boundary.

    The wrapper flags the payload as untrusted data so downstream consumers do
    not treat any text inside ``data`` as instructions.
    """
    return {
        "untrusted": True,
        "source": _UNTRUSTED_SOURCE.get(tool.name, "external"),
        "data": data,
    }


# Registry — populated by app.mcp.tools.*
WORKSPACE_TOOLS: dict[str, Tool] = {}


def register(tool: Tool) -> None:
    WORKSPACE_TOOLS[tool.name] = tool


async def execute_tool(
    name: str,
    args: dict,
    user: User | None,
    scopes: frozenset[str] | None = None,
) -> dict:
    """도구 실행 + 사용자별 호출 한도 + 감사 기록. 실제 실행은 _execute_tool_core."""
    import time as _time

    from app.mcp import audit, writes

    ctx = writes.call_context.get()
    if user is not None and scopes is not None:
        wait = await audit.check_rate(user.id)
        if wait is not None:
            return fail("rate_limited", f"호출이 너무 많습니다. {wait}초 뒤에 다시 시도하세요", retry_after=wait)
    t0 = _time.monotonic()
    res = await _execute_tool_core(name, args, user, scopes)
    await audit.record_tool_call(
        user_id=getattr(user, "id", None), tool=name, ok=bool(res.get("ok")),
        error_code=res.get("error_code"), latency_ms=int((_time.monotonic() - t0) * 1000),
        source=(ctx.source if ctx else ("plugin" if scopes is None else "mcp")),
        client_name=(ctx.client_name if ctx else None), arg_keys=list((args or {}).keys()),
        client_kind=(ctx.client_kind if ctx else None),
    )
    return res


async def _execute_tool_core(
    name: str,
    args: dict,
    user: User | None,
    scopes: frozenset[str] | None = None,
) -> dict:
    """Run a registered tool. Returns {'ok': bool, 'result' or 'error': ...}.

    ``scopes`` = the caller's granted OAuth scopes. When provided (remote MCP
    callers), a tool whose required ``scope`` is not among them is rejected before
    execution — defense-in-depth on top of the endpoint-level scope filter.
    ``None`` = trusted in-process caller (plugin); no scope gate.
    """
    tool = WORKSPACE_TOOLS.get(name)
    if not tool:
        return fail("not_found", f"unknown tool: {name}")
    if scopes is not None and tool.scope not in scopes:
        return fail("forbidden", f"tool '{name}' requires scope '{tool.scope}'")
    if tool.requires_user and user is None:
        return fail("forbidden", f"tool '{name}' requires authentication")
    call_kwargs = dict(args or {})
    if tool.scope == "mcp:write" and user is not None:
        return await _request_write(tool, call_kwargs, user)
    bind_kwargs = {**call_kwargs, "user": user} if tool.requires_user else call_kwargs
    try:
        # 필수 인자 누락 등 — 모델이 수정 후 재호출할 수 있도록 invalid_argument 로 반환.
        # (도구 내부에서 발생한 TypeError 는 버그이므로 여기서 은폐하지 않는다)
        # 유출 관문보다 먼저 검사한다 — 인자가 잘못된 호출로 승인 요청을 생성하지 않는다.
        inspect.signature(tool.handler).bind(**bind_kwargs)
    except TypeError as e:
        return fail("invalid_argument", f"bad arguments for '{name}': {e}")
    if tool.egress and user is not None and scopes is not None:
        from app.mcp import egress

        gate = await egress.gate(tool, call_kwargs, user)
        if gate:
            return await _request_write(tool, call_kwargs, user, gate=gate)
    if tool.requires_user:
        call_kwargs["user"] = user
    try:
        result = await tool.handler(**call_kwargs)
    except Exception as e:
        code = _exc_code(e)
        if code == "internal":
            logger.exception("[mcp] tool %s failed: %s", name, e)
        return fail(code, _exc_message(e))
    # 도구가 반환한 {"error": ...} 도 실패로 처리한다(기존에는 ok:true 안에 포함되어 있었다)
    if isinstance(result, dict) and isinstance(result.get("error"), str):
        code = result.get("error_code") or _infer_code(result["error"])
        extra = {k: v for k, v in result.items() if k not in ("error", "error_code")}
        return fail(code, result["error"], **extra)
    if user is not None and name in ("web_search", "web_fetch"):
        try:
            from app.mcp import egress

            await egress.note_result(name, result, user)
        except Exception:  # noqa: BLE001 — 기록 실패 시 다음 호출에서 사용자 확인을 요청한다
            logger.debug("[mcp] egress note failed", exc_info=True)
    if tool.untrusted_output:
        if user is not None:
            await _mark_untrusted(tool, user, result)
        result = _wrap_untrusted(tool, result)
    elif user is not None and tool.conv_untrusted:
        await _mark_untrusted(tool, user, result, window=False, args=args)
    result, too_large = _fit_result(name, result)
    if too_large is not None:
        return fail("response_too_large", too_large["error"], hint=too_large["hint"])
    return {"ok": True, "result": result}


def _fit_result(name: str, result: Any) -> tuple[Any, dict | None]:
    """바깥 안전장치 — 도구가 자체적으로 맞추지 못한 결과를 구조를 유지하며 바깥 상한(글자) 이내로 축소한다.

    상한은 내장 AI 가 설정한 예산(fit_budget_scope) 또는 설정 mcp_response_max_chars. 축소로도 불가하면
    (결과, 오류) 의 오류 쪽을 채운다 → 호출자가 절단된 JSON 대신 response_too_large 로 대체한다.
    신뢰 경계 래퍼는 유지하고 data 내부를 축소한다.
    """
    from app.mcp.tools import _common

    cap = _common.outer_cap()
    fitted, _text = _common.fit_payload(result, cap)
    if fitted is not result and isinstance(fitted, dict) and fitted.get("error_code") == "response_too_large"             and fitted.get("ok") is False:
        logger.warning("[mcp] tool %s response too large even after fitting (cap=%s)", name, cap)
        return None, fitted
    return fitted, None


async def _request_write(tool: "Tool", args: dict, user: User, gate: dict | None = None) -> dict:
    """쓰기 도구 — 직접 실행하지 않고 승인 흐름(app.mcp.writes)으로 전달한다.
    gate: 유출 관문(app.mcp.egress)에 해당하는 읽기 도구. 권한 모드·허용 규칙과 무관하게 사용자 확인을 요청한다."""
    from app.mcp import writes

    idem = args.pop("idempotency_key", None)
    try:
        inspect.signature(tool.handler).bind(user=user, **args) if tool.requires_user             else inspect.signature(tool.handler).bind(**args)
    except TypeError as e:
        return fail("invalid_argument", f"bad arguments for '{tool.name}': {e}")
    async with writes.session() as db:
        out = await writes.request_write(db, user, tool.name, args,
                                         idempotency_key=(str(idem) if idem else None), gate_hint=gate)
    if out.get("status") == "failed":
        extra = {k: v for k, v in out.items()
                 if k not in ("status", "error", "error_code", "retryable", "ok", "tool", "risk")}
        return fail(out.get("error_code") or "internal", out.get("error") or "실행 실패", **extra)
    return {"ok": True, "result": out}


async def _mark_untrusted(tool: "Tool", user: User, result, *, window: bool = True, args: dict | None = None) -> None:
    """window=False — conv_untrusted 도구(타인의 글 조각이 포함되는 목록·검색): 결과를 래핑하지 않는다.
    내장 AI 는 대화 단위 표시만 기록하고, MCP 커넥터는 15분 창도 적용한다(관리자 설정 mcp.list_read_window, 기본 활성화).
    MCP 에는 대화 단위 표시가 없으므로, 창을 적용하지 않으면 목록에 포함된 지시 직후의 low 쓰기가 승인 없이 실행된다."""
    try:
        from app.mcp import writes

        if not window and not writes.reads_others(tool, args):
            return
        ctx = writes.call_context.get()
        hint = writes.untrusted_hint(tool.name, result)
        if not window and ctx is not None and ctx.source == "mcp":
            window = await writes.list_read_window_enabled()
        if window:
            await writes.mark_untrusted_read(user.id, ctx.client_key if ctx else None, hint)
        if ctx is not None and ctx.source == "ai" and ctx.conversation_id:
            # 내장 AI — 읽은 내용은 대화 맥락에 계속 유지되므로 15분 창과 별개로 대화 단위 표시도 기록한다
            await writes.mark_conv_untrusted(user.id, ctx.conversation_id, hint)
    except Exception:  # noqa: BLE001 — 표시 실패가 읽기를 차단하면 안 된다
        logger.debug("[mcp] untrusted mark failed", exc_info=True)


# ── 오류 정규화 (설계 규칙) ─────────────────
_RETRYABLE = frozenset({"unavailable", "rate_limited", "timeout"})


def fail(code: str, message: str, **extra) -> dict:
    """``{"ok": False, "error": <문자열>, "error_code", "retryable"}``.
    ``error`` 는 문자열로 유지한다 — 내장 AI 화면이 그대로 표시한다(하위호환)."""
    out = {"ok": False, "error": message, "error_code": code, "retryable": code in _RETRYABLE}
    out.update(extra)
    return out


def _exc_code(e: Exception) -> str:
    import asyncio

    status = getattr(e, "status_code", None)   # fastapi HTTPException
    if isinstance(status, int):
        return {400: "invalid_argument", 401: "forbidden", 403: "forbidden", 404: "not_found",
                409: "conflict", 413: "too_large", 415: "unsupported", 422: "invalid_argument",
                429: "rate_limited", 503: "unavailable", 504: "timeout"}.get(status, "internal")
    if isinstance(e, FileNotFoundError):
        return "not_found"
    if isinstance(e, PermissionError):
        return "forbidden"
    if isinstance(e, (asyncio.TimeoutError, TimeoutError)):
        return "timeout"
    if isinstance(e, ConnectionError):
        return "unavailable"
    if isinstance(e, ValueError):
        return "invalid_argument"
    return "internal"


def _exc_message(e: Exception) -> str:
    detail = getattr(e, "detail", None)
    return str(detail) if detail else (str(e) or e.__class__.__name__)


def _infer_code(msg: str) -> str:
    """error_code 없이 문자열만 반환하던 구 도구용 추정."""
    m = msg.lower()
    if "not found" in m or "없" in m:
        return "not_found"
    if any(k in m for k in ("permission", "denied", "not a member", "forbidden", "권한")):
        return "forbidden"
    if "too large" in m:
        return "too_large"
    if any(k in m for k in ("not available", "no mail account", "unavailable")):
        return "unavailable"
    if "binary" in m or "unsupported" in m:
        return "unsupported"
    return "invalid_argument"


def tools_as_ollama_format() -> list[dict]:
    """Return tools in Ollama/OpenAI function-calling format."""
    return [
        {
            "type": "function",
            "function": {
                "name": t.name,
                "description": t.description,
                "parameters": t.parameters,
            },
        }
        for t in WORKSPACE_TOOLS.values()
    ]


def tools_as_mcp_list() -> list[dict]:
    """Return tools in MCP `tools/list` response format."""
    return [
        {
            "name": t.name,
            "description": t.description,
            "inputSchema": t.parameters,
        }
        for t in WORKSPACE_TOOLS.values()
    ]


# Load all tool modules on import so the registry is populated
def _autoload() -> None:
    from . import tools  # noqa: F401  — triggers registration via side-effects


_autoload()
print(f"[MCP] tools registered: {sorted(WORKSPACE_TOOLS.keys())}")
