"""MCP server exposed over Streamable HTTP for remote clients (claude.ai custom
connector, Claude Code CLI, etc.).

This is the only remote transport. 이전의 SSE 전송(/api/mcp/sse, /api/mcp/messages/)은 제거하였다 — 라우트가 /api/mcp
Mount 뒤에 등록되어 도달할 수 없었고, 세션을 워커 메모리에 보관하므로 다중 워커에서는 동작할 수 없다(감사 75).

Auth: every request carries an OAuth **Bearer** access token minted
by the built-in OAuth provider. We verify signature, ``exp``, ``aud`` (must equal this
endpoint's resource URL) and ``scope`` (must contain the endpoint's required
scope). The real user is resolved from the token ``sub`` and bound to every tool
call — there is no ``MCP_ADMIN_USERNAME`` fallback. Unauthenticated/invalid
requests get **401** + a ``WWW-Authenticate`` header pointing at the protected
resource metadata, never 200.

Tool exposure: both ``tools/list`` and ``tools/call`` are filtered by the
module on/off state (``app.modules.registry``) and per-user RBAC grants
(``app.groups.service``) for the resolved user.

The endpoint is modelled as a resource-aware :class:`MCPEndpoint`. There are
three resources with distinct ``aud``. ``/api/mcp`` is the connector URL: it
requires ``mcp:read`` and additionally exposes the write tools when the token
carries ``mcp:write`` (and the administrator allows connector writes).
``/api/mcp/read`` (read tools only, whatever the token carries) and
``/api/mcp/write`` (requires ``mcp:write``) keep working for connectors that were
registered with those URLs; ``/api/mcp/read`` is also offered to users who want a
connector that can never write. Write calls are not executed directly but go
through ``app.mcp.writes`` — immediate for low-risk, approval queue for high-risk.
"""

from __future__ import annotations

import contextlib
import hmac
import json
import logging
import time as _time
from contextvars import ContextVar
from dataclasses import dataclass

import jwt
from jwt import PyJWTError as JWTError
from mcp.server import Server
from mcp.server.context import ServerRequestContext
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.types import (
    CallToolRequestParams,
    CallToolResult,
    ListToolsResult,
    PaginatedRequestParams,
    TextContent,
    Tool as McpTool,
)
from sqlalchemy import select
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Mount, Route
from starlette.types import Receive, Scope, Send

from app.config import get_settings
from app.db.models import SystemSetting, User
from app.db.session import async_session
from app.groups import service as groups_service
from app.modules.registry import _module_key, is_module_enabled
from app.mcp.server import WORKSPACE_TOOLS, execute_tool, fail
from app.mcp import pat_store, revocation
# Reuse the OAuth provider token signing algorithm so this validator matches the
# provider's ``_create_access_token`` exactly (same key = settings.secret_key).
from app.auth.oauth_provider import JWT_ALGORITHM

logger = logging.getLogger(__name__)
settings = get_settings()


# ── Tool → module map ──────────────────────────────────
# Maps each registered tool to the module_id that gates it. Tools with no
# backing module (module_id None) are always available (e.g. web_search).
# TOOL_MODULE 은 app.mcp.access 로 이전했다(내장 AI 와 공유). 구 import 경로 호환용 재수출.
from app.mcp.access import TOOL_MODULE, module_enabled as _access_module_enabled, tool_accessible  # noqa: E402,F401
from app.mcp.access import write_enabled as _access_write_enabled  # noqa: E402
from app.mcp.access import mcp_exposed as _access_mcp_exposed  # noqa: E402


# ── Per-request auth context (bound before the transport runs) ─
@dataclass
class McpContext:
    """Resolved caller identity for the current MCP request/connection."""
    user: User | None
    scopes: frozenset[str]
    resource: str
    # The tool-scope filter for this request (see ``_endpoint_scope``): "mcp:read"
    # exposes read tools only, "mcp:write" exposes read and write tools. On the
    # unified endpoint it follows the token's own scope; on the others it is the
    # endpoint's required scope.
    endpoint_scope: str = "mcp:read"
    client_id: str | None = None
    internal: bool = False  # True = static-key internal-tools mode (no user)
    # 승인 카드·대기함에 표시할 요청 출처. claude_app | personal_token
    client_name: str | None = None
    client_kind: str | None = None
    # 토큰 발급 시각(OAuth iat) 또는 연결 시각(개인 토큰) — 그 이후 연결이 해제되었으면 거부한다(app.mcp.revocation)
    issued_at: float | None = None


