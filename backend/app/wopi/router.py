"""WOPI host endpoints + editor session opener."""

import base64
import hashlib
import logging
import re
import time as _time
from pathlib import Path
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.config import get_settings
from app.db.models import User
from app.db.session import get_db
from app.files.service import resolve_path, PathSecurityError, AccessDeniedError
from app.modules.registry import require_module
from app.wopi.locks import subject as lock_subject
from app.wopi.locks import (
    acquire_lock,
    get_current_lock_id,
    get_lock,
    refresh_lock,
    release_lock,
)
from app.wopi.schemas import (
    EditorOpenRequest,
    EditorOpenResponse,
    LockStatusResponse,
    WopiFileInfo,
)
from app.wopi.tokens import create_wopi_token, validate_wopi_token

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/api/wopi", tags=["wopi"])

# ── Helpers ──────────────────────────────────────────────

# Extension → editor preference
_MS_OFFICE_EXTS = {".docx", ".doc", ".xlsx", ".xls", ".pptx", ".ppt"}
_ODF_EXTS = {".odt", ".ods", ".odp"}
# .hwp 는 지원하지 않는다. LibreOffice(Collabora) 필터로만 열렸는데 해당 편집기를 제거했고,
# hwpx 는 처음부터 필터가 없었다.
_ALL_OFFICE_EXTS = _MS_OFFICE_EXTS | _ODF_EXTS


_FILE_ID_V2 = "o:"


def _encode_file_id(virtual_path: str, owner_id: str | None = None) -> str:
    """(소유자, 경로) → URL-safe file_id. 문서 서버는 WOPISrc(=file_id)로 편집 세션을 구분하므로
    소유자를 포함하여 상이한 사용자의 동일 이름 문서가 한 세션으로 혼합되지 않도록 한다."""
    raw = f"{_FILE_ID_V2}{owner_id}|{virtual_path}" if owner_id else virtual_path
    return base64.urlsafe_b64encode(raw.encode()).decode().rstrip("=")


def _decode_file_id_parts(file_id: str) -> tuple[str | None, str]:
    """file_id → (소유자 또는 None(이전 형식), 경로)."""
    padding = 4 - len(file_id) % 4
    if padding != 4:
        file_id += "=" * padding
    try:
        raw = base64.urlsafe_b64decode(file_id).decode()
    except (ValueError, UnicodeDecodeError):
        raise HTTPException(status_code=404, detail="File not found")
    if raw.startswith(_FILE_ID_V2) and "|" in raw:
        owner, _, path = raw[len(_FILE_ID_V2):].partition("|")
        return owner or None, path
    return None, raw


def _decode_file_id(file_id: str) -> str:
    """Decode file_id back to virtual path."""
    return _decode_file_id_parts(file_id)[1]


SHARED_SCOPE = "shared"


def session_scope(virtual_path: str, owner_id: str) -> str:
    """편집 세션(file_id)·잠금을 구분하는 키.

    내 파일(my/..)은 소유자 id — 사용자별로 동일 이름 문서가 있어도 혼합되지 않는다.
    팀 공유 폴더(shared/..)는 모든 사용자에게 동일한 파일이므로 고정값이다. 이전에는 여기에도 여는 사용자의 id 를 사용하여
    두 사용자가 같은 문서를 열면 편집 세션·잠금이 별도로 생성되었고, 나중에 저장한 쪽이 상대의 편집을 덮어썼다.
    """
    vp = (virtual_path or "").strip("/")
    return SHARED_SCOPE if vp.startswith("shared/") else owner_id


def _token_owner_id(token_data: dict) -> str:
    """세션·잠금 키. 구 토큰(scope 없음)은 owner_id — 배포 전에 열린 세션은 구 file_id·구 잠금 키를 종료 시까지 유지한다."""
    return str(token_data.get("scope") or token_data.get("owner_id") or token_data["user_id"])


def _check_token_file(token_data: dict, file_id: str) -> str:
    """토큰이 해당 file_id(소유자·경로)용인지 검증한다 — 경로를 반환한다."""
    owner, virtual_path = _decode_file_id_parts(file_id)
    if token_data.get("file_path") != virtual_path:
        raise HTTPException(status_code=403, detail="Token/path mismatch")
    if owner is not None and owner != _token_owner_id(token_data):
        raise HTTPException(status_code=403, detail="Token/path mismatch")
    return virtual_path


