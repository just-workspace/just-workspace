"""/git/(Gitea 웹·API·git HTTP) 공개 범위 관문 — 관리 › 워크스페이스 › 일반의 Git 공개 설정(general.git_visibility)을 강제한다.

이 설정이 로그인 화면의 바로가기 단추에만 적용되면 "비공개(로그인 후에만 접근)"에서도 익명 사용자가 /git/explore/users ·
/git/api/v1/users/search 로 계정 목록(로그인명·실명)과 공개 저장소를 열람할 수 있다.

ws-nginx 가 /git/ 요청마다 auth_request 로 조회하고(GET /api/internal/git/gate),
여기서 허용 여부를 정한다.

  * 공개(public) — 모두 허용(Gitea 자체 권한만 적용).
  * 비공개(private, 기본) — 다음만 허용한다.
      - 유효한 워크스페이스 세션(ws_session 쿠키)
      - 유효한 Gitea 웹 세션(Gitea 세션 쿠키를 Gitea /api/v1/user 로 확인, 짧게 캐시) — 워크스페이스 세션이
        먼저 끝나도 Gitea 화면이 로그인 반복에 빠지지 않게
      - Authorization 헤더가 있는 API·git HTTP 요청 중 그 자격 증명이 Gitea 에서 실제로 유효한 것(Gitea
        /api/v1/user 로 확인, 짧게 캐시). Gitea 는 웹 경로에서 Authorization 을 아예 보지 않고, API 에서도
        풀 수 없는 기본 인증 값은 익명으로 처리하므로 헤더가 있다는 사실만으로 통과시키면 안 된다.
      - 로그인 흐름에 필요한 경로(SSO 로그인·콜백·계정 연결·2단계 인증·정적 자원)와 Actions 러너 경로
        (러너는 자체 헤더로 인증하고 Gitea 가 판정한다)
      - 공개 저장소 git clone/fetch(익명 git HTTP) — general.git_anon_clone 이 켜져 있을 때만(기본 켜짐.
        기존에 익명으로 받아 가던 설치 스크립트 등을 끊지 않기 위함. 비공개 저장소는 Gitea 가 막는다)

경로는 nginx 가 정규화한 값($uri — 퍼센트 디코딩·점 구간 처리 뒤, Gitea 에 실제로 전달되는 경로)을
X-Original-URI 로 받는다. 원문($request_uri)으로 판정하면 /git/assets/%2e%2e/explore/users 처럼 열린 접두어로
시작하지만 Gitea 에는 보호 경로가 전달되는 요청이 통과한다. 방어를 겹으로 두기 위해 여기서도 한 번 더
디코딩해 점 구간이 남아 있으면 거절한다.

라우터는 core 구역에 등록한다. Git 구역이 설치되지 않은 구성에서도 nginx 의 /git/ 은 관문을 거치므로, 응답이 없으면
"설치되지 않은 기능"(404) 대신 점검 중(503)으로 표시되기 때문이다.
"""
from __future__ import annotations

import hashlib
import logging
import re
import time
from urllib.parse import unquote

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import SystemSetting
from app.db.session import get_db

logger = logging.getLogger(__name__)
router = APIRouter(tags=["git-gate"])

KEY_VISIBILITY = "general.git_visibility"
KEY_ANON_CLONE = "general.git_anon_clone"

#: 로그인 흐름·정적 자원·러너 — 비공개여도 열어 둔다(접두어, /git 다음 경로 기준)
OPEN_PREFIXES = (
    "/user/login", "/user/oauth2/", "/user/link_account", "/user/two_factor", "/user/webauthn",
    "/user/logout", "/login/oauth/", "/assets/", "/.well-known/", "/api/healthz",
    "/api/actions/", "/api/actions_pipeline/", "/robots.txt", "/favicon.ico", "/favicon.svg",
)
#: 익명 git HTTP(스마트 프로토콜·LFS). 푸시(receive-pack)도 넣는다 — Gitea 가 401 로 자격 증명을 요구하게.
GIT_HTTP_RE = re.compile(
    r"^/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+?(?:\.git)?/(?:info/refs$|git-upload-pack$|git-receive-pack$|info/lfs/|HEAD$|objects/)"
)