# ContextVar is copied into the transport's per-request task by anyio, so tool
# handlers read the correct caller even under concurrent requests / 8 workers.
_mcp_ctx: ContextVar[McpContext | None] = ContextVar("mcp_ctx", default=None)


# ── Endpoint description (resource-aware; separate read/write resources) ─
@dataclass
class MCPEndpoint:
    path: str            # ASGI route path
    resource: str        # token ``aud`` must equal this (char-for-char)
    required_scope: str  # token ``scope`` must contain this
    metadata_path: str   # protected-resource metadata path (for WWW-Authenticate)
    # scopes advertised back to the client in the challenge (informational)
    advertise_scopes: str = ""
    # 통합 주소: mcp:read 로 연결하고, 토큰에 mcp:write 가 있으면 쓰기 도구도 노출한다
    unified: bool = False


def _app_base() -> str:
    return settings.app_url.rstrip("/")


def _mcp_base() -> str:
    """Base URL of the MCP resource server (dedicated subdomain like
    https://mcp.example.com; falls back to app_url). Drives resource/aud +
    WWW-Authenticate. The OAuth issuer/authorize/token stay on app_url."""
    return (settings.mcp_public_url or settings.app_url).rstrip("/")


# 커넥터 주소는 ``<MCP base>/api/mcp`` 하나이다. mcp:read 로 연결되며, 사용자가 동의 화면에서 mcp:write 를 승인하고
# 관리자가 커넥터 쓰기를 허용한 경우에만 쓰기 도구를 함께 노출한다. 토큰의 스코프를 초과하는 도구는 목록에도 없고
# 호출도 거부된다(allowed_tool_names, execute_tool 의 스코프 재확인).
UNIFIED_ENDPOINT = MCPEndpoint(
    path="/api/mcp",
    resource=f"{_mcp_base()}/api/mcp",
    required_scope="mcp:read",
    metadata_path="/.well-known/oauth-protected-resource",
    advertise_scopes="mcp:read mcp:write",
    unified=True,
)


def _endpoint_scope(endpoint: MCPEndpoint, scopes) -> str:
    """도구 필터에 사용할 스코프. 통합 주소는 토큰이 mcp:write 를 가진 경우에만 쓰기 주소와 같이 동작한다."""
    if endpoint.unified and "mcp:write" in scopes:
        return "mcp:write"
    return endpoint.required_scope


# Read-only resource with its own ``aud`` (``<app>/api/mcp/read``) and its own
# protected-resource metadata. It exposes ONLY ``mcp:read`` tools, even to a token
# that carries ``mcp:write``.
READ_ENDPOINT = MCPEndpoint(
    path="/api/mcp/read",
    resource=f"{_mcp_base()}/api/mcp/read",
    required_scope="mcp:read",
    metadata_path="/.well-known/oauth-protected-resource/api/mcp/read",
    advertise_scopes="mcp:read",
)


# 쓰기 리소스 — aud ``<app>/api/mcp/write``, mcp:write 필요. 읽기+쓰기 도구를 모두 노출한다.
# 이전 버전에서 이 주소로 등록한 커넥터를 위해 유지한다. 새 연결은 통합 주소를 사용한다.
WRITE_ENDPOINT = MCPEndpoint(
    path="/api/mcp/write",
    resource=f"{_mcp_base()}/api/mcp/write",
    required_scope="mcp:write",
    metadata_path="/.well-known/oauth-protected-resource/api/mcp/write",
    advertise_scopes="mcp:read mcp:write",
)


def www_authenticate(endpoint: MCPEndpoint) -> str:
    """RFC 9728 challenge. The ``resource_metadata`` pointer is what makes the
    connector start discovery — omitting it is the #1 cause of silent failures."""
    meta = f"{_mcp_base()}{endpoint.metadata_path}"
    header = f'Bearer resource_metadata="{meta}"'
    if endpoint.advertise_scopes:
        header += f', scope="{endpoint.advertise_scopes}"'
    return header


