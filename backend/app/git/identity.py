"""워크스페이스 사용자 → Gitea 계정 연결 판정.

Gitea 권한 주체(Sudo 대상)는 사용자명 문자열이 아니라 다음 두 가지 연결로만 정한다.

  1. 명시 연결 — users.gitea_login. 관리자가 관리 › 사람·권한 › 사용자 › Git 계정 연결에서 정한다.
     기존 계정을 OIDC 로 나중에 이은 경우(Gitea external_login_user 만 있고 login_name 이 비어 있는 계정)는
     API 로 알아낼 방법이 없으므로 이 방식으로 연결한다.
  2. OIDC 자동 가입 — Gitea 계정의 login_name 이 워크스페이스 사용자 id(OIDC sub)이고 외부 인증 원본
     (source_id > 0)에 묶여 있으면 그 계정이다.

둘 다 없으면 연결 없음(공개 저장소 읽기 전용)이다. 같은 이름의 Gitea 계정이 있다는 사실은 연결 근거가
되지 않는다. 이름만으로 연결하면 사이트 관리자 계정(설치 관리자가 만드는 jw-admin 포함)과 같은 이름으로 가입한
사용자가 관리자 권한을 얻는다.

판정 결과는 워커별로 짧게(60초) 캐시한다. 연결을 바꾸면 그 워커의 캐시는 바로 비우고, 다른 워커는
캐시 수명 안에 따라온다.
"""
from __future__ import annotations

import logging
import re
import time

from app.git import gitea

logger = logging.getLogger(__name__)

LOGIN_RE = re.compile(r"^[A-Za-z0-9_.-]{1,150}$")
UUID_RE = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

_TTL = 60.0
#: user_id → (시각, (login | None, via | None))
_cache: dict[str, tuple[float, tuple[str | None, str | None]]] = {}


def invalidate(user_id: str | None = None) -> None:
    if user_id is None:
        _cache.clear()
    else:
        _cache.pop(str(user_id), None)


def is_oidc_account_of(info: dict, user_id: str) -> bool:
    """이 Gitea 계정이 그 워크스페이스 사용자의 OIDC 자동 가입 계정인가."""
    return str(info.get("login_name") or "") == str(user_id) and int(info.get("source_id") or 0) > 0


_last_scope_warn = 0.0


def _warn_scope(err: Exception) -> None:
    global _last_scope_warn
    now = time.monotonic()
    if now - _last_scope_warn > 600:
        _last_scope_warn = now
        logger.warning("[git-identity] Gitea 관리 토큰 범위 부족 — 연결 판정을 하지 못해 공개 읽기 전용으로 처리: %s", err)


async def lookup(user) -> tuple[str | None, str | None]:
    """(Gitea login, 연결 방식 "explicit"|"oidc") — 연결이 없으면 (None, None). 캐시 없이 Gitea 에 묻는다.

    관리 토큰의 범위가 모자라 판정하지 못하면(Gitea 401·403) 연결 없음으로 본다 — 공개 저장소 읽기 전용으로
    떨어질 뿐 Git 화면 전체가 502 로 멈추지 않게 한다. 범위 부족은 관리 화면 경고(gitea.missing_admin_scopes)
    와 로그로 알린다. 그 밖의 Gitea 호출 실패는 예외로 올린다(호출자가 502 등으로 처리)."""
    try:
        return await _lookup(user)
    except gitea.GiteaPermissionError as e:
        gitea.note_permission_error(e)
        _warn_scope(e)
        return None, None


async def _lookup(user) -> tuple[str | None, str | None]:
    uid = str(getattr(user, "id", "") or "")
    explicit = (getattr(user, "gitea_login", None) or "").strip()
    if explicit:
        info = await gitea.admin_get_user(explicit)
        if not info or info.get("prohibit_login"):
            return None, None
        return str(info.get("login") or explicit), "explicit"
    if not uid:
        return None, None
    rows = [r for r in await gitea.admin_find_by_login_name(uid) if is_oidc_account_of(r, uid)]
    if len(rows) != 1:
        if len(rows) > 1:
            logger.warning("Gitea 계정 연결이 여럿이라 판정하지 않음(user=%s): %s", uid, [r.get("login") for r in rows])
        return None, None
    if rows[0].get("prohibit_login"):
        return None, None
    return str(rows[0].get("login") or "") or None, "oidc"


async def resolve(user) -> str | None:
    """이 사용자의 Gitea 권한 주체 login(캐시 60초). 연결이 없으면 None."""
    uid = str(getattr(user, "id", "") or "")
    now = time.monotonic()
    hit = _cache.get(uid)
    if hit and now - hit[0] < _TTL and uid:
        return hit[1][0]
    with gitea.system_call():
        found = await lookup(user)
    if uid:
        _cache[uid] = (now, found)
    return found[0]
