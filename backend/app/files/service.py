"""File system operations with path security enforcement."""

import logging
import mimetypes
import os
import shutil
import time
from datetime import datetime, timezone
from pathlib import Path

from app.config import get_settings
from app.db.models import User
from app.files.schemas import FileItem

settings = get_settings()
logger = logging.getLogger(__name__)

STORAGE_ROOT = Path(settings.storage_root)

# TTL cache: {real_path_str: (timestamp, dir_mtime_ns, [FileItem, ...])}
# 디렉터리 mtime 을 함께 저장한다. invalidate_cache 는 해당 워커에서만 적용되고(uvicorn 워커 8개) 다른 워커는
# 30초 동안 이전 목록을 반환하여 새 폴더가 "있다/없다" 번갈아 표시된 사례가 있다. 항목 추가·삭제·이름 변경은 부모 mtime 을 변경한다.
_dir_cache: dict[str, tuple[float, int, list[FileItem]]] = {}
_CACHE_TTL = 30  # seconds

# TTL cache for directory sizes: {path_str: (timestamp, size_bytes)}
_size_cache: dict[str, tuple[float, int]] = {}
_SIZE_CACHE_TTL = 60  # seconds


class PathSecurityError(Exception):
    pass


class AccessDeniedError(Exception):
    pass


def _ensure_dir(path: Path) -> None:
    """디렉터리 생성을 시도한다. 실패(저장소 미마운트·권한)는 무시하고 이후 단계의 존재 확인에 판정을 맡긴다."""
    try:
        path.mkdir(parents=True, exist_ok=True)
    except OSError as e:
        logger.warning("개인 폴더 생성 실패: %s (%s)", path, e)


def _resolve_virtual_path(virtual_path: str, user: User) -> Path:
    """Resolve a virtual path (my/... or shared/...) to a real filesystem path.

    Raises PathSecurityError if path traversal is detected.
    Raises AccessDeniedError if user lacks permission.
    """
    # Normalize and strip leading slashes
    vp = virtual_path.strip("/")
    if not vp:
        raise PathSecurityError("Empty path")

    parts = vp.split("/", 1)
    root_segment = parts[0]
    rest = parts[1] if len(parts) > 1 else ""

    if root_segment == "my":
        base = STORAGE_ROOT / "users" / user.id
        # 개인 폴더는 최초 사용 시점에 생성한다. 파일 화면 이외의 진입 경로(대시보드의 문서 생성 등)가
        # 파일 화면보다 먼저 호출되면 폴더가 없어 404 로 실패하였으므로, 경로 해석 단계에서 생성을 보장한다.
        _ensure_dir(base)
    elif root_segment == "shared":
        base = STORAGE_ROOT / "shared"
    elif root_segment == "users" and user.is_admin:
        # Admin can browse all user directories
        base = STORAGE_ROOT / "users"
        if rest:
            real = (base / rest).resolve()
            if not real.is_relative_to(base.resolve()):
                raise PathSecurityError("Path traversal detected")
            return real
        return base.resolve()
    else:
        raise AccessDeniedError(f"Unknown root: {root_segment}")

    if rest:
        real = (base / rest).resolve()
    else:
        real = base.resolve()

    # Security: ensure resolved path is within the allowed base
    if not real.is_relative_to(base.resolve()):
        raise PathSecurityError("Path traversal detected")

    return real


def resolve_path(virtual_path: str, user: User) -> Path:
    """Public wrapper for path resolution."""
    return _resolve_virtual_path(virtual_path, user)


def compute_etag(st: os.stat_result) -> str:
    """파일 ETag — mtime(ns)+크기. 내용 해시가 아닌 stat 만으로 산출하므로 추가 비용이 없다.

    동일한 공식을 목록(`FileItem.etag`)과 다운로드 응답(`ETag` 헤더)이 공용한다.
    업로드가 클라이언트 mtime 을 보존하므로 동일 파일을 재업로드해도 값이 유지된다.
    """
    return f'"{st.st_mtime_ns:x}-{st.st_size:x}"'


def etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 7232 If-None-Match 비교(약한 비교 — W/ 접두어는 무시). `*` 는 항상 일치."""
    if not if_none_match:
        return False
    if if_none_match.strip() == "*":
        return True
    mine = etag[2:] if etag.startswith("W/") else etag
    for raw in if_none_match.split(","):
        tag = raw.strip()
        if tag.startswith("W/"):
            tag = tag[2:]
        if tag == mine:
            return True
    return False


def apply_mtime(target: Path, mtime_ms: int | None) -> None:
    """클라이언트가 전달한 수정 시각(epoch ms)을 보존한다. 없으면 변경하지 않는다(=업로드 시각).

    미적용 시 서버 mtime=업로드 시각이 되어 동기화 스냅샷이 방금 업로드한 파일을
    "서버에서 바뀜" 으로 판정한다. 동일한 공식이 ETag 에도 사용되므로 재업로드 시에도 값이 유지된다.
    """
    if mtime_ms is None:
        return
    try:
        os.utime(target, ns=(time.time_ns(), int(mtime_ms) * 1_000_000))
    except (OSError, OverflowError, ValueError):
        pass


def ensure_user_dir(user: User) -> Path:
    """Ensure user's personal directory exists."""
    user_dir = STORAGE_ROOT / "users" / user.id
    user_dir.mkdir(parents=True, exist_ok=True)
    return user_dir


def ensure_shared_dir() -> None:
    """Ensure shared directory exists."""
    shared_dir = STORAGE_ROOT / "shared"
    shared_dir.mkdir(parents=True, exist_ok=True)


# ─── 버전 관리 (my/ 파일 대상) ───
# 이전본 스냅샷을 STORAGE_ROOT/.versions/<owner_id>/<relpath>/<epoch_ms> 로 보관.

VERSIONS_ROOT = STORAGE_ROOT / ".versions"


def owner_relpath_from_my(virtual_path: str) -> str | None:
    """'my/docs/x.pdf' → 'docs/x.pdf'. my/ 아래가 아니면 None(버전 대상 아님)."""
    vp = virtual_path.strip("/")
    if vp == "my" or not vp.startswith("my/"):
        return None
    return vp[len("my/"):]


def _version_dir(owner_id: str, relpath: str) -> Path:
    d = (VERSIONS_ROOT / owner_id / relpath).resolve()
    base = (VERSIONS_ROOT / owner_id).resolve()
    if not d.is_relative_to(base):
        raise PathSecurityError("Path traversal detected")
    return d


def _rel_of(owner_vpath: str | None) -> str | None:
    return owner_relpath_from_my(owner_vpath) if owner_vpath else None


def move_versions(owner_id: str | None, old_owner_vpath: str | None, new_owner_vpath: str | None) -> None:
    """이름 변경·이동 후 버전 스냅샷 폴더도 이동한다(폴더면 하위 파일 버전 전체).

    스냅샷이 경로에 종속되어 이전에는 이동 시 버전 기록이 소실되었다. 새 위치에 남은 이전 스냅샷
    (동일 이름으로 삭제된 파일의 것)은 삭제 후 이동한다. my/ 밖으로 이동하면 버전 대상이 아니므로 삭제한다."""
    if not owner_id:
        return
    old_rel, new_rel = _rel_of(old_owner_vpath), _rel_of(new_owner_vpath)
    if not old_rel:
        return
    if not new_rel:
        drop_version_rel(owner_id, old_rel)
        return
    move_version_rel(owner_id, old_rel, new_rel)


def move_version_rel(owner_id: str, src_rel: str, dst_rel: str) -> bool:
    """`.versions/<owner>/<src_rel>` 를 `<dst_rel>` 로 이동한다(폴더이면 하위 전체). 이동했으면 True.

    대상 경로에 남은 이전 스냅샷은 삭제한다. 휴지통 이동·복원에도 사용한다(files/trash_meta.py).
    """
    try:
        src = _version_dir(owner_id, src_rel)
        if not src.exists():
            return False
        dst = _version_dir(owner_id, dst_rel)
        if dst == src:
            return False
        if dst.exists():
            shutil.rmtree(dst, ignore_errors=True)
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.move(str(src), str(dst))
        return True
    except (OSError, PathSecurityError):
        logger.warning("[files] 버전 스냅샷 이동 실패: %s/%s → %s", owner_id, src_rel, dst_rel, exc_info=True)
        return False


def drop_version_rel(owner_id: str, rel: str) -> None:
    """`.versions/<owner>/<rel>` 를 삭제한다(없으면 무시)."""
    try:
        d = _version_dir(owner_id, rel)
        if d.exists() and d != (VERSIONS_ROOT / owner_id).resolve():
            shutil.rmtree(d, ignore_errors=True)
    except (OSError, PathSecurityError):
        logger.warning("[files] 버전 스냅샷 삭제 실패: %s/%s", owner_id, rel, exc_info=True)