def unauthorized(endpoint: MCPEndpoint, detail: str = "unauthorized") -> JSONResponse:
    return JSONResponse(
        {"error": "invalid_token", "error_description": detail},
        status_code=401,
        headers={"WWW-Authenticate": www_authenticate(endpoint)},
    )


# ── Bearer verification + user binding ──────────
def _extract_bearer(request: Request) -> str | None:
    auth = request.headers.get("authorization", "")
    if not auth.lower().startswith("bearer "):
        return None
    return auth.split(None, 1)[1].strip() or None


async def _resolve_active_user(user_id: str) -> User | None:
    async with async_session() as db:
        user = await db.get(User, user_id)
        if user and user.is_active:
            return user
    return None


async def authenticate(request: Request, endpoint: MCPEndpoint) -> McpContext | None:
    """Return an :class:`McpContext` on success, or None (caller emits 401).

    Order: OAuth Bearer first; static internal key only if explicitly enabled.
    """
    token = _extract_bearer(request)
    if not token:
        return None

    # Opt-in internal-tools mode (default OFF). Constant-time compare, no user.
    if (
        settings.mcp_internal_tools_enabled
        and settings.mcp_api_key
        and hmac.compare_digest(token, settings.mcp_api_key)
    ):
        return McpContext(
            user=None,
            scopes=frozenset({"mcp:read", "mcp:write"}),
            resource=endpoint.resource,
            endpoint_scope=_endpoint_scope(endpoint, {"mcp:read", "mcp:write"}),
            internal=True,
        )

    # Personal Access Token (PAT) fallback: a ``wsmcp_`` bearer minted from the
    # profile "AI 연동" page. Recognised by prefix, so the OAuth JWT path below is
    # never touched for non-PAT tokens. PATs are user+scope bound
    # — no aud/resource check needed (the token itself binds the caller).
    if pat_store.is_pat(token):
        async with async_session() as db:
            row = await pat_store.resolve_pat(db, token)  # None if unknown/revoked/expired
            if row is None:
                logger.info("[mcp] PAT rejected: unknown/revoked/expired")
                return None
            scopes = frozenset(json.loads(row.scopes or "[]"))
            if endpoint.required_scope not in scopes:
                logger.info("[mcp] PAT scope %r missing (have %s)",
                            endpoint.required_scope, sorted(scopes))
                return None
            user = await _resolve_active_user(row.user_id)
            if user is None:      # inactive / deleted → 401
                return None
            await db.commit()     # persist last_used_at bump
        return McpContext(
            user=user,
            scopes=scopes,
            resource=endpoint.resource,
            endpoint_scope=_endpoint_scope(endpoint, scopes),
            client_id=f"pat:{row.id}",
            client_name=row.name or "개인 토큰",
            client_kind="personal_token",
            issued_at=_time.time(),
        )

    # OAuth Bearer: verify signature + exp + aud + iss.
    # 서명은 RS256(JWKS) — 검증 로직은
    # oauth_provider.verify_access_token 하나로 통합한다. 여기서 알고리즘을
    # 별도로 보유하면 provider 와 불일치가 발생한다.
    from app.auth.oauth_provider import verify_access_token

    try:
        async with async_session() as _kdb:
            payload = await verify_access_token(
                _kdb,
                token,
                audience=endpoint.resource,  # aud must EQUAL this resource
                issuer=settings.app_url,
                # aud 없는 토큰(Gitea SSO 등)은 MCP 에서 거부 — 필수 클레임을 명시.
                options={"require": ["aud", "exp", "iss", "sub"]},
            )
    except JWTError as e:
        logger.info("[mcp] bearer rejected: %s", e)
        return None
    from app.auth.oauth_provider import access_token_denied
    if await access_token_denied(payload):   # RFC 7009 에 따라 폐기된 액세스 토큰
        logger.info("[mcp] bearer rejected: revoked jti")
        return None

    scopes = frozenset((payload.get("scope") or "").split())
    if endpoint.required_scope not in scopes:
        logger.info("[mcp] scope %r missing (have %s)", endpoint.required_scope, sorted(scopes))
        return None

    sub = payload.get("sub")
    if not sub:
        return None
    user = await _resolve_active_user(sub)
    if user is None:      # inactive / deleted → 401
        return None

    client_id = payload.get("client_id") or payload.get("azp")
    # 연결 해제 후에도 이미 발급된 액세스 토큰(1시간)이 유효하던 문제를 차단한다 — 해제 시각 이전에 발급된 토큰은 거부
    if await revocation.revoked_since(user.id, client_id, payload.get("iat")):
        logger.info("[mcp] bearer rejected: connection revoked (client=%s)", client_id)
        return None
    return McpContext(
        user=user,
        scopes=scopes,
        resource=endpoint.resource,
        endpoint_scope=_endpoint_scope(endpoint, scopes),
        client_id=client_id,
        client_name=await _client_display_name(client_id),
        client_kind="claude_app",
        issued_at=payload.get("iat"),
    )