def _lock_subject(token_data: dict, virtual_path: str) -> str:
    return lock_subject(_token_owner_id(token_data), virtual_path)


def _atomic_write(real_path: Path, body: bytes) -> None:
    """임시 파일에 기록한 뒤 교체한다 — 기록 중 실패해도(디스크 가득·중단) 원본이 잘리지 않는다.

    상위 폴더는 생성하지 않는다 — 편집 중 삭제된 폴더를 저장이 복원하지 않도록 한다.
    """
    import os
    import secrets
    tmp = real_path.parent / f".wopi-{secrets.token_hex(8)}.part"
    try:
        with open(tmp, "wb") as f:
            f.write(body)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                pass
        os.replace(tmp, real_path)
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise


# ── 저장 전 버전 스냅샷 ──

KEY_OFFICE_SNAPSHOT_MIN = "files.office_snapshot_interval_min"
DEFAULT_OFFICE_SNAPSHOT_MIN = 10
# 편집기 저장이 마지막으로 기록한 내용의 표식(버전 폴더 안, 숫자 이름이 아니므로 버전 목록에 나타나지 않는다).
# 최소 간격은 편집기가 기록한 내용을 편집기가 다시 덮어쓸 때만 적용한다. 업로드·복원 등 다른 경로로 변경된
# 내용은 간격과 무관하게 스냅샷을 남긴다.
OFFICE_PUT_MARK = ".office_put"


async def office_snapshot_interval_min(db: AsyncSession) -> int:
    """편집기 저장 시 이전 버전을 남기는 최소 간격(분). 0 이면 저장마다 남긴다. 관리 › 워크스페이스 › 일반 설정에서 지정한다."""
    try:
        from app.admin.settings import get_setting
        raw = await get_setting(db, KEY_OFFICE_SNAPSHOT_MIN)
        return max(0, int(raw)) if raw not in (None, "") else DEFAULT_OFFICE_SNAPSHOT_MIN
    except Exception:  # noqa: BLE001 — 설정을 읽지 못하면 기본값
        return DEFAULT_OFFICE_SNAPSHOT_MIN


def _stat_sig(real_path: Path) -> dict | None:
    try:
        st = real_path.stat()
    except OSError:
        return None
    return {"size": st.st_size, "mtime_ns": st.st_mtime_ns}


def _last_put_matches(real_path: Path, owner_id: str, rel: str) -> bool:
    """현재 파일이 편집기 저장이 마지막으로 기록한 내용인지 판정한다."""
    import json

    from app.files import service as fs
    try:
        mark = json.loads((fs._version_dir(owner_id, rel) / OFFICE_PUT_MARK).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001 — 표식이 없거나 손상되었으면 다른 경로로 변경된 것으로 판정한다
        return False
    return isinstance(mark, dict) and mark == _stat_sig(real_path)


def _mark_office_put(real_path: Path, owner_id: str, rel: str) -> None:
    """편집기 저장 직후 기록한 내용의 크기·수정 시각을 남긴다."""
    import json

    from app.files import service as fs
    sig = _stat_sig(real_path)
    if not sig:
        return
    vdir = fs._version_dir(owner_id, rel)
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / OFFICE_PUT_MARK).write_text(json.dumps(sig), encoding="utf-8")


def _snapshot_if_due(real_path: Path, owner_id: str, rel: str, interval_min: int) -> bool:
    """현재 파일을 스냅샷으로 남긴다. 현재 내용이 편집기 저장의 결과이고 최근 스냅샷이 interval_min 분 이내이면
    생략한다(자동 저장마다 누적되지 않도록 한다)."""
    from app.files import service as fs
    if not real_path.is_file():
        return False
    if interval_min > 0 and _last_put_matches(real_path, owner_id, rel):
        latest = fs.list_versions(owner_id, rel)
        if latest and (_time.time() * 1000 - int(latest[0]["version"])) < interval_min * 60_000:
            return False
    fs.snapshot_version(real_path, owner_id, rel)
    return True