_SETTINGS_TTL = 10.0
_settings_cache: tuple[float, str, bool] | None = None
#: 워크스페이스 세션 판정 캐시. 로그아웃·정지 뒤에도 이 시간만큼은 통과할 수 있어 짧게 둔다.
_SESSION_TTL = 5.0
_session_cache: dict[str, tuple[float, bool]] = {}
_GITEA_TTL = 60.0
_gitea_cache: dict[str, tuple[float, bool]] = {}
_AUTH_TTL = 30.0
_auth_cache: dict[str, tuple[float, bool]] = {}
#: Authorization 헤더를 자격 증명으로 받아 주는 경로 — Gitea API·패키지 레지스트리와 git HTTP(스마트
#: 프로토콜·LFS)뿐이다. 웹 화면 경로는 Gitea 가 Authorization 을 보지 않으므로 대상이 아니다.
API_PREFIXES = ("/api/v1/", "/api/packages/", "/v2/")
#: 웹 경로 가운데 Gitea 가 Authorization 을 자격 증명으로 받는 곳(Gitea 의 raw·첨부·LFS 경로 판정과 같은 범위) —
#: 저장소 raw·media·archive, 릴리스 첨부 다운로드, 첨부 파일.
ATTACH_RE = re.compile(
    r"^(?:/attachments/|/[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:raw/|media/|archive/|attachments/|releases/download/))"
)
_CACHE_MAX = 5000


def reset_caches() -> None:
    global _settings_cache
    _settings_cache = None
    _session_cache.clear()
    _gitea_cache.clear()
    _auth_cache.clear()


async def _policy(db: AsyncSession) -> tuple[str, bool]:
    global _settings_cache
    now = time.monotonic()
    if _settings_cache and now - _settings_cache[0] < _SETTINGS_TTL:
        return _settings_cache[1], _settings_cache[2]
    rows = dict((await db.execute(
        select(SystemSetting.key, SystemSetting.value).where(SystemSetting.key.in_((KEY_VISIBILITY, KEY_ANON_CLONE)))
    )).all())
    vis = (rows.get(KEY_VISIBILITY) or "private").strip().lower()
    anon = (rows.get(KEY_ANON_CLONE) or "true").strip().lower() not in ("false", "0", "off")
    _settings_cache = (now, vis, anon)
    return vis, anon


def _remember(cache: dict, key: str, ok: bool) -> None:
    if len(cache) > _CACHE_MAX:
        cache.clear()
    cache[key] = (time.monotonic(), ok)


def _hash(v: str) -> str:
    return hashlib.sha256(v.encode("utf-8", "replace")).hexdigest()


async def _workspace_session_ok(db: AsyncSession, token: str) -> bool:
    key = _hash(token)
    hit = _session_cache.get(key)
    if hit and time.monotonic() - hit[0] < _SESSION_TTL:
        return hit[1]
    from app.auth.deps import SessionInvalid, unsign_value, verify_session_data

    ok = False
    data = unsign_value(token)
    if data and "user_id" in data:
        try:
            await verify_session_data(db, data)
            ok = True
        except SessionInvalid:
            ok = False
    _remember(_session_cache, key, ok)
    return ok


async def _gitea_session_ok(cookie_name: str, value: str) -> bool:
    key = _hash(value)
    hit = _gitea_cache.get(key)
    if hit and time.monotonic() - hit[0] < _GITEA_TTL:
        return hit[1]
    ok = False
    try:
        async with httpx.AsyncClient(base_url=get_settings().gitea_url, timeout=5.0) as c:
            r = await c.get("/api/v1/user", headers={"Cookie": f"{cookie_name}={value}"})
            ok = r.status_code == 200
    except httpx.HTTPError as e:
        logger.warning("[git-gate] Gitea 세션 확인 실패: %s", e)
        return False  # 확인 못 한 결과는 캐시하지 않는다
    _remember(_gitea_cache, key, ok)
    return ok