async def _client_display_name(client_id: str | None) -> str:
    """OAuth 클라이언트의 표시용 이름 — DCR 등록 이름(claude.ai 는 "Claude") 또는 정적 클라이언트 id."""
    if not client_id:
        return "AI 커넥터"
    try:
        if client_id.startswith("dcr_"):
            from app.db.models import OAuthDynamicClient

            async with async_session() as db:
                name = await db.scalar(select(OAuthDynamicClient.client_name)
                                       .where(OAuthDynamicClient.client_id == client_id))
            if name:
                return str(name)[:255]
    except Exception:  # noqa: BLE001
        pass
    return "Claude" if "claude" in client_id.lower() else client_id[:64]


# ── Module + RBAC tool filtering ───────────────────────
async def _module_enabled(db, module_id: str) -> bool:
    return await _access_module_enabled(db, module_id)


async def allowed_tool_names(ctx: McpContext) -> set[str]:
    """Names this caller may see/call: tool scope matches the endpoint AND module
    enabled AND user has grant. Used by BOTH ``tools/list`` and ``tools/call`` so
    a filtered-out tool is neither listed nor invokable.

    The scope filter (``ctx.endpoint_scope``) is what keeps ``notes_create``
    (mcp:write) away from the read endpoint and from tokens without ``mcp:write``.

    Internal (static-key) callers have no user, so only user-less tools apply.
    """
    allowed: set[str] = set()
    async with async_session() as db:
        writes_on = ctx.endpoint_scope == "mcp:write" and await _access_write_enabled(db)
        for name, tool in WORKSPACE_TOOLS.items():
            if ctx.endpoint_scope == "mcp:write":
                # 쓰기 커넥터: 읽기 도구 + (관리자 허용 시) 쓰기 도구
                if tool.scope == "mcp:write" and not writes_on:
                    continue
                if tool.scope not in ("mcp:read", "mcp:write"):
                    continue
            elif tool.scope != ctx.endpoint_scope:
                continue                   # tool not in this endpoint's scope
            if not await _access_mcp_exposed(db, name):    # 내장 AI 전용으로 시작한 도구(code_run 등)
                continue
            if await tool_accessible(db, ctx.user, name):   # TOOL_MODULE(fail-closed)+모듈 on/off+RBAC
                allowed.add(name)
    return allowed


async def _local_only_blocked(ctx: McpContext) -> bool:
    """관리자가 '로컬 모델만 쓰기'를 켜면 외부 AI 앱(claude.ai 등)의 커넥터도 막는다.

    워크스페이스 내용이 외부 AI 로 나가지 않는다는 설정 취지에 맞춰, 사용자 토큰으로
    들어온 호출은 도구 목록을 비우고 호출을 거절한다. 내부 고정 키 호출은 외부 AI 가
    아니므로 그대로 둔다. 호출마다 다시 보므로 켜는 즉시 열린 연결에도 적용된다.
    """
    if ctx.internal:
        return False
    from app.ai.config import local_only
    async with async_session() as db:
        return await local_only(db)


async def _disconnected(ctx: McpContext) -> bool:
    """장시간 유지되는 스트림 연결용 — 연결 시에만 인증하므로, 이후 사용자가 연결을 해제했는지 호출마다 재확인한다."""
    if ctx.user is None:
        return False
    return await revocation.revoked_since(ctx.user.id, ctx.client_id, ctx.issued_at)