def drop_versions(owner_id: str | None, owner_vpath: str | None) -> None:
    """영구 삭제 후 버전 스냅샷도 삭제한다(이전에는 .versions 에 고아로 남아 저장 공간을 점유했다)."""
    rel = _rel_of(owner_vpath)
    if not owner_id or not rel:
        return
    drop_version_rel(owner_id, rel)


def snapshot_version(real_file: Path, owner_id: str, relpath: str) -> None:
    """덮어쓰기 직전 현재 파일을 버전 스냅샷으로 보관. 파일이 아니면 무시."""
    if not real_file.is_file():
        return
    vdir = _version_dir(owner_id, relpath)
    vdir.mkdir(parents=True, exist_ok=True)
    ts = str(int(time.time() * 1000))
    shutil.copy2(real_file, vdir / ts)


def list_versions(owner_id: str, relpath: str) -> list[dict]:
    """스냅샷 목록(최신순): version(epoch_ms), size, created_at."""
    try:
        vdir = _version_dir(owner_id, relpath)
    except PathSecurityError:
        return []
    if not vdir.is_dir():
        return []
    out = []
    for f in vdir.iterdir():
        if not f.is_file() or not f.name.isdigit():
            continue
        st = f.stat()
        out.append({
            "version": f.name,
            "size": st.st_size,
            "created_at": datetime.fromtimestamp(int(f.name) / 1000, tz=timezone.utc).isoformat(),
        })
    return sorted(out, key=lambda x: x["version"], reverse=True)


def restore_version(real_file: Path, owner_id: str, relpath: str, version: str) -> bool:
    """지정 버전으로 복원. 복원 전 현재본을 새 스냅샷으로 남김(비파괴). 성공 시 True."""
    if not version.isdigit():
        return False
    vdir = _version_dir(owner_id, relpath)
    snap = vdir / version
    if not snap.is_file():
        return False
    snapshot_version(real_file, owner_id, relpath)  # 현재본 보존
    real_file.parent.mkdir(parents=True, exist_ok=True)
    shutil.copy2(snap, real_file)
    return True


def version_count(owner_id: str, relpath: str) -> int:
    try:
        vdir = _version_dir(owner_id, relpath)
    except PathSecurityError:
        return 0
    if not vdir.is_dir():
        return 0
    return sum(1 for f in vdir.iterdir() if f.is_file() and f.name.isdigit())


# 목록에서 숨길 항목.
#   "."  — 앱 내부용(.trash, .versions) + 유닉스 숨김 관례
#   NAS 시스템 이름 — QNAP·Synology 가 공유 폴더 내에 생성하는 항목. NFS 로 그대로 노출된다.
#          "@ 로 시작하면 전부 숨김" 방식은 "@회의록" 같은 사용자 이름까지 사용 불가로 만들므로
#          알려진 이름 목록으로만 숨긴다.
#          (".@__thumb" 처럼 점으로 시작하는 항목은 "." 규칙이 이미 처리한다.)
#          비교는 대소문자를 무시한다. NAS 펌웨어·프로토콜에 따라 "@recycle" 로도 표시된다.
#          새 시스템 이름이 목록에 노출되면 이곳 한 곳에만 추가한다(목록·검색·색인·공유 링크·zip 이 모두 이 함수를 사용한다).
_HIDDEN_PREFIXES = (".",)
NAS_SYSTEM_NAMES = frozenset(n.lower() for n in (
    # QNAP
    "@Recycle", "@Recently-Snapshot", "@Snapshot", "@__thumb", "@Transcode", "@upload_cache",
    # Synology
    "@eaDir", "@tmp", "@SynoResource", "@SynoEAStream", "@sharebin", "#recycle", "#snapshot",
))


def is_system_name(name: str) -> bool:
    """NAS 가 생성한 시스템 폴더·파일 이름인지 여부(사용자는 생성·열람 불가)."""
    return name.lower() in NAS_SYSTEM_NAMES


def is_hidden_name(name: str) -> bool:
    """목록·검색·색인·공유 링크·zip 에서 숨길 이름 — 숨김 판정은 이곳 한 곳에서 수행."""
    return name.startswith(_HIDDEN_PREFIXES) or is_system_name(name)


_is_hidden = is_hidden_name   # 이전 이름(동일 모듈·router 에서 사용)