async def _snapshot_before_put(db: AsyncSession, real_path: Path, owner_id: str, virtual_path: str) -> None:
    """PutFile 이 덮어쓰기 전에 이전 버전을 남긴다. 실패해도 저장은 계속한다.

    버전 관리 대상은 소유자의 my/ 파일이다(shared/ 는 업로드와 마찬가지로 대상이 아니다).
    """
    import asyncio

    from app.files import service as fs
    rel = fs.owner_relpath_from_my(virtual_path or "")
    if not rel or not owner_id:
        return
    try:
        interval = await office_snapshot_interval_min(db)
        await asyncio.to_thread(_snapshot_if_due, real_path, owner_id, rel, interval)
    except Exception:  # noqa: BLE001
        logger.warning("WOPI 저장 전 버전 스냅샷 실패: %s", virtual_path, exc_info=True)


async def _mark_after_put(real_path: Path, owner_id: str, virtual_path: str) -> None:
    """PutFile 이 기록한 뒤 표식을 남긴다. 실패하면 다음 저장이 스냅샷을 추가로 남길 뿐이다."""
    import asyncio

    from app.files import service as fs
    rel = fs.owner_relpath_from_my(virtual_path or "")
    if not rel or not owner_id:
        return
    try:
        await asyncio.to_thread(_mark_office_put, real_path, owner_id, rel)
    except Exception:  # noqa: BLE001
        logger.warning("WOPI 저장 표식 기록 실패: %s", virtual_path, exc_info=True)


