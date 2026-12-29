"""이어서 쓸 수 있는 zip 작성기 — 무압축(STORED), ZIP64, UTF-8 이름.

zipfile 모듈은 작성 도중 프로세스가 종료되면 이어서 쓸 수 없다. 이 모듈은 항목 하나를 완료할 때마다 체크포인트(ckpt.jsonl)에
위치·CRC·크기를 한 줄로 기록하고, 다시 시작하면 마지막 체크포인트 위치에서 파일을 자른 뒤 이어서 쓴다. 중앙 디렉터리는
마지막에 한 번 기록한다.

- 압축하지 않는다. 큰 선택은 대부분 사진·영상·압축 파일이므로 DEFLATE 는 CPU 만 사용하고 크기를 줄이지 못한다.
- 데이터 기술자(bit 3)를 사용하지 않는다. 데이터를 기록한 뒤 로컬 헤더의 CRC·크기를 수정한다 — 무압축과 데이터 기술자의
  조합을 읽지 못하는 도구가 있다.
- 이름에는 항상 UTF-8 플래그(bit 11)를 설정한다.
- 4 GiB 이상의 파일·오프셋과 65535개를 초과하는 항목은 ZIP64 로 기록한다.

체크포인트는 데이터를 flush 한 뒤에 기록한다. 프로세스 종료 시에는 페이지 캐시가 유지되므로 이 순서로 충분하다. 서버 전원 장애에
대비하여 주기적으로 fsync 하고, 다시 열 때 파일 길이가 체크포인트의 끝 위치보다 짧은 줄은 사용하지 않는다.
"""

from __future__ import annotations

import contextlib
import json
import os
import stat
import struct
import time
import zlib
from dataclasses import dataclass
from pathlib import Path
from typing import Iterable

PART_NAME = "bundle.zip.part"
FINAL_NAME = "bundle.zip"
CKPT_NAME = "ckpt.jsonl"
LOCK_NAME = "lock"
CHUNK = 1 << 20
FSYNC_EVERY_S = 5.0

_U32 = 0xFFFFFFFF                     # 헤더에서 ZIP64 확장 필드를 참조하도록 표시하는 값
_U16 = 0xFFFF
_Z64_SIZE = _U32                      # 이 값 이상의 크기·오프셋은 ZIP64 로 기록한다(시험은 값을 낮추어 검사한다)
_Z64_COUNT = _U16
_FLAG_UTF8 = 0x0800
_EXT_ATTR = (0o100644 << 16)          # 일반 파일 rw-r--r--
_MADE_BY = (3 << 8) | 45              # Unix, 4.5


class Aborted(Exception):
    """취소·종료 신호로 중단되었다(체크포인트는 유지된다)."""


@dataclass
class Entry:
    name: str
    offset: int
    crc: int
    size: int
    dtime: int
    ddate: int
    z64: bool
    end: int

    def to_json(self) -> str:
        return json.dumps({"n": self.name, "o": self.offset, "c": self.crc, "s": self.size, "t": self.dtime,
                           "d": self.ddate, "z": int(self.z64), "e": self.end}, ensure_ascii=False)

    @classmethod
    def from_json(cls, line: str) -> "Entry":
        d = json.loads(line)
        return cls(name=str(d["n"]), offset=int(d["o"]), crc=int(d["c"]), size=int(d["s"]), dtime=int(d["t"]),
                   ddate=int(d["d"]), z64=bool(d["z"]), end=int(d["e"]))


class Progress:
    """작성 스레드가 기록하고 이벤트 루프가 읽는다."""

    __slots__ = ("bytes", "files", "skipped")

    def __init__(self) -> None:
        self.bytes = 0
        self.files = 0
        self.skipped = 0


