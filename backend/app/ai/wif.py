"""Anthropic 워크로드 ID 페더레이션(WIF) — 정적 API 키 대신 워크스페이스 OIDC 발급자가 서명한 JWT 로 단기 토큰을 받는다.

흐름
1. 워크스페이스 OIDC 발급자(``settings.app_url``, RS256·JWKS 공개 — app/auth/oauth_provider.py)가 워크로드 전용 JWT 를 서명한다.
   sub=``WIF_SUBJECT``, aud=``WIF_AUDIENCE``, type=``WIF_TOKEN_TYPE``, 수명 5분, 1회용 jti.
2. ``POST https://api.anthropic.com/v1/oauth/token`` (RFC 7523 jwt-bearer)으로 교환하여
   ``sk-ant-oat01-...`` 단기 토큰을 받는다.
3. 토큰은 프로세스(워커)별로 보관하고, 남은 수명이 수명의 1/4(최소 60초, 최대 30분)보다 짧아지면 새로 받는다.

Anthropic 콘솔 측 설정(서비스 계정·발급자·규칙)은 조직 관리자가 수행한다. 발급자 URL 은 워크스페이스 주소(``APP_URL``)이다.
규칙의 조건은 sub·aud·type 세 가지를 모두 지정해야 한다 — 사용자 토큰은 sub 가 사용자 ID 이고 type 이 workspace_oauth 이므로
어느 조건도 통과하지 못한다.
"""
from __future__ import annotations

import asyncio
import logging
import secrets
import time

import httpx

log = logging.getLogger(__name__)

WIF_SUBJECT = "svc:just-workspace-ai"
WIF_AUDIENCE = "https://api.anthropic.com"
WIF_TOKEN_TYPE = "anthropic_wif"
_ASSERTION_TTL = 300            # 교환용 JWT 수명(초). 발급자 최대치(기본 1시간) 이하
_REFRESH_MARGIN = 1800          # 갱신 여유의 상한(초) — 긴 AI 실행 중 만료 방지
_EXCHANGE_URL = "https://api.anthropic.com/v1/oauth/token"

# 기존 단일 제공자 설정의 저장 키(연결 레지스트리 이전 전). 신규 설정은 연결(ai_connections.wif)에 저장한다.
KEYS = {
    "mode": "ai.provider.auth_mode",          # api_key | wif
    "org": "ai.wif.organization_id",
    "rule": "ai.wif.federation_rule_id",
    "workspace": "ai.wif.workspace_id",
    "account": "ai.wif.service_account_id",
}

_cache: dict[tuple, tuple[str, float, float]] = {}   # (org, rule, workspace) → (access_token, 만료 시각, 수명)
_lock = asyncio.Lock()


def _fresh(hit) -> bool:
    """캐시된 토큰을 계속 사용할 수 있는지 — 남은 시간이 수명의 1/4(최대 _REFRESH_MARGIN, 최소 60초)보다 긴 경우."""
    if not hit:
        return False
    margin = max(60.0, min(_REFRESH_MARGIN, hit[2] / 4))
    return hit[1] - time.time() > margin


class WifError(RuntimeError):
    pass


async def wif_settings(db) -> dict:
    from app.ai.config import _get
    return {k: (await _get(db, v)).strip() for k, v in KEYS.items()}


def wif_ready(s: dict) -> bool:
    return s.get("mode") == "wif" and bool(s.get("org") and s.get("rule"))


async def _assertion(db) -> str:
    from app.auth.oauth_provider import _sign
    from app.config import get_settings
    now = int(time.time())
    return await _sign(db, {
        "iss": get_settings().app_url,
        "sub": WIF_SUBJECT,
        "aud": WIF_AUDIENCE,
        "type": WIF_TOKEN_TYPE,
        "iat": now,
        "exp": now + _ASSERTION_TTL,
        "jti": secrets.token_urlsafe(18),
    })