def _file_hash(file_path: Path) -> str:
    """SHA256 of file content (for WOPI Version)."""
    h = hashlib.sha256()
    with open(file_path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


async def _check_editor_available(editor: str) -> bool:
    """Check if an editor service is reachable."""
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            if editor == "onlyoffice" and settings.onlyoffice_jwt_secret:
                resp = await client.get(f"{settings.onlyoffice_url}/healthcheck")
                return resp.status_code == 200 and resp.text.strip() == "true"
    except Exception:
        pass
    return False


def _select_editor(filename: str, preferred: str) -> str | None:
    """이 파일을 열 편집기. 현재는 OnlyOffice 하나이다.

    이전에는 Collabora 를 병행하여 선택했으나, OnlyOffice 가 동작하지 않던 원인은 OnlyOffice 가
    아니라 본 프로젝트 측 버그 두 가지였다(변수 proxy_pass 가 경로 전체를 대체 + access_token 을
    POST 본문이 아닌 쿼리로 전송). 둘 다 수정한 이후 Collabora 는 비활성 상태로 남아
    있었고, 편집기가 둘이면 잠금·버전·저장 경로를 이중으로 검증해야 하므로 제거했다.
    한글(.hwp)은 지원을 중단한 포맷이므로 유지할 이유도 없었다.

    `preferred` 는 구 API 호환을 위해 수신만 하고 무시한다.
    """
    ext = Path(filename).suffix.lower()
    if ext not in _ALL_OFFICE_EXTS:
        return None
    return "onlyoffice" if settings.onlyoffice_jwt_secret else None


# OnlyOffice WOPI app 경로(확장자 → word/cell/slide). 경로는 버전과 무관하게 안정적.
_ONLYOFFICE_APP_BY_EXT = {
    "doc": "word", "docx": "word", "docm": "word", "dot": "word", "dotx": "word",
    "odt": "word", "rtf": "word", "txt": "word",
    "xls": "cell", "xlsx": "cell", "xlsm": "cell", "ods": "cell", "csv": "cell",
    "ppt": "slide", "pptx": "slide", "pps": "slide", "ppsx": "slide", "odp": "slide",
}
async def _build_editor_url(editor: str, wopi_src: str, token: str, filename: str) -> str:
    """WOPI 액션 URL (nginx 프록시 경로)."""
    ext = Path(filename).suffix.lower().lstrip(".")
    app = _ONLYOFFICE_APP_BY_EXT.get(ext, "word")
    # OnlyOffice 는 WOPI 표준대로 access_token 을 **POST 폼 본문**으로만 수신한다.
    # 쿼리스트링에 포함해 GET 하면 404 이다. 토큰은 응답의 token/token_ttl 로 별도 전달되고,
    # 프런트가 폼으로 제출한다.
    path = f"/onlyoffice/hosting/wopi/{app}/edit"
    return f"{path}?WOPISrc={quote(wopi_src, safe='')}"


# ── Token-based auth for WOPI endpoints ──────────────────


async def _token_owner(token_data: dict, db: AsyncSession) -> User:
    """경로 해석의 기준 사용자. 구 토큰(owner_id 없음)은 user_id 가 곧 소유자이다."""
    owner = await db.get(User, token_data.get("owner_id") or token_data["user_id"])
    if not owner:
        raise HTTPException(status_code=401, detail="User not found")
    return owner


async def _recheck_access(token_data: dict, virtual_path: str, db: AsyncSession, need: str = "view") -> None:
    """WOPI 요청마다 토큰 수령자의 권한을 재검증한다(읽기·쓰기 공통). need 는 "view" 또는 "edit".

    토큰은 열 때 1회 발급되어 TTL(기본 2시간) 동안 유효하고 서버 측 폐기 수단이 없다. CheckFileInfo·GetFile·
    PutFile·잠금마다 검사하여 공유 해제·권한 하향·정지·링크 회수를 즉시 반영한다.

    - 공유 링크 게스트(guest-…): 링크가 유효해야 한다(존재·만료 전·동일 파일·생성자 활성). 쓰기는 공동 편집이
      활성이어야 하고, 읽기는 다운로드가 허용되었거나 공동 편집 링크여야 한다(open_shared 와 동일한 규칙).
      link_id 가 없는 구 토큰(배포 전 발급)은 그대로 허용한다.
    - 계정 사용자: 정지되었거나 파일 모듈 접근이 제한되었으면 거부한다. 소유자 본인 토큰도 해당한다.
      소유자 본인과, "전체 사용자"에서 연 관리자는 통과한다. 공유받은 사용자는 현재 해당 경로에 need 이상의
      권한이 있어야 한다.
    """
    from datetime import datetime, timezone

    from app.db.models import ShareLink
    from app.files import access as acc

    editor_id = str(token_data.get("user_id") or "")
    owner_id = token_data.get("owner_id")
    if editor_id.startswith("guest-"):
        link_id = token_data.get("link_id")
        if not link_id:
            return
        link = await db.get(ShareLink, link_id)
        exp = link.expires_at if link is not None else None
        if exp is not None and exp.tzinfo is None:
            exp = exp.replace(tzinfo=timezone.utc)
        from app.files.router import link_creator_active
        if (link is None or (exp is not None and exp < datetime.now(timezone.utc))
                or (link.file_path or "").strip("/") != (virtual_path or "").strip("/")
                or (need == "edit" and not link.can_edit)
                or not await link_creator_active(db, link)):
            raise HTTPException(status_code=403, detail="공유 링크가 회수되었거나 만료되었습니다")
        if need == "view" and link.allow_download is False and not link.can_edit:
            raise HTTPException(status_code=403, detail="이 링크는 다운로드가 제한되어 있습니다")
        return

    editor = await db.get(User, editor_id) if editor_id else None
    if editor is None or not getattr(editor, "is_active", True):
        raise HTTPException(status_code=403, detail="계정이 정지되었거나 없습니다")
    from app.groups.service import user_can_access
    if not await user_can_access(db, editor_id, "files", editor.is_admin):
        raise HTTPException(status_code=403, detail="파일 모듈 접근 권한이 없습니다")
    if not owner_id or owner_id == editor_id or getattr(editor, "is_admin", False):
        return
    role, _ = await acc.role_on(db, editor, owner_id, virtual_path)
    if not acc.at_least(role, need):
        raise HTTPException(status_code=403, detail="편집 권한이 없습니다" if need == "edit" else "열람 권한이 없습니다")


def _get_token_data(access_token: str = Query(...)) -> dict:
    """Validate WOPI access token from query parameter."""
    data = validate_wopi_token(access_token)
    if not data:
        raise HTTPException(status_code=401, detail="Invalid or expired WOPI token")
    return data


# ── Session-authenticated: editor opener ─────────────────


@router.post("/open", response_model=EditorOpenResponse)
@require_module("files")
async def open_editor(
    req: EditorOpenRequest,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Get editor URL and WOPI token for opening a document.

    공유받은 경로(shared-with-me/..)는 보기 권한 이상이면 열고, 편집 권한 이상일 때만 쓰기 토큰을 발급한다.
    토큰의 경로·owner 는 원 소유자 기준('my/..', owner_id=소유자) — 원 소유자와 동일한 문서 세션에서 공동 편집한다.
    """
    from app.files import access as acc
    token_path, owner_id, permissions = req.path.strip("/"), None, "edit"
    if acc.parse_shared(req.path):
        a = await acc.resolve(db, user, req.path, "view")
        real_path = a.real
        token_path, owner_id = a.owner_vpath, a.owner_id
        permissions = "edit" if acc.at_least(a.role, "edit") else "view"
    else:
        # Resolve path to validate access
        try:
            real_path = resolve_path(req.path, user)
        except (PathSecurityError, AccessDeniedError) as e:
            raise HTTPException(status_code=403, detail=str(e))

    if not real_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    if owner_id is None and token_path.startswith("users/") and user.is_admin:
        # 관리자가 "전체 사용자"에서 연 문서 — 소유자가 my/.. 로 연 경우와 동일한 세션·잠금이 되도록 정규화
        seg = token_path.split("/", 2)
        if len(seg) == 3 and await db.get(User, seg[1]) is not None:
            owner_id, token_path = seg[1], "my/" + seg[2]
            if owner_id != user.id:
                # 관리자가 다른 사용자의 개인 영역 문서를 여는 행위는 감사에 기록한다(files/download_audit.py)
                from types import SimpleNamespace

                from app.files import download_audit
                await download_audit.record_admin_access(
                    db, user, SimpleNamespace(vp=req.path.strip("/"), owner_id=owner_id), "office_open")

    filename = real_path.name
    editor = _select_editor(filename, req.editor)
    if not editor:
        raise HTTPException(
            status_code=400,
            detail="No office editor available for this file type",
        )

    if not await _check_editor_available(editor):
        raise HTTPException(
            status_code=503,
            detail=f"Editor service '{editor}' is not available",
        )

    # Create WOPI token
    token = create_wopi_token(
        user_id=user.id,
        user_name=user.display_name or user.username,
        virtual_path=token_path,
        permissions=permissions,
        owner_id=owner_id,
        scope=session_scope(token_path, owner_id or user.id),
    )

    file_id = _encode_file_id(token_path, session_scope(token_path, owner_id or user.id))
    wopi_src = f"{settings.app_url}/api/wopi/files/{file_id}"
    editor_url = await _build_editor_url(editor, wopi_src, token, filename)

    return EditorOpenResponse(
        editor=editor,
        editor_url=editor_url,
        token=token,
        token_ttl=settings.wopi_token_ttl,
        file_name=filename,
        wopi_src=wopi_src,
    )


# ── Session-authenticated: lock status for UI ────────────


@router.get("/lock-status", response_model=LockStatusResponse)
@require_module("files")
async def lock_status(
    path: str = Query(...),
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Check if a file is currently locked (for UI indicators).

    조회 가능한 파일만, 소유자 기준 잠금으로 조회한다(타 사용자의 동일 이름 문서 잠금은 조회하지 않는다).
    """
    from app.files import access as acc
    if acc.parse_shared(path):
        a = await acc.resolve(db, user, path, "view")
        owner_id, owner_vpath = a.owner_id, a.owner_vpath
    else:
        try:
            resolve_path(path, user)
        except (PathSecurityError, AccessDeniedError) as e:
            raise HTTPException(status_code=403, detail=str(e))
        owner_id, owner_vpath = user.id, path.strip("/")
        if owner_vpath.startswith("users/") and user.is_admin:
            seg = owner_vpath.split("/", 2)
            if len(seg) == 3:
                owner_id, owner_vpath = seg[1], "my/" + seg[2]
    lock = await get_lock(lock_subject(session_scope(owner_vpath, owner_id), owner_vpath))
    if not lock:
        return LockStatusResponse(locked=False)
    return LockStatusResponse(
        locked=True,
        user_id=lock.get("user_id"),
        user_name=lock.get("user_name"),
        editor=lock.get("editor"),
    )


# ── WOPI File endpoints (token-authenticated) ────────────


@router.get("/files/{file_id}")
async def wopi_check_file_info(
    file_id: str,
    access_token: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """WOPI CheckFileInfo — returns file metadata."""
    token_data = _get_token_data(access_token)
    virtual_path = _check_token_file(token_data, file_id)

    user = await _token_owner(token_data, db)
    await _recheck_access(token_data, virtual_path, db, "view")

    try:
        real_path = resolve_path(virtual_path, user)
    except (PathSecurityError, AccessDeniedError):
        raise HTTPException(status_code=403, detail="Access denied")

    if not real_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    stat = real_path.stat()

    info = WopiFileInfo(
        BaseFileName=real_path.name,
        Size=stat.st_size,
        OwnerId=token_data["user_id"],
        UserId=token_data["user_id"],
        UserFriendlyName=token_data.get("user_name", "User"),
        Version=str(int(stat.st_mtime * 1000)),
        UserCanWrite=token_data["permissions"] == "edit",
        PostMessageOrigin=settings.app_url,
        HostEditUrl=f"{settings.app_url}/files",
        HostViewUrl=f"{settings.app_url}/files",
    )
    return JSONResponse(content=info.model_dump())


@router.get("/files/{file_id}/contents")
async def wopi_get_file(
    file_id: str,
    access_token: str = Query(...),
    db: AsyncSession = Depends(get_db),
):
    """WOPI GetFile — returns raw file bytes."""
    token_data = _get_token_data(access_token)
    virtual_path = _check_token_file(token_data, file_id)

    user = await _token_owner(token_data, db)
    await _recheck_access(token_data, virtual_path, db, "view")

    try:
        real_path = resolve_path(virtual_path, user)
    except (PathSecurityError, AccessDeniedError):
        raise HTTPException(status_code=403, detail="Access denied")

    if not real_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")

    # media_type 을 지정하지 않으면 Starlette 가 파일명으로 추측하는데, 슬림 이미지에는 mime
    # 데이터베이스가 없어 xlsx/docx/pptx 가 전부 "text/plain; charset=utf-8" 로 전송된다.
    # WOPI GetFile 은 원시 바이트를 그대로 반환해야 하므로 octet-stream 으로 고정한다.
    return FileResponse(
        path=str(real_path),
        filename=real_path.name,
        media_type="application/octet-stream",
        headers={"X-WOPI-ItemVersion": str(int(real_path.stat().st_mtime * 1000))},
    )


@router.post("/files/{file_id}/contents")
async def wopi_put_file(
    file_id: str,
    request: Request,
    access_token: str = Query(...),
    x_wopi_lock: str = Header("", alias="X-WOPI-Lock"),
    db: AsyncSession = Depends(get_db),
):
    """WOPI PutFile — save edited file content."""
    token_data = _get_token_data(access_token)
    virtual_path = _check_token_file(token_data, file_id)
    if token_data["permissions"] != "edit":
        raise HTTPException(status_code=403, detail="Read-only token")

    user = await _token_owner(token_data, db)
    await _recheck_access(token_data, virtual_path, db, "edit")

    try:
        real_path = resolve_path(virtual_path, user)
    except (PathSecurityError, AccessDeniedError):
        raise HTTPException(status_code=403, detail="Access denied")

    # 편집 중 파일이 삭제·이동·이름 변경되어 기존 경로에 없으면 저장하지 않는다. 기존 경로에 다시 생성하면
    # 삭제한 문서가 복원되고, 이동한 문서에는 최신 편집이 누락된다.
    if not real_path.is_file():
        raise HTTPException(status_code=404, detail="문서가 삭제되었거나 이동되었습니다")

    # Check lock
    current_lock = await get_current_lock_id(_lock_subject(token_data, virtual_path))
    if current_lock and current_lock != x_wopi_lock:
        return JSONResponse(
            status_code=409,
            content={"detail": "Lock mismatch"},
            headers={"X-WOPI-Lock": current_lock},
        )

    # Stream body to file
    body = await request.body()
    await _snapshot_before_put(db, real_path, user.id, virtual_path)
    _atomic_write(real_path, body)
    await _mark_after_put(real_path, user.id, virtual_path)

    # Invalidate file listing cache
    from app.files.service import invalidate_cache
    invalidate_cache(real_path.parent)

    logger.info("WOPI PutFile: %s by %s", virtual_path, token_data["user_id"])
    try:
        from app.files import activity as _act
        await _act.record(_act.canonical_key(virtual_path, user), token_data["user_id"], "edit",
                          {"via": "office"}, actor_name=token_data.get("user_name"))
    except Exception:
        pass

    return JSONResponse(
        content={"status": "ok"},
        headers={"X-WOPI-ItemVersion": str(int(real_path.stat().st_mtime * 1000))},
    )


@router.post("/files/{file_id}")
async def wopi_lock_operations(
    file_id: str,
    request: Request,
    access_token: str = Query(...),
    x_wopi_override: str = Header(..., alias="X-WOPI-Override"),
    x_wopi_lock: str = Header("", alias="X-WOPI-Lock"),
    x_wopi_old_lock: str = Header("", alias="X-WOPI-OldLock"),
    db: AsyncSession = Depends(get_db),
):
    """WOPI Lock/Unlock/RefreshLock operations."""
    token_data = _get_token_data(access_token)
    virtual_path = _check_token_file(token_data, file_id)

    op = x_wopi_override.upper()
    subj = _lock_subject(token_data, virtual_path)
    can_edit = token_data.get("permissions") == "edit"
    # 잠금 조회·변경은 지금도 편집 권한이 있어야 한다(토큰 발급 뒤 권한 회수·정지·모듈 제한 반영).
    if can_edit and op in ("LOCK", "REFRESH_LOCK", "GET_LOCK", "UNLOCK"):
        try:
            await _recheck_access(token_data, virtual_path, db, "edit")
        except HTTPException as exc:
            if exc.status_code != 403 or op not in ("GET_LOCK", "UNLOCK"):
                raise
            # 권한 회수 뒤에는 자기 잠금만 정리할 수 있다. 충돌 응답에도 잠금 ID 를 싣지 않는다.
            if op == "UNLOCK" and not await release_lock(subj, x_wopi_lock, user_id=token_data["user_id"]):
                raise
            return Response(status_code=200, headers={"X-WOPI-Lock": ""})

    if op == "GET_LOCK" and not can_edit:
        # 보기 전용 토큰에는 현재 잠금 id 를 노출하지 않음(타 사용자의 잠금 해제에 악용 가능)
        return Response(status_code=200, headers={"X-WOPI-Lock": ""})
    if op in ("LOCK", "UNLOCK", "REFRESH_LOCK") and not can_edit:
        raise HTTPException(status_code=403, detail="Read-only token")

    if op == "LOCK":
        if x_wopi_old_lock:
            # Unlock and relock
            await release_lock(subj, x_wopi_old_lock)

        success, existing = await acquire_lock(
            virtual_path=subj,
            lock_id=x_wopi_lock,
            user_id=token_data["user_id"],
            user_name=token_data.get("user_name", ""),
            editor=token_data.get("editor", ""),
        )
        if not success and existing:
            return JSONResponse(
                status_code=409,
                content={"detail": "Lock conflict"},
                headers={"X-WOPI-Lock": existing.get("lock_id", "")},
            )
        return Response(status_code=200, headers={"X-WOPI-ItemVersion": ""})

    elif op == "GET_LOCK":
        lock_id = await get_current_lock_id(subj)
        return Response(
            status_code=200,
            headers={"X-WOPI-Lock": lock_id},
        )

    elif op == "REFRESH_LOCK":
        ok = await refresh_lock(subj, x_wopi_lock)
        if not ok:
            current = await get_current_lock_id(subj)
            return JSONResponse(
                status_code=409,
                content={"detail": "Lock mismatch"},
                headers={"X-WOPI-Lock": current},
            )
        return Response(status_code=200)

    elif op == "UNLOCK":
        ok = await release_lock(subj, x_wopi_lock)
        if not ok:
            current = await get_current_lock_id(subj)
            return JSONResponse(
                status_code=409,
                content={"detail": "Lock mismatch"},
                headers={"X-WOPI-Lock": current},
            )
        return Response(status_code=200, headers={"X-WOPI-Lock": ""})

    else:
        raise HTTPException(status_code=501, detail=f"Unsupported WOPI operation: {op}")
