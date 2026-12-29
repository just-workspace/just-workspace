"""사용자 삭제 시 다른 사용자와 함께 사용하는 데이터의 소유 이전 — 회의·일정·AI 프로젝트·파일.

users_ext.delete_user 가 호출한다. 이전하지 않으면 DB 의 ON DELETE CASCADE 로 삭제 대상이 주최한 회의·초대한 일정과
공유하던 파일의 권한이 다른 사용자의 몫까지 함께 삭제된다.

이전 규칙
---------
회의(meetings.host_user_id)
  - 예정·진행 중(repo.ACTIVE) 회의가 있으면 인수자가 필수이다(transfer_required).
  - 인수자가 있으면 지난 회의까지 모두 이전한다(초대받은 사용자의 기록·녹화 권한 유지).
    녹화 행(meeting_recordings.host_user_id)도 함께 이전한다. 진행 중인 방의 Redis 메타는 커밋 후 변경한다.
일정
  - 공유한 캘린더(calendar_shares 가 있는 캘린더)는 캘린더 단위로 이전한다.
  - 그 외의 캘린더에서는 다른 참석자가 있는 일정과 이전하는 회의에 연결된 일정만 인수자의 새 캘린더
    "<사용자명> 이관 일정" 으로 옮긴다(회차 예외 행 포함). 개인 일정은 삭제된다.
  - 앞으로 열릴(종료되지 않은·반복이 끝나지 않은) 공유 일정이 있으면 인수자가 필수이다.
AI 프로젝트(app.ai.models — users FK 없음)
  - 그룹에 공유한 프로젝트(share_group_id 또는 ai_project_shares)가 있으면 인수자가 필수이며 인수자에게 이전한다.
  - 공유하지 않은 프로젝트는 개인 데이터이므로 삭제한다(지식 파일·공유 행 포함).
  - 인수자 없이 호출되면 공유 중인 프로젝트는 변경하지 않는다.
파일(선택, transfer_files=true)
  - storage/users/<id>/ 의 숨김이 아닌 항목을 인수자의 my/<사용자명> 이관 파일/ 로 옮긴다.
    .trash 등 숨김 항목과 외부 메일 보관 폴더(app.mail.archive.ARCHIVE_DIRNAME — 개인 메일의 본문·첨부)는
    원래 폴더에 남긴다. 옮기는 항목의 버전 스냅샷(.versions/<id>/<항목>)도 함께 옮긴다.
  - 인수자에게 파일 할당(files.user_quota_gb)이 있으면 옮길 크기가 남은 용량을 초과할 때 거부한다.
  - 공유(file_shares)·파일 댓글(file_comments)·공유 링크(share_links)·채널 연결 폴더·AI 지식 파일의
    소유자와 경로를 새 위치로 변경한다. 인수자 본인에게 설정된 공유는 삭제한다(본인 파일이 된다).

디스크와 DB 의 일치
-------------------
디스크 이동은 DB 커밋 전에 수행한다. 이동할 때마다 storage/.transfers/<id>.json 에 먼저 기록하고, 완료·실패가 확정되면
기록을 삭제한다. 커밋 전에 실패하면 즉시 되돌린다. 프로세스가 중단되거나 커밋 결과를 확인하지 못하면 기록이 남으며,
recover_interrupted 가 사용자의 존재 여부로 결과를 판정한다(남아 있으면 되돌리고, 삭제되었으면 옮긴 상태를 유지한다).
파일을 삭제하는 단계는 없다.
"""

from __future__ import annotations

import json
import logging
import os
import shutil
import tempfile
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from sqlalchemy import delete, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

logger = logging.getLogger(__name__)

KEY_MEETINGS = "meetings.host_user_id"
KEY_SHARED_CALENDARS = "calendars.shared"
KEY_SHARED_EVENTS = "calendar_events.shared"
KEY_AI_PROJECTS = "ai_projects.shared"


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


# ── 회의 ─────────────────────────────────────────────────


async def _meetings(db: AsyncSession, uid: str):
    from app.db.models import MeetingDB
    return (await db.execute(select(MeetingDB).where(MeetingDB.host_user_id == uid))).scalars().all()