class InvalidNameError(ValueError):
    """파일·폴더 이름으로 사용할 수 없는 값. 메시지는 사용자에게 그대로 표시된다(한국어)."""


def validate_name(raw: str | None) -> str:
    """새 파일·폴더 이름 검증 — 새 폴더·이름 변경·업로드가 공용한다. 정리된 이름을 반환한다.

    규칙을 한곳에 둔 이유: 이전에는 업로드만 검사하여 ".메모" 로 이름을 변경하면 성공했음에도
    목록(is_hidden_name)에서 사라졌고, 반대로 업로드는 "v1..2.txt" 같은 정상 이름까지 차단했다.
    `..` 는 이름 전체가 해당 값일 때만 위험하다(경로 구분자는 별도로 차단한다).
    "@회의록" 처럼 @ 로 시작하는 이름은 사용 가능하다. 차단 대상은 NAS 시스템 이름(@Recycle 등)뿐이다.
    """
    name = (raw or "").strip()
    if not name:
        raise InvalidNameError("이름을 입력하십시오")
    if name in (".", ".."):
        raise InvalidNameError("사용할 수 없는 이름입니다")
    if "/" in name or "\\" in name:
        raise InvalidNameError("이름에 / 또는 \\ 는 사용할 수 없습니다")
    if any(ord(ch) < 32 or ch == "\x7f" for ch in name):
        raise InvalidNameError("이름에 사용할 수 없는 문자가 있습니다")
    try:
        # 짝이 없는 서로게이트는 UTF-8 로 변환할 수 없어 색인·DB 기록에서 묶음 전체를 실패시킨다
        name.encode("utf-8")
    except UnicodeEncodeError:
        raise InvalidNameError("이름에 사용할 수 없는 문자가 있습니다")
    if is_system_name(name):
        raise InvalidNameError(f"'{name}' 은(는) 저장 장치가 사용하는 이름이라 사용할 수 없습니다(목록에 표시되지 않습니다)")
    if is_hidden_name(name):
        raise InvalidNameError("이름은 . 으로 시작할 수 없습니다(숨김 항목이 되어 목록에 표시되지 않습니다)")
    # 파일시스템 한도는 바이트 기준(한글 한 글자 = 3바이트)
    if len(name.encode("utf-8", "surrogatepass")) > 255:
        raise InvalidNameError("이름이 너무 깁니다")
    return name


def _scan_directory(real_path: Path, virtual_prefix: str) -> list[FileItem]:
    """Perform actual NFS I/O to list directory contents."""
    items: list[FileItem] = []
    try:
        for entry in sorted(real_path.iterdir(), key=lambda e: (not e.is_dir(), e.name.lower())):
            if _is_hidden(entry.name):
                continue
            stat = entry.stat()
            mime = None
            is_file = entry.is_file()
            if is_file:
                mime, _ = mimetypes.guess_type(entry.name)

            vpath = f"{virtual_prefix}/{entry.name}".strip("/")
            items.append(
                FileItem(
                    name=entry.name,
                    path=vpath,
                    is_dir=entry.is_dir(),
                    size=stat.st_size if is_file else 0,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                    mime_type=mime,
                    etag=compute_etag(stat) if is_file else None,
                )
            )
    except PermissionError:
        # 권한 문제로 목록 조회에 실패한 경우 기록 없이 빈 목록을 반환하지 않고 로그를 기록한다.
        # NAS 이전 후 일부 폴더의 POSIX ACL 에 `user:<appuser>:---` 가 설정되면
        # 파일탭이 "이 폴더는 비어 있습니다"만 표시한다. 기록 없이 처리하면 원인 파악이 어렵다.
        logger.warning("[files] 권한 거부로 목록을 읽지 못함: %s", real_path)
    return items


def list_directory(real_path: Path, virtual_prefix: str) -> list[FileItem]:
    """List contents of a directory (with TTL cache)."""
    if not real_path.is_dir():
        return []

    cache_key = str(real_path.resolve())
    now = time.monotonic()
    try:
        mtime = real_path.stat().st_mtime_ns
    except OSError:
        mtime = -1

    cached = _dir_cache.get(cache_key)
    if cached is not None:
        ts, cached_mtime, items = cached
        if now - ts < _CACHE_TTL and cached_mtime == mtime:
            return items

    items = _scan_directory(real_path, virtual_prefix)
    _dir_cache[cache_key] = (now, mtime, items)
    return items