async def _authorization_ok(value: str) -> bool:
    """Authorization 헤더 값이 Gitea 에서 유효한 자격 증명인가.

    200 이면 유효. 403 이면서 토큰 범위(scope) 부족을 말하는 응답도 인증 자체는 된 것이므로 유효로 본다
    (read:user 범위 없이 저장소만 다루는 토큰). 그 밖(401, 풀 수 없는 값을 익명으로 처리한 경우 등)은 거절."""
    key = _hash(value)
    hit = _auth_cache.get(key)
    if hit and time.monotonic() - hit[0] < _AUTH_TTL:
        return hit[1]
    try:
        async with httpx.AsyncClient(base_url=get_settings().gitea_url, timeout=5.0) as c:
            r = await c.get("/api/v1/user", headers={"Authorization": value})
    except httpx.HTTPError as e:
        logger.warning("[git-gate] Gitea 자격 증명 확인 실패: %s", e)
        return False  # 확인 못 한 결과는 캐시하지 않는다
    ok = r.status_code == 200
    if not ok and r.status_code == 403:
        try:
            msg = str((r.json() or {}).get("message") or "")
        except Exception:  # noqa: BLE001
            msg = r.text[:300]
        ok = "scope" in msg.lower()
    _remember(_auth_cache, key, ok)
    return ok


def _has_dot_segment(path: str) -> bool:
    """디코딩(이중 인코딩 포함) 뒤 점 구간이 남는가 — 판정 경로와 Gitea 가 받는 경로가 어긋날 수 있다."""
    dec = path
    for _ in range(3):
        nxt = unquote(dec)
        if nxt == dec:
            break
        dec = nxt
    return any(sg in (".", "..") for sg in dec.replace("\\", "/").split("/"))


def _sub_path(original_uri: str) -> str:
    path = (original_uri or "").split("?", 1)[0]
    if path.startswith("/git/"):
        path = path[4:]
    elif path == "/git":
        path = "/"
    return path or "/"


async def allowed(request: Request, db: AsyncSession) -> bool:
    vis, anon_clone = await _policy(db)
    if vis == "public":
        return True
    path = _sub_path(request.headers.get("x-original-uri", ""))
    if ".." in path or _has_dot_segment(path):
        return False
    if any(path == p.rstrip("/") or path.startswith(p) for p in OPEN_PREFIXES):
        return True
    is_git_http = bool(GIT_HTTP_RE.match(path))
    auth = request.headers.get("authorization")
    if auth and (is_git_http or path.startswith(API_PREFIXES) or ATTACH_RE.match(path)) and await _authorization_ok(auth):
        return True
    if anon_clone and is_git_http:
        return True
    token = request.cookies.get("ws_session")
    if token and await _workspace_session_ok(db, token):
        return True
    cookie_name = get_settings().gitea_session_cookie or "i_like_gitea"
    gval = request.cookies.get(cookie_name)
    if gval and await _gitea_session_ok(cookie_name, gval):
        return True
    return False


@router.get("/api/internal/git/gate")
async def git_gate(request: Request, db: AsyncSession = Depends(get_db)):
    """nginx(/git/)가 요청마다 호출한다. 허용이면 204, 아니면 401(nginx 가 로그인 화면이나 기본 인증 요구로 변환한다).

    /api/internal/ 은 nginx 가 외부에 404 로 차단한다. auth_request 는 401·403 외의 실패를 500 으로 변환하므로
    거절은 401 하나로 통일한다."""
    if await allowed(request, db):
        return Response(status_code=204)
    raise HTTPException(status_code=401)