async def _active_meeting_count(db: AsyncSession, uid: str) -> int:
    from app.db.models import MeetingDB
    from app.meetings import repo
    return int((await db.execute(select(func.count()).select_from(MeetingDB).where(
        MeetingDB.host_user_id == uid, MeetingDB.status.in_(repo.ACTIVE)))).scalar() or 0)


# ── 일정 ─────────────────────────────────────────────────


async def _shared_calendar_ids(db: AsyncSession, uid: str) -> list[str]:
    from app.db.models import CalendarDB, CalendarShareDB
    rows = (await db.execute(
        select(CalendarDB.id).where(CalendarDB.user_id == uid)
        .where(CalendarDB.id.in_(select(CalendarShareDB.calendar_id)))
    )).scalars().all()
    return list(rows)


async def _shared_events(db: AsyncSession, uid: str, exclude_calendars: list[str]) -> list:
    """다른 참석자가 있는 일정(마스터·단건·회차 예외) — 캘린더 단위로 이전하는 것은 제외한다."""
    from app.db.models import CalendarDB, CalendarEventAttendee, CalendarEventDB
    others = select(CalendarEventAttendee.event_id).where(
        or_(CalendarEventAttendee.user_id.is_(None), CalendarEventAttendee.user_id != uid))
    stmt = (select(CalendarEventDB).join(CalendarDB, CalendarDB.id == CalendarEventDB.calendar_id)
            .where(CalendarDB.user_id == uid, CalendarEventDB.id.in_(others)))
    if exclude_calendars:
        stmt = stmt.where(CalendarEventDB.calendar_id.not_in(exclude_calendars))
    return list((await db.execute(stmt)).scalars().all())


def _upcoming(ev, now: datetime) -> bool:
    end = _aware(ev.end) or _aware(ev.start)
    if end and end >= now:
        return True
    if ev.recurrence_rule:
        rend = _aware(ev.recurrence_end)
        return rend is None or rend >= now
    return False


async def shared_impact(db: AsyncSession, uid: str) -> tuple[dict, dict]:
    """(인수자가 필수인 항목, 인수자가 있으면 함께 이전되는 항목) — 항목별 건수.

    조회 오류를 무시하지 않는다. 0건으로 처리하면 인수자 없이 삭제가 진행되어 다른 사용자의 회의·일정이 함께 삭제된다.
    """
    required: dict[str, int] = {}
    optional: dict[str, int] = {}
    meetings = await _meetings(db, uid)
    active = await _active_meeting_count(db, uid)
    if active:
        required[KEY_MEETINGS] = active
    if meetings:
        optional[KEY_MEETINGS] = len(meetings)
    cal_ids = await _shared_calendar_ids(db, uid)
    if cal_ids:
        required[KEY_SHARED_CALENDARS] = len(cal_ids)
        optional[KEY_SHARED_CALENDARS] = len(cal_ids)
    events = await _shared_events(db, uid, cal_ids)
    now = _now()
    up = len({e.parent_event_id or e.id for e in events if _upcoming(e, now)})
    if up:
        required[KEY_SHARED_EVENTS] = up
    if events:
        optional[KEY_SHARED_EVENTS] = len({e.parent_event_id or e.id for e in events})
    return required, optional


async def heir_saves(db: AsyncSession, uid: str) -> dict:
    """인수자를 지정하면 CASCADE 삭제에서 제외되는 건수 — 삭제 영향의 deleted 키 기준.
    삭제 모달이 "삭제됩니다" 건수에서 이 값을 차감하여 표시한다."""
    out: dict[str, int] = {}
    meetings = await _meetings(db, uid)
    if meetings:
        out["meetings.host_user_id"] = len(meetings)
    cal_ids = await _shared_calendar_ids(db, uid)
    if cal_ids:
        out["calendars.user_id"] = len(cal_ids)
    return out


# ── AI 프로젝트 ───────────────────────────────────────────