async def access_token(db, s: dict | None = None, *, force: bool = False) -> str:
    """유효한 Anthropic 단기 토큰. 교환 실패는 WifError(원인 문구 포함)."""
    s = s or await wif_settings(db)
    if not wif_ready(s):
        raise WifError("ID 페더레이션 설정이 비어 있습니다(조직 ID·규칙 ID)")
    key = (s["org"], s["rule"], s.get("workspace") or "")
    if not force and _fresh(_cache.get(key)):
        return _cache[key][0]
    async with _lock:
        if not force and _fresh(_cache.get(key)):
            return _cache[key][0]
        body = {
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": await _assertion(db),
            "federation_rule_id": s["rule"],
            "organization_id": s["org"],
        }
        if s.get("workspace"):
            body["workspace_id"] = s["workspace"]
        if s.get("account"):
            body["service_account_id"] = s["account"]
        try:
            async with httpx.AsyncClient(timeout=20) as c:
                r = await c.post(_EXCHANGE_URL, json=body, headers={"anthropic-version": "2023-06-01"})
        except httpx.HTTPError as e:
            raise WifError(f"토큰 교환 연결 실패: {type(e).__name__}") from e
        if r.status_code != 200:
            try:
                msg = (r.json().get("error") or {}).get("message") or r.text[:200]
            except Exception:
                msg = r.text[:200]
            log.warning("[ai.wif] 토큰 교환 실패 %s: %s", r.status_code, msg)
            raise WifError(f"토큰 교환 실패({r.status_code}): {msg}")
        d = r.json()
        tok = d.get("access_token") or ""
        if not tok:
            raise WifError("토큰 교환 응답에 access_token 이 없습니다")
        life = float(int(d.get("expires_in") or 3600))
        _cache[key] = (tok, time.time() + life, life)
        log.info("[ai.wif] 토큰 교환 성공(scope=%s, %ss)", d.get("scope"), d.get("expires_in"))
        return tok


# ─── 다른 워크로드용 ID 토큰 파일 ───
# 동일 호스트의 다른 컨테이너가 Anthropic SDK 의 WIF(ANTHROPIC_IDENTITY_TOKEN_FILE)로 직접 교환할 수 있도록
# 워크스페이스 발급자가 서명한 JWT 를 공유 볼륨에 주기적으로 기록한다. 정적 키도, 토큰 수령용 공유 비밀도 필요 없다.
#   JW_WIF_WORKLOADS   쉼표 구분 워크로드 이름([a-z0-9-]). 파일 <dir>/<이름>.jwt, sub=svc:<이름>
#   JW_WIF_TOKEN_DIR   기록할 디렉터리(기본 /run/wif-tokens). 워크로드 컨테이너에는 읽기 전용으로 연결한다.
# 1회용 jti 를 포함하므로 SDK 가 동일 파일로 두 번 교환하지 않도록 _FILE_ROTATE 마다 새로 기록한다.
# 변수가 비어 있으면 작업은 즉시 종료한다.
_FILE_TTL = 600
_FILE_ROTATE = 120


def _workloads() -> list[str]:
    import os
    import re
    names = [n.strip() for n in (os.getenv("JW_WIF_WORKLOADS") or "").split(",") if n.strip()]
    return [n for n in names if re.fullmatch(r"[a-z0-9-]{1,63}", n)]


async def write_workload_tokens(db) -> int:
    import os
    from app.auth.oauth_provider import _sign
    from app.config import get_settings
    d = os.getenv("JW_WIF_TOKEN_DIR") or "/run/wif-tokens"
    n = 0
    for name in _workloads():
        now = int(time.time())
        tok = await _sign(db, {
            "iss": get_settings().app_url, "sub": f"svc:{name}", "aud": WIF_AUDIENCE, "type": WIF_TOKEN_TYPE,
            "iat": now, "exp": now + _FILE_TTL, "jti": secrets.token_urlsafe(18),
        })
        path = os.path.join(d, f"{name}.jwt")
        tmp = f"{path}.{os.getpid()}.tmp"
        with open(tmp, "w") as f:
            f.write(tok)
        os.chmod(tmp, 0o644)   # 워크로드 컨테이너의 비루트 사용자가 읽는다. 볼륨 외부로는 노출되지 않는다
        os.replace(tmp, path)
        n += 1
    return n


async def run_workload_token_writer() -> None:
    if not _workloads():
        return
    from app.db.session import async_session
    log.info("[ai.wif] 워크로드 토큰 파일 발급 시작: %s", ",".join(_workloads()))
    while True:
        try:
            async with async_session() as db:
                await write_workload_tokens(db)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            log.warning("[ai.wif] 워크로드 토큰 파일 실패: %s", e)
        await asyncio.sleep(_FILE_ROTATE)