# ── Shared MCP Server (Streamable HTTP) ───
# mcp 2.x: 핸들러는 데코레이터 대신 생성자 on_* 인자로 등록하며 (ctx, params) 를 받아
# 결과 타입(ListToolsResult/CallToolResult)을 직접 반환한다. 호출자 신원은 전송 계층이
# 요청마다 _mcp_ctx 에 바인딩한 값을 그대로 사용한다(ServerRequestContext 는 사용하지 않는다).
async def _list_tools(
    _rctx: ServerRequestContext, _params: PaginatedRequestParams | None
) -> ListToolsResult:
    ctx = _mcp_ctx.get()
    if ctx is None or await _disconnected(ctx) or await _local_only_blocked(ctx):
        return ListToolsResult(tools=[])
    names = await allowed_tool_names(ctx)
    return ListToolsResult(tools=[
        McpTool(name=t.name, description=t.description, input_schema=t.parameters)
        for name, t in WORKSPACE_TOOLS.items()
        if name in names
    ])


async def _call_tool(_rctx: ServerRequestContext, params: CallToolRequestParams) -> CallToolResult:
    name, arguments = params.name, params.arguments
    ctx = _mcp_ctx.get()
    if ctx is None or await _disconnected(ctx):
        result = {"ok": False, "error": "unauthenticated"}
    elif await _local_only_blocked(ctx):
        result = fail("local_only", "이 워크스페이스는 로컬 모델만 쓰도록 설정되어 외부 AI 앱 연결이 막혀 있습니다.")
    else:
        names = await allowed_tool_names(ctx)
        if name not in names:
            # Reject even direct calls to hidden tools (module/RBAC,
            # scope). notes_create is filtered out here for read-only callers.
            result = fail("forbidden", f"tool '{name}' is not available")
        else:
            # Pass caller scopes so execute_tool re-checks the tool scope before
            # running — defense-in-depth on top of the endpoint filter.
            from app.mcp import writes as _writes

            _ct = _writes.call_context.set(_writes.CallContext(
                source="mcp", client_name=ctx.client_name, client_kind=ctx.client_kind,
                client_key=ctx.client_id or "mcp"))
            try:
                result = await execute_tool(name, arguments or {}, ctx.user, scopes=ctx.scopes)
            finally:
                _writes.call_context.reset(_ct)
    text = json.dumps(result, ensure_ascii=False, default=str)
    # 1.x 와 동일한 wire 동작: 도구 오류도 JSON 본문의 ok:false 로만 전달하고 is_error 는 설정하지 않는다.
    return CallToolResult(content=[TextContent(type="text", text=text)], is_error=False)


mcp_server: Server = Server(
    "just-workspace",
    on_list_tools=_list_tools,
    on_call_tool=_call_tool,
)


# ── Streamable HTTP transport wiring ──────────────────────────
# Stateless: no cross-request session state, which is required here because the
# 8 uvicorn workers do not share in-memory MCP sessions.
session_manager = StreamableHTTPSessionManager(
    app=mcp_server,
    json_response=False,   # SSE-style streamed responses
    stateless=True,
)


def _make_asgi_handler(endpoint: MCPEndpoint, *, resolve_sub: bool = False):
    """endpoint 로 인증하는 ASGI 핸들러.

    ``resolve_sub``: 베이스 마운트(/api/mcp)용. Starlette ``Mount`` 는 접두어 뒤에
    슬래시가 오는 경로만 매칭한다(정규식 ``^/api/mcp/read(?P<path>/.*)$``). 따라서
    클라이언트가 실제로 POST 하는 **슬래시 없는 ``/api/mcp/read``** 는 read 마운트에
    매칭되지 않고 베이스 마운트에 매칭되며, 베이스의 resource(``…/api/mcp``)와 토큰의 aud
    (``…/api/mcp/read``)가 불일치하여 **401** 이 된다. ``/api/mcp/write`` 도 동일하다.

    베이스 마운트에 매칭된 경우 잔여 경로를 확인해 올바른 엔드포인트를 선택한다.
    """
    async def handler(scope: Scope, receive: Receive, send: Send) -> None:
        request = Request(scope, receive)
        ep = endpoint
        if resolve_sub:
            # Starlette 버전에 따라 Mount 가 scope["path"] 를 절단하기도 하고
            # (구버전: "/read") 원본을 유지하기도 한다(신버전: "/api/mcp/read").
            # 두 형식 모두 처리해야 한다.
            _p = scope.get("path", "").rstrip("/")
            if _p.endswith("/api/mcp/read") or _p == "/read":
                ep = READ_ENDPOINT
            elif _p.endswith("/api/mcp/write") or _p == "/write":
                ep = WRITE_ENDPOINT
        ctx = await authenticate(request, ep)
        if ctx is None:
            await unauthorized(ep)(scope, receive, send)
            return
        token = _mcp_ctx.set(ctx)
        try:
            await session_manager.handle_request(scope, receive, send)
        finally:
            _mcp_ctx.reset(token)

    return handler