async def _ai_split(db: AsyncSession, uid: str) -> tuple[list[str], list[str]]:
    """(공유 프로젝트, 개인 프로젝트) id 목록."""
    from app.ai.models import AIProject, AIProjectShare

    rows = (await db.execute(
        select(AIProject.id, AIProject.share_group_id, AIProject.id.in_(select(AIProjectShare.project_id)))
        .where(AIProject.owner_id == uid)
    )).all()
    return [r[0] for r in rows if r[1] or r[2]], [r[0] for r in rows if not (r[1] or r[2])]


async def ai_impact(db: AsyncSession, uid: str) -> tuple[dict, dict]:
    """(인수자가 필수인 항목, 삭제되는 항목) — 항목별 건수."""
    shared, private = await _ai_split(db, uid)
    return ({KEY_AI_PROJECTS: len(shared)} if shared else {},
            {"ai_projects.owner_id": len(private)} if private else {})


async def transfer_or_delete_ai(db: AsyncSession, user, heir) -> dict:
    """공유 중인 AI 프로젝트는 heir 에게 이전하고 개인 프로젝트는 삭제한다(커밋하지 않는다).
    heir 가 없으면 공유 중인 프로젝트는 변경하지 않는다."""
    from app.ai.models import AIProject, AIProjectFile, AIProjectShare

    shared, private = await _ai_split(db, user.id)
    out = {"ai_projects_moved": 0, "ai_projects_deleted": len(private)}
    if heir is not None and shared:
        await db.execute(update(AIProject).where(AIProject.id.in_(shared)).values(owner_id=heir.id))
        out["ai_projects_moved"] = len(shared)
    if private:
        # 자식 행을 먼저 삭제한다 — DB 의 CASCADE 가 없는 설치에서도 고아 행이 남지 않도록 한다
        await db.execute(delete(AIProjectFile).where(AIProjectFile.project_id.in_(private)))
        await db.execute(delete(AIProjectShare).where(AIProjectShare.project_id.in_(private)))
        await db.execute(delete(AIProject).where(AIProject.id.in_(private)))
    return out


async def _transfer_calendar_name(db: AsyncSession, heir_id: str, username: str) -> str:
    from app.db.models import CalendarDB
    base = f"{username} 이관 일정"[:100]
    names = set((await db.execute(select(CalendarDB.name).where(CalendarDB.user_id == heir_id))).scalars().all())
    if base not in names:
        return base
    i = 2
    while f"{base} ({i})"[:100] in names:
        i += 1
    return f"{base} ({i})"[:100]


async def transfer_meetings_and_events(db: AsyncSession, user, heir) -> dict:
    """회의·공유 캘린더·공유 일정을 heir 에게 이전한다(커밋하지 않는다). 예정·진행 중인 방 이름은 rooms 로 반환한다."""
    from app.db.models import CalendarDB, CalendarEventDB, MeetingDB
    from app.meetings import repo

    out: dict = {"meetings": 0, "calendars": 0, "events": 0, "rooms": []}
    meetings = await _meetings(db, user.id)
    linked_event_ids: set[str] = set()
    for m in meetings:
        m.host_user_id = heir.id
        m.host_display_name = heir.display_name or heir.username
        if m.host_calendar_event_id:
            linked_event_ids.add(m.host_calendar_event_id)
        if m.status in repo.ACTIVE:
            out["rooms"].append(m.room_name)
        out["meetings"] += 1
    if meetings:
        from app.db.models import MeetingRecording
        await db.execute(update(MeetingRecording).where(MeetingRecording.host_user_id == user.id)
                         .values(host_user_id=heir.id))

    cal_ids = await _shared_calendar_ids(db, user.id)
    if cal_ids:
        await db.execute(update(CalendarDB).where(CalendarDB.id.in_(cal_ids)).values(user_id=heir.id))
        # 인수자 본인에게 설정된 공유는 본인 캘린더가 되므로 삭제한다
        from app.db.models import CalendarShareDB
        await db.execute(delete(CalendarShareDB).where(
            CalendarShareDB.calendar_id.in_(cal_ids), CalendarShareDB.shared_with_user_id == heir.id))
        out["calendars"] = len(cal_ids)

    events = await _shared_events(db, user.id, cal_ids)
    ids = {e.parent_event_id or e.id for e in events}     # 회차 예외에만 참석자가 있어도 마스터를 함께 옮긴다
    if linked_event_ids:
        extra = (await db.execute(
            select(CalendarEventDB.id).join(CalendarDB, CalendarDB.id == CalendarEventDB.calendar_id)
            .where(CalendarDB.user_id == user.id, CalendarEventDB.id.in_(linked_event_ids))
        )).scalars().all()
        ids |= set(extra)
    if ids:
        cal = CalendarDB(user_id=heir.id, name=await _transfer_calendar_name(db, heir.id, user.username),
                         color="#64748b", is_visible=True)
        db.add(cal)
        await db.flush()
        # 회차 예외 행(parent_event_id)도 마스터와 함께 옮긴다. 새 캘린더이므로 리소스 이름은 비운다(app/dav/ctag.py)
        await db.execute(update(CalendarEventDB).where(
            or_(CalendarEventDB.id.in_(ids), CalendarEventDB.parent_event_id.in_(ids))
        ).values(calendar_id=cal.id, dav_name=None))
        out["events"] = len(ids)
        out["calendar_id"] = cal.id
    return out