def _dos_time(mtime: float) -> tuple[int, int]:
    t = time.localtime(mtime)
    if t.tm_year < 1980:
        return 0, (0 << 9) | (1 << 5) | 1
    year = min(t.tm_year, 2107)
    return (t.tm_hour << 11) | (t.tm_min << 5) | (t.tm_sec // 2), ((year - 1980) << 9) | (t.tm_mon << 5) | t.tm_mday


def _local_header(name_b: bytes, crc: int, size: int, dtime: int, ddate: int, z64: bool) -> bytes:
    if z64:
        extra = struct.pack("<HHQQ", 0x0001, 16, size, size)
        csize = usize = _U32
        need = 45
    else:
        extra = b""
        csize = usize = size
        need = 20
    return struct.pack("<IHHHHHIIIHH", 0x04034B50, need, _FLAG_UTF8, 0, dtime, ddate, crc, csize, usize,
                       len(name_b), len(extra)) + name_b + extra


def _central_header(e: Entry) -> bytes:
    name_b = e.name.encode("utf-8")
    z_fields: list[int] = []
    usize = csize = e.size
    off = e.offset
    if e.size >= _Z64_SIZE:
        z_fields += [e.size, e.size]
        usize = csize = _U32
    if e.offset >= _Z64_SIZE:
        z_fields.append(e.offset)
        off = _U32
    extra = struct.pack("<HH", 0x0001, 8 * len(z_fields)) + b"".join(struct.pack("<Q", v) for v in z_fields) \
        if z_fields else b""
    need = 45 if (z_fields or e.z64) else 20
    return struct.pack("<IHHHHHHIIIHHHHHII", 0x02014B50, _MADE_BY, need, _FLAG_UTF8, 0, e.dtime, e.ddate,
                       e.crc, csize, usize, len(name_b), len(extra), 0, 0, 0, _EXT_ATTR, off) + name_b + extra


def _end_records(count: int, cd_offset: int, cd_size: int) -> bytes:
    out = b""
    if count >= _Z64_COUNT or cd_offset >= _Z64_SIZE or cd_size >= _Z64_SIZE:
        z_off = cd_offset + cd_size
        out += struct.pack("<IQHHIIQQQQ", 0x06064B50, 44, _MADE_BY, 45, 0, 0, count, count, cd_size, cd_offset)
        out += struct.pack("<IIQI", 0x07064B50, 0, z_off, 1)
    n16 = _U16 if count >= _Z64_COUNT else count
    out += struct.pack("<IHHHHIIH", 0x06054B50, 0, 0, n16, n16,
                       _U32 if cd_size >= _Z64_SIZE else cd_size, _U32 if cd_offset >= _Z64_SIZE else cd_offset, 0)
    return out


@contextlib.contextmanager
def exclusive(job_dir: Path):
    """작업 폴더의 잠금 파일을 획득한다. 다른 프로세스가 작성 중이면 Aborted.

    하트비트가 지연되어 다른 워커가 작업을 인계받은 경우에도 두 프로세스가 같은 파일에 쓰지 않게 한다. 프로세스가 종료되면 OS 가
    잠금을 해제한다. 잠금을 지원하지 않는 저장소에서는 잠금 없이 진행한다(하트비트 판정은 그대로 적용된다).
    """
    job_dir.mkdir(parents=True, exist_ok=True)
    with open(job_dir / LOCK_NAME, "w") as f:
        try:
            import fcntl

            fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise Aborted() from None
        except (ImportError, OSError):
            pass
        yield


def load_checkpoint(job_dir: Path) -> tuple[list[Entry], int]:
    """(완료한 항목, 이어서 쓸 위치). 중단된 파일이 없으면 ([], 0)."""
    part = job_dir / PART_NAME
    ck = job_dir / CKPT_NAME
    if not part.is_file() or not ck.is_file():
        return [], 0
    have = part.stat().st_size
    entries: list[Entry] = []
    end = 0
    try:
        with open(ck, encoding="utf-8") as f:
            for line in f:
                if not line.endswith("\n"):
                    break                     # 기록이 완료되지 않은 줄
                try:
                    e = Entry.from_json(line)
                except (ValueError, KeyError, TypeError):
                    break
                if e.end > have or e.offset != end:
                    break                     # 데이터가 디스크에 기록되지 않은 줄부터 제외한다
                entries.append(e)
                end = e.end
    except OSError:
        return [], 0
    return entries, end


def build(job_dir: Path, items: Iterable[tuple[Path, str]], progress: Progress, abort, *,
          fsync_every: float = FSYNC_EVERY_S) -> tuple[Path, int, int]:
    """items((원본 경로, zip 안의 이름))로 job_dir/bundle.zip 을 만든다. (경로, zip 크기, 포함한 파일 수).

    abort: threading.Event — 설정되면 Aborted. 체크포인트가 있으면 이어서 쓴다.
    """
    with exclusive(job_dir):
        return _build(job_dir, items, progress, abort, fsync_every)


def _build(job_dir: Path, items: Iterable[tuple[Path, str]], progress: Progress, abort,
           fsync_every: float) -> tuple[Path, int, int]:
    part = job_dir / PART_NAME
    ck_path = job_dir / CKPT_NAME
    entries, end = load_checkpoint(job_dir)
    done = {e.name for e in entries}
    progress.bytes = sum(e.size for e in entries)
    progress.files = len(entries)

    # 유효한 줄만으로 체크포인트를 다시 기록한다
    with open(ck_path, "w", encoding="utf-8") as ck:
        for e in entries:
            ck.write(e.to_json() + "\n")
    f = open(part, "r+b" if (part.exists() and entries) else "w+b")
    try:
        f.truncate(end)
        f.seek(end)
        last_sync = time.monotonic()
        with open(ck_path, "a", encoding="utf-8") as ck:
            for src, arc in items:
                if abort.is_set():
                    raise Aborted()
                arc = arc.replace("\\", "/").lstrip("/")
                if not arc or arc in done:
                    continue
                try:
                    st = os.stat(src, follow_symlinks=False)
                except OSError:
                    progress.skipped += 1
                    continue
                if not stat.S_ISREG(st.st_mode):
                    continue
                limit = st.st_size
                z64 = limit >= _Z64_SIZE
                dtime, ddate = _dos_time(st.st_mtime)
                name_b = arc.encode("utf-8")
                offset = f.tell()
                crc = 0
                n = 0
                try:
                    with open(src, "rb") as s:
                        f.write(_local_header(name_b, 0, 0, dtime, ddate, z64))
                        while n < limit:
                            chunk = s.read(min(CHUNK, limit - n))
                            if not chunk:
                                break                # 읽는 동안 파일이 줄었다 — 실제 길이로 기록한다
                            f.write(chunk)
                            crc = zlib.crc32(chunk, crc)
                            n += len(chunk)
                            progress.bytes += len(chunk)
                            if abort.is_set():
                                raise Aborted()
                except Aborted:
                    raise
                except OSError:
                    # 읽을 수 없는 파일은 제외하고 같은 위치에 다음 항목을 기록한다
                    progress.bytes -= n
                    f.seek(offset)
                    f.truncate(offset)
                    progress.skipped += 1
                    continue
                after = f.tell()
                f.seek(offset)
                f.write(_local_header(name_b, crc, n, dtime, ddate, z64))
                f.seek(after)
                e = Entry(name=arc, offset=offset, crc=crc, size=n, dtime=dtime, ddate=ddate, z64=z64, end=after)
                entries.append(e)
                done.add(arc)
                progress.files += 1
                f.flush()
                ck.write(e.to_json() + "\n")
                ck.flush()
                if time.monotonic() - last_sync >= fsync_every:
                    os.fsync(f.fileno())
                    os.fsync(ck.fileno())
                    last_sync = time.monotonic()
        if abort.is_set():
            raise Aborted()
        cd_offset = f.tell()
        cd = b"".join(_central_header(e) for e in entries)
        f.write(cd)
        f.write(_end_records(len(entries), cd_offset, len(cd)))
        f.truncate(f.tell())
        f.flush()
        os.fsync(f.fileno())
        size = f.tell()
    finally:
        f.close()
    final = job_dir / FINAL_NAME
    os.replace(part, final)
    try:
        ck_path.unlink()
    except OSError:
        pass
    return final, size, len(entries)