class _AsgiEndpoint:
    """Route 에 ASGI 핸들러를 전달하기 위한 래퍼. 함수를 전달하면 Starlette 가 handler(request) 로 호출한다."""

    def __init__(self, app) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app(scope, receive, send)


async def mount_mcp_http(app) -> None:
    """Enter the session manager's task group and attach the HTTP route.

    Must be awaited from the FastAPI lifespan (startup). The task group is kept
    alive on ``app.state`` and closed by :func:`unmount_mcp_http` at shutdown.
    """
    stack = contextlib.AsyncExitStack()
    await stack.enter_async_context(session_manager.run())
    app.state._mcp_http_stack = stack

    internal_on = settings.mcp_internal_tools_enabled and settings.mcp_api_key
    # Mount (not Route): each `handler` is a raw ASGI app (scope/receive/send).
    # Starlette Route would mis-invoke it as handler(request) → 500. Mount treats
    # it as ASGI and the stateless session manager handles method routing itself.
    #
    # Order matters (Starlette matches routes in order): the more specific
    # ``/api/mcp/read`` and ``/api/mcp/write`` BEFORE the base ``/api/mcp`` so
    # their sub-paths aren't swallowed by the base mount's prefix.
    handler = _make_asgi_handler(READ_ENDPOINT)
    app.router.routes.append(Mount(READ_ENDPOINT.path, app=handler))
    print(
        f"[MCP] Streamable HTTP endpoint mounted at {READ_ENDPOINT.path} "
        f"(resource={READ_ENDPOINT.resource}, scope={READ_ENDPOINT.required_scope}, "
        f"OAuth Bearer{'; internal-key ON' if internal_on else ''})"
    )

    # 쓰기 엔드포인트. 하위 경로는 Mount, 슬래시 없는 /api/mcp/write 는 베이스 마운트의 resolve_sub 가
    # WRITE_ENDPOINT 로 인증한다(read 와 동일한 방식).
    handler = _make_asgi_handler(WRITE_ENDPOINT)
    app.router.routes.append(Mount(WRITE_ENDPOINT.path, app=handler))
    print(
        f"[MCP] Streamable HTTP endpoint mounted at {WRITE_ENDPOINT.path} "
        f"(resource={WRITE_ENDPOINT.resource}, scope={WRITE_ENDPOINT.required_scope})"
    )

    # resolve_sub=True: 슬래시 없는 /api/mcp/read 가 본 마운트에 매칭될 때
    # read 엔드포인트로 인증한다(위 docstring 참고).
    handler = _make_asgi_handler(UNIFIED_ENDPOINT, resolve_sub=True)
    # 커넥터 주소에는 끝 슬래시가 없다. Mount 는 "/api/mcp/" 하위만 매칭하므로 정확한 경로의 POST 는 redirect_slashes 로
    # 307 이 되고, 리다이렉트를 따르지 않는 클라이언트는 연결에 실패한다. 정확한 경로의 Route 를 별도로 등록한다.
    app.router.routes.append(Route(UNIFIED_ENDPOINT.path, endpoint=_AsgiEndpoint(handler)))
    app.router.routes.append(Mount(UNIFIED_ENDPOINT.path, app=handler))
    print(
        f"[MCP] Streamable HTTP endpoint mounted at {UNIFIED_ENDPOINT.path} "
        f"(resource={UNIFIED_ENDPOINT.resource}, scope={UNIFIED_ENDPOINT.required_scope}, "
        f"OAuth Bearer{'; internal-key ON' if internal_on else ''})"
    )


async def unmount_mcp_http(app) -> None:
    stack = getattr(app.state, "_mcp_http_stack", None)
    if stack is not None:
        with contextlib.suppress(Exception):
            await stack.aclose()
        app.state._mcp_http_stack = None