async def after_commit_meetings(rooms: list[str], heir) -> None:
    """예정·진행 중인 회의의 Redis 메타(24시간 캐시)의 호스트를 변경한다. 실패해도 원본은 DB 이다."""
    if not rooms:
        return
    from app.meetings import store
    for name in rooms:
        try:
            meta = await store.get_room_meta(name)
            if meta is None:
                continue
            meta.host_user_id = str(heir.id)
            meta.host_username = heir.username
            meta.host_display_name = heir.display_name or heir.username
            await store.save_room_meta(meta)
        except Exception as e:  # noqa: BLE001
            logger.warning("회의 메타 호스트 변경 실패(%s): %s", name, e)


# ── 파일 ─────────────────────────────────────────────────


def _roots() -> tuple[Path, Path]:
    from app.files import service as fs
    return Path(fs.STORAGE_ROOT), Path(fs.VERSIONS_ROOT)


def _visible_entries(uid: str) -> tuple[list[Path], list[Path]]:
    """(옮길 최상위 항목, 옮기지 않고 남는 항목) — 숨김 항목은 어느 쪽에도 포함하지 않는다."""
    from app.mail.archive import ARCHIVE_DIRNAME

    src = _roots()[0] / "users" / uid
    if not src.is_dir():
        return [], []
    shown = sorted(p for p in src.iterdir() if not p.name.startswith("."))
    return [p for p in shown if p.name != ARCHIVE_DIRNAME], [p for p in shown if p.name == ARCHIVE_DIRNAME]


FILE_NAMES_SHOWN = 50


def files_impact(uid: str) -> dict:
    """옮길 항목 수·이름(앞쪽 FILE_NAMES_SHOWN 개, 폴더는 끝에 /)·남는 항목."""
    entries, kept = _visible_entries(uid)
    return {
        "entries": len(entries),
        "names": [p.name + ("/" if p.is_dir() else "") for p in entries[:FILE_NAMES_SHOWN]],
        "kept": [p.name for p in kept],
    }


class HeirQuotaExceeded(Exception):
    def __init__(self, need: int, room: int, quota_gb: int):
        super().__init__(f"need={need} room={room}")
        self.need, self.room, self.quota_gb = need, room, quota_gb


class TransferBusy(Exception):
    """같은 사용자의 파일 이전이 다른 요청에서 진행 중이다."""


async def check_heir_quota(db: AsyncSession, user, heir) -> None:
    """인수자의 파일 할당이 있으면 옮길 크기가 남은 용량 이내인지 확인한다. 초과하면 HeirQuotaExceeded."""
    import asyncio

    from app.files import quota
    from app.files import service as fs

    quota_gb = await quota.get_user_quota_gb(db)
    entries, _kept = _visible_entries(user.id)
    if quota_gb <= 0 or not entries:
        return

    def _size() -> int:
        total = 0
        for p in entries:
            try:
                total += fs.get_dir_size(p) if p.is_dir() else p.stat().st_size
            except OSError:
                pass
        return total

    need = await asyncio.to_thread(_size)
    room = max(0, quota_gb * quota.GB - await quota.personal_usage(heir.id))
    if need > room:
        raise HeirQuotaExceeded(need, room, quota_gb)


