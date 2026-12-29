"""휴지통 메타(users/<id>/.trash_meta.json)의 읽기·갱신과 휴지통 이름·버전 키 규칙.

메타는 휴지통 이름 → {original_path, trashed_at, deleted_by, versions?} 이다. 요청 처리(삭제·복원)와 보존 기간 정리가
각자 전체를 읽고 덮어쓰면, 정리가 큰 폴더를 삭제하는 동안 추가된 항목이 메타에서 누락되어 복원할 수 없다.
갱신은 모두 update() 로 수행한다.
- 사용자별 잠금 안에서 다시 읽고 변경한 뒤 임시 파일과 os.replace 로 교체한다.
- 잠금은 컨테이너 로컬 디렉터리(/tmp)의 flock 이다. 백엔드 워커는 한 컨테이너에서 같은 /tmp 를 공유한다. 저장소가 NFS 인
  경우 flock 이 잠금 데몬의 상태에 따라 장시간 대기할 수 있어 저장소에는 두지 않는다. 백엔드를 여러 컨테이너로 확장하면
  이 잠금은 컨테이너 안에서만 유효하다.

휴지통 이름은 "<14자리 시각>_<원래 이름>" 이며(retention.trashed_at_from_name 이 접두를 읽는다) 255바이트를 넘지 않도록
줄인다. 버전 스냅샷은 소프트 삭제 시 휴지통 키(.versions/<소유자>/.trash/<휴지통 주인>/<휴지통 이름>)로 이동한다.
"""

from __future__ import annotations

import json
import logging
import os
import tempfile
import threading
from contextlib import contextmanager
from pathlib import Path
from typing import Callable

logger = logging.getLogger(__name__)

META_NAME = ".trash_meta.json"
NAME_MAX_BYTES = 255
VERSIONS_TRASH_DIR = ".trash"

_thread_locks: dict[str, threading.Lock] = {}
_thread_locks_guard = threading.Lock()


def _lock_dir() -> Path:
    d = Path(tempfile.gettempdir()) / "ws-trash-meta-locks"
    d.mkdir(parents=True, exist_ok=True)
    return d


def _thread_lock(key: str) -> threading.Lock:
    with _thread_locks_guard:
        lk = _thread_locks.get(key)
        if lk is None:
            lk = _thread_locks[key] = threading.Lock()
        return lk


@contextmanager
def locked(meta_path: Path):
    """meta_path 하나에 대한 배타 잠금(같은 프로세스의 스레드 + 같은 컨테이너의 다른 워커)."""
    import hashlib

    key = hashlib.sha256(str(meta_path).encode("utf-8", "surrogatepass")).hexdigest()[:32]
    tl = _thread_lock(key)
    with tl:
        fh = None
        try:
            try:
                import fcntl  # 리눅스(운영 컨테이너). Windows 개발 환경은 스레드 잠금만 적용한다.
                fh = open(_lock_dir() / f"{key}.lock", "a+")
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            except ImportError:
                fh = None
            except OSError:
                logger.warning("[trash] 메타 잠금 파일을 열지 못해 스레드 잠금만 적용합니다: %s", meta_path, exc_info=True)
                if fh is not None:
                    fh.close()
                fh = None
            yield
        finally:
            if fh is not None:
                try:
                    import fcntl
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
                except Exception:  # noqa: BLE001
                    pass
                fh.close()


def read(meta_path: Path) -> dict:
    try:
        if meta_path.is_file():
            data = json.loads(meta_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
    except Exception:  # noqa: BLE001 — 손상된 메타는 빈 것으로 처리한다(항목 본체는 휴지통에 유지된다)
        logger.warning("[trash] 메타를 읽지 못했습니다: %s", meta_path, exc_info=True)
    return {}


def _write(meta_path: Path, meta: dict) -> None:
    meta_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = meta_path.with_name(f"{meta_path.name}.{os.getpid()}.{threading.get_ident()}.tmp")
    try:
        tmp.write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, meta_path)
    except BaseException:
        try:
            tmp.unlink()
        except OSError:
            pass
        raise


def update(meta_path: Path, fn: Callable[[dict], object]) -> object:
    """잠금 안에서 메타를 다시 읽어 fn(meta) 로 변경한 뒤 기록하고 fn 의 반환값을 반환한다.

    fn 은 meta 를 직접 변경한다. 변경이 없으면 기록하지 않는다.
    """
    with locked(meta_path):
        meta = read(meta_path)
        before = json.dumps(meta, sort_keys=True, ensure_ascii=False)
        result = fn(meta)
        if json.dumps(meta, sort_keys=True, ensure_ascii=False) != before:
            _write(meta_path, meta)
        return result


# ─── 휴지통 이름 ───


def _truncate_utf8(s: str, max_bytes: int) -> str:
    b = s.encode("utf-8", "surrogateescape")
    if len(b) <= max_bytes:
        return s
    return b[:max(0, max_bytes)].decode("utf-8", "ignore")


def trash_name_for(ts: str, name: str, counter: int = 0) -> str:
    """'<시각>_[<번호>_]<이름>' — 전체가 255바이트를 넘으면 이름을 줄인다(확장자는 유지한다)."""
    prefix = f"{ts}_{counter}_" if counter else f"{ts}_"
    room = NAME_MAX_BYTES - len(prefix.encode("ascii"))
    if len(name.encode("utf-8", "surrogateescape")) <= room:
        return prefix + name
    stem, ext = os.path.splitext(name)
    ext_b = len(ext.encode("utf-8", "surrogateescape"))
    if not ext or ext_b > 32 or ext_b >= room:
        return prefix + _truncate_utf8(name, room)
    return prefix + _truncate_utf8(stem, room - ext_b) + ext


# ─── 버전 스냅샷 휴지통 키 ───


def versions_trash_rel(trash_owner: str, trash_name: str) -> str:
    """휴지통에 있는 동안 버전 스냅샷을 두는 상대 경로(.versions/<소유자>/ 아래)."""
    return f"{VERSIONS_TRASH_DIR}/{trash_owner}/{trash_name}"