def search_directory(
    real_base: Path,
    virtual_base: str,
    query: str,
    max_results: int = 500,
) -> list[FileItem]:
    """Recursively search files AND folders under real_base whose name contains query.

    Case-insensitive substring match on the entry name. Returns the same FileItem
    shape as list_directory, with each item's full virtual path (virtual_base +
    relative path) so the frontend can derive the containing folder. Hidden entries
    (e.g. .trash) are skipped. Capped at max_results.
    """
    q = query.strip().lower()
    if not q or not real_base.is_dir():
        return []

    results: list[FileItem] = []
    for dirpath, dirnames, filenames in os.walk(real_base):
        # Skip hidden directories (.trash, etc.) — prune in-place
        dirnames[:] = [d for d in dirnames if not _is_hidden(d)]
        rel_dir = Path(dirpath).relative_to(real_base)
        rel_prefix = "" if str(rel_dir) == "." else rel_dir.as_posix()

        for name, is_dir in [(d, True) for d in dirnames] + [(f, False) for f in filenames]:
            if _is_hidden(name):
                continue
            if q not in name.lower():
                continue
            entry = Path(dirpath) / name
            try:
                stat = entry.stat()
            except OSError:
                continue
            mime = None
            if not is_dir:
                mime, _ = mimetypes.guess_type(name)
            rel = f"{rel_prefix}/{name}" if rel_prefix else name
            vpath = f"{virtual_base}/{rel}".strip("/")
            results.append(
                FileItem(
                    name=name,
                    path=vpath,
                    is_dir=is_dir,
                    size=stat.st_size if not is_dir else 0,
                    modified_at=datetime.fromtimestamp(stat.st_mtime, tz=timezone.utc),
                    mime_type=mime,
                    etag=None if is_dir else compute_etag(stat),
                )
            )
            if len(results) >= max_results:
                return results
    return results


def invalidate_cache(real_path: Path) -> None:
    """Remove a directory from the listing cache and size cache."""
    key = str(real_path.resolve())
    _dir_cache.pop(key, None)
    # Also invalidate size caches (parent dirs may be affected)
    _size_cache.clear()


def get_dir_size(path: Path) -> int:
    """Get total size of all files in a directory tree (with TTL cache)."""
    if not path.exists():
        return 0

    cache_key = str(path.resolve())
    now = time.monotonic()
    cached = _size_cache.get(cache_key)
    if cached is not None:
        ts, size = cached
        if now - ts < _SIZE_CACHE_TTL:
            return size

    # rglob 은 항목마다 is_file()·stat() 으로 stat 을 2회 호출한다(NAS 에서는 각각 네트워크 왕복).
    # os.scandir 는 항목 종류를 d_type 으로 제공하므로 파일에 대해서만 stat 1회로 충분하다. 링크된 디렉터리로는
    # 내려가지 않고(rglob 과 동일), 링크된 파일은 대상의 크기를 합산한다(is_file 과 동일).
    total = 0
    stack = [str(path)]
    while stack:
        d = stack.pop()
        try:
            it = os.scandir(d)
        except OSError:
            continue
        with it:
            for e in it:
                try:
                    if e.is_dir(follow_symlinks=False):
                        stack.append(e.path)
                    elif e.is_file():
                        total += e.stat().st_size
                except OSError:
                    continue

    _size_cache[cache_key] = (now, total)
    return total


def delete_path(real_path: Path) -> None:
    """Delete a file or directory."""
    if real_path.is_dir():
        shutil.rmtree(real_path)
    elif real_path.is_file():
        real_path.unlink()


def rename_path(real_path: Path, new_name: str) -> Path:
    """Rename a file or directory. Returns new path."""
    try:
        new_name = validate_name(new_name)
    except InvalidNameError as e:
        raise PathSecurityError(str(e))
    new_path = real_path.parent / new_name
    if new_path.exists():
        raise FileExistsError(f"'{new_name}' already exists")
    real_path.rename(new_path)
    return new_path


def move_path(src: Path, dst_dir: Path, copy: bool = False) -> Path:
    """Move or copy a file/directory into dst_dir."""
    dst_dir.mkdir(parents=True, exist_ok=True)
    target = dst_dir / src.name
    if target.exists():
        raise FileExistsError(f"'{src.name}' already exists in destination")

    if copy:
        if src.is_dir():
            shutil.copytree(src, target)
        else:
            shutil.copy2(src, target)
    else:
        shutil.move(str(src), str(target))

    return target