def _safe_folder_name(username: str) -> str:
    name = "".join(ch for ch in f"{username} 이관 파일" if ch not in '/:*?"<>|' and ch not in (chr(92), chr(0))).strip(" .")
    # 파일 이름은 255바이트까지 허용된다 — 중복 번호(" (2)")를 붙일 여유를 둔다
    return name.encode("utf-8")[:230].decode("utf-8", "ignore").strip(" .") or "이관 파일"


def _unique_dir(parent: Path, name: str, also: Path) -> Path:
    """parent 와 also(버전 스냅샷 위치) 어느 쪽에도 없는 이름의 경로."""
    cand, i = name, 2
    while (parent / cand).exists() or (also / cand).exists():
        cand = f"{name} ({i})"
        i += 1
    return parent / cand


_active: set[str] = set()      # 본 프로세스에서 진행 중인 이전의 사용자 id


class Journal:
    """디스크 이동 기록 — 이동 전에 기록하고, 결과가 확정되면 삭제한다.

    진행 중 여부는 컨테이너 로컬(/tmp)의 flock 으로 판정한다(app/files/trash_meta.py 와 동일한 전제 — backend 컨테이너
    1개). 프로세스가 종료되면 잠금이 해제되므로 남은 기록은 중단된 이전으로 판정할 수 있다.
    """

    def __init__(self, uid: str):
        self.uid = uid
        self.path = _roots()[0] / ".transfers" / f"{uid}.json"
        self.moves: list[tuple[str, str]] = []
        self._fh = None

    def acquire(self) -> bool:
        if self.uid in _active:
            return False
        try:
            import fcntl
        except ImportError:                 # Windows 개발 환경 — 프로세스 안의 중복만 방지한다
            pass
        else:
            d = Path(tempfile.gettempdir()) / "ws-user-transfer-locks"
            d.mkdir(parents=True, exist_ok=True)
            fh = open(d / f"{self.uid}.lock", "a+")
            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
            except OSError:
                fh.close()
                return False
            self._fh = fh
        _active.add(self.uid)
        return True

    def release(self) -> None:
        if self._fh is not None:
            self._fh.close()
            self._fh = None
        _active.discard(self.uid)

    def load(self) -> bool:
        try:
            self.moves = [(str(a), str(b)) for a, b in json.loads(self.path.read_text(encoding="utf-8"))["moves"]]
            return True
        except FileNotFoundError:
            return False

    def _write(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"user_id": self.uid, "moves": self.moves}, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def mkdir(self, d: Path) -> None:
        self.moves.append(("", str(d)))     # 되돌릴 때 비어 있으면 삭제한다
        self._write()
        d.mkdir(parents=True, exist_ok=True)

    def move(self, src: Path, dst: Path) -> None:
        self.moves.append((str(src), str(dst)))
        self._write()
        shutil.move(str(src), str(dst))

    def undo(self) -> bool:
        """이동을 역순으로 되돌린다. 되돌리지 못한 항목이 없으면 기록을 삭제하고 True."""
        ok = True
        for src, dst in reversed(self.moves):
            try:
                if not src:
                    d = Path(dst)
                    if d.is_dir() and not any(d.iterdir()):
                        d.rmdir()
                elif Path(dst).exists() and not Path(src).exists():
                    Path(src).parent.mkdir(parents=True, exist_ok=True)
                    shutil.move(dst, src)
                elif Path(dst).exists():
                    # 원래 위치에 같은 이름이 있다(그 사이 새로 생성했거나 복사 중 중단) — 양쪽 모두 유지한다
                    logger.warning("파일 이전 되돌리기 생략 — 원래 위치에 같은 이름이 있습니다: %s", src)
            except Exception as e:  # noqa: BLE001
                ok = False
                logger.error("파일 이전 되돌리기 실패 %s → %s: %s", dst, src, e)
        if ok:
            self.finish()
        return ok

    def finish(self) -> None:
        """결과 확정 — 기록을 삭제한다."""
        try:
            self.path.unlink(missing_ok=True)
        except OSError as e:
            logger.warning("파일 이전 기록을 삭제하지 못했습니다(%s): %s", self.path, e)


@dataclass
class FileTransfer:
    journal: Journal
    folder: str | None = None                     # heir 기준 가상경로(my/<이관 폴더>)
    moved: int = 0                                # 옮긴 최상위 항목 수
    repointed: dict = field(default_factory=dict)

    def summary(self) -> dict:
        return {"folder": self.folder, "moved": self.moved, **self.repointed}


async def _settle(db: AsyncSession, j: Journal) -> None:
    """중단된 이전의 결과를 사용자의 존재 여부로 확정한다. 잠금을 보유한 상태에서 호출한다."""
    from app.db.models import User

    if not j.load():
        return
    if await db.scalar(select(User.id).where(User.id == j.uid)) is None:
        j.finish()                                # 삭제가 커밋되었다 — 옮긴 상태를 유지한다
        return
    if j.undo():
        logger.warning("중단된 파일 이전을 되돌렸습니다(user=%s)", j.uid)


async def recover_interrupted(db: AsyncSession) -> int:
    """남아 있는 이전 기록을 정리한다(주기 색인이 호출). 진행 중인 이전은 생략한다. 처리한 기록 수를 반환한다."""
    d = _roots()[0] / ".transfers"
    n = 0
    for p in sorted(d.glob("*.json")) if d.is_dir() else []:
        j = Journal(p.stem)
        if not j.acquire():
            continue
        try:
            await _settle(db, j)
            n += 1
        except Exception:  # noqa: BLE001 — 기록이 남으므로 다음 주기에 다시 시도한다
            logger.exception("파일 이전 기록을 처리하지 못했습니다: %s", p)
        finally:
            j.release()
    return n


async def settle_after_commit_error(db: AsyncSession, res: FileTransfer) -> None:
    """커밋 요청이 오류로 끝난 경우 — 서버에서 커밋되었는지 새 연결로 확인하여 확정한다.
    확인하지 못하면 기록을 남겨 recover_interrupted 가 처리한다."""
    from app.db.session import async_session

    try:
        async with async_session() as fresh:
            await _settle(fresh, res.journal)
    except Exception:  # noqa: BLE001
        logger.exception("파일 이전 결과를 확인하지 못했습니다. 주기 작업에서 다시 확인합니다(user=%s)", res.journal.uid)


async def transfer_files(db: AsyncSession, user, heir) -> FileTransfer:
    """개인 파일을 heir 의 이관 폴더로 옮기고 DB 참조를 변경한다(커밋하지 않는다).

    실패하면 이미 옮긴 항목을 되돌리고 예외를 발생시킨다. 성공하면 호출자가 커밋 결과에 따라 반환값의 journal 을
    finish(성공)·undo(실패)하고 release 한다. 다른 요청이 같은 사용자를 처리 중이면 TransferBusy.
    """
    j = Journal(user.id)
    if not j.acquire():
        raise TransferBusy(user.id)
    try:
        await _settle(db, j)                      # 이전 시도가 중단되었으면 먼저 되돌린다
        if j.path.exists():
            raise RuntimeError("중단된 파일 이전을 되돌리지 못했습니다")
        j.moves = []
        res = FileTransfer(journal=j)
        await _move_and_repoint(db, user, heir, res)
        return res
    except BaseException:                         # 요청 취소(CancelledError)도 되돌린다
        if j.moves:
            j.undo()
        j.release()
        raise


async def _move_and_repoint(db: AsyncSession, user, heir, res: FileTransfer) -> None:
    from app.ai.models import AIProjectFile
    from app.db.models import Channel, FileComment, FileShare, ShareLink
    from app.files import indexer

    counts = {"file_shares": 0, "file_comments": 0, "share_links": 0, "channel_folders": 0, "ai_files": 0}
    res.repointed = counts
    # 색인 — 이전 scope 는 삭제하고, 새 위치는 주기 색인이 heir scope 로 저장한다
    counts["index_rows_dropped"] = await indexer.drop_scope(db, user.id)
    entries, _kept = _visible_entries(user.id)
    if not entries:
        return

    storage, versions = _roots()
    vsrc, vheir = versions / user.id, versions / heir.id
    # 버전 스냅샷 위치(.versions/<heir>/<이름>)에 이전 스냅샷이 남아 있는 이름도 제외한다
    dst_dir = _unique_dir(storage / "users" / heir.id, _safe_folder_name(user.username), also=vheir)
    res.journal.mkdir(dst_dir)
    for p in entries:
        res.journal.move(p, dst_dir / p.name)
        res.moved += 1
    # 옮긴 항목의 버전 스냅샷만 옮긴다(남기는 항목의 스냅샷은 원래 위치에 둔다)
    snapshots = [p.name for p in entries if (vsrc / p.name).exists()]
    if snapshots:
        res.journal.mkdir(vheir / dst_dir.name)
        for name in snapshots:
            res.journal.move(vsrc / name, vheir / dst_dir.name / name)
    res.folder = new_vp = f"my/{dst_dir.name}"
    moved_names = {p.name for p in entries}

    def is_my(path: str | None) -> bool:
        pth = (path or "").strip("/")
        return pth == "my" or pth.startswith("my/")

    def mv(path: str | None) -> str | None:
        """옮긴 항목 아래의 my/ 경로이면 새 경로, 아니면 None(메일 보관 폴더·my 자체 등 남는 위치)."""
        pth = (path or "").strip("/")
        if not pth.startswith("my/") or pth[3:].split("/", 1)[0] not in moved_names:
            return None
        return f"{new_vp}/{pth[3:]}"

    # 공유·댓글 — 소유자를 heir 로, 경로를 이관 폴더 아래로 변경한다
    for model, key in ((FileShare, "file_shares"), (FileComment, "file_comments")):
        for r in (await db.execute(select(model).where(model.owner_id == user.id))).scalars().all():
            np = mv(r.file_path)
            if np is None:
                continue
            if model is FileShare and r.shared_with_user_id == heir.id:
                await db.delete(r)                # 인수자 본인의 파일이 되므로 공유가 필요하지 않다
                continue
            r.owner_id, r.file_path = heir.id, np
            counts[key] += 1
    # 공유 링크 — my/ 경로가 모두 옮긴 항목 아래인 경우에만 경로와 생성자를 변경한다(shared/ 는 그대로).
    # 남는 위치(메일 보관 폴더)를 포함하면 변경하지 않는다. 생성자의 계정과 함께 삭제된다
    for link in (await db.execute(select(ShareLink).where(ShareLink.created_by == user.id))).scalars().all():
        try:
            paths = json.loads(link.paths) if link.paths else None
        except ValueError:
            paths = None
        bundle = [str(p) for p in paths] if isinstance(paths, list) else []
        if any(is_my(p) and mv(p) is None for p in [link.file_path, *bundle]):
            continue
        if bundle:
            link.paths = json.dumps([mv(p) or p.strip("/") for p in bundle], ensure_ascii=False)
        link.file_path = mv(link.file_path) or link.file_path
        link.created_by = heir.id
        counts["share_links"] += 1
    # 채널 파일 탭의 연결 폴더
    for ch in (await db.execute(select(Channel).where(Channel.linked_folder_owner_id == user.id))).scalars().all():
        np = mv(ch.linked_folder_path)
        if np is not None:
            ch.linked_folder_owner_id, ch.linked_folder_path = heir.id, np
            counts["channel_folders"] += 1
    # AI 프로젝트 지식 파일(저장 영역 소유자 + my/ 경로)
    for f in (await db.execute(select(AIProjectFile).where(AIProjectFile.storage_owner_id == user.id))).scalars().all():
        np = mv(f.path)
        if np is not None:
            f.storage_owner_id, f.path = heir.id, np
            counts["ai_files"] += 1
    await db.flush()
