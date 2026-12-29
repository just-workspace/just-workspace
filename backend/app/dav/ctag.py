"""CalDAV/CardDAV 컬렉션 변경 카운터(ctag_seq).

getctag 를 남은 행의 max(updated_at) 로만 계산하면, 가장 최근에 변경된 행이 아닌 일정·연락처를 삭제하거나
다른 캘린더·주소록으로 이동했을 때 값이 변하지 않는다. 휴대폰(DAVx5·iOS·Thunderbird)은 ctag 가 같으면 동기화를
생략하므로 삭제한 항목이 기기에 계속 남았다.

일정·연락처의 쓰기 경로가 여러 모듈(캘린더·연락처·DAV·구독·가져오기·회의 초대)에 분산되어 있으므로 경로마다
카운터를 증가시키는 대신 ORM 세션 훅에서 일괄 처리한다. before_flush 에서 추가·변경·삭제된
CalendarEventDB·ContactDB 의 소속 컬렉션(이동한 경우 이전 컬렉션 포함)을 수집하고, before_commit 에서
해당 컬렉션의 ctag_seq 를 id 순으로 1 증가시킨다(잠금 보유 시간 단축·잠금 순서 고정). 롤백하면 수집한 값을 버린다.

전제: 일정·연락처는 ORM 객체로만 기록한다. 벌크 delete()/update() 문으로 두 테이블을 변경하는 경로를 추가하면
해당 컬렉션의 ctag_seq 도 직접 증가시킨다(bump_calendars·bump_address_books).
"""

from __future__ import annotations

import logging

from sqlalchemy import event, func, inspect as sa_inspect, update
from sqlalchemy.orm import Session

from app.db.models import AddressBookDB, CalendarDB, CalendarEventDB, ContactDB

logger = logging.getLogger(__name__)

_installed = False


def _old_values(obj, attr: str) -> list:
    try:
        hist = sa_inspect(obj).attrs[attr].history
    except Exception:
        return []
    return [v for v in (hist.deleted or ()) if v]


def collect_changes(session: Session) -> tuple[set[str], set[str]]:
    """이번 flush 에서 변경되는 (캘린더 id 집합, 주소록 id 집합). 이동한 행은 dav_name 을 비운다."""
    cal_ids: set[str] = set()
    book_ids: set[str] = set()
    deleted = set(session.deleted)
    for obj in list(session.new) + list(session.dirty) + list(deleted):
        if isinstance(obj, CalendarEventDB):
            parent_attr, ids = "calendar_id", cal_ids
        elif isinstance(obj, ContactDB):
            parent_attr, ids = "address_book_id", book_ids
        else:
            continue
        if obj in session.dirty and obj not in deleted and not session.is_modified(obj, include_collections=False):
            continue
        cur = getattr(obj, parent_attr, None)
        if cur:
            ids.add(cur)
        old = _old_values(obj, parent_attr)
        if old:
            ids.update(old)
            # 다른 컬렉션으로 이동한 행은 새 컬렉션에서 새 리소스이다 — 이전 이름을 유지하면 그 컬렉션의
            # 같은 이름과 유일 인덱스가 충돌할 수 있다
            if obj not in deleted and getattr(obj, "dav_name", None):
                obj.dav_name = None
    return cal_ids, book_ids


def bump_calendars(conn, ids) -> None:
    ids = [i for i in ids if i]
    if not ids:
        return
    t = CalendarDB.__table__
    conn.execute(update(t).where(t.c.id.in_(ids)).values(ctag_seq=func.coalesce(t.c.ctag_seq, 0) + 1))


def bump_address_books(conn, ids) -> None:
    ids = [i for i in ids if i]
    if not ids:
        return
    t = AddressBookDB.__table__
    conn.execute(update(t).where(t.c.id.in_(ids)).values(ctag_seq=func.coalesce(t.c.ctag_seq, 0) + 1))


_PENDING = "_dav_ctag_pending"


def _pending(session: Session) -> tuple[set[str], set[str]]:
    p = session.info.get(_PENDING)
    if p is None:
        p = (set(), set())
        session.info[_PENDING] = p
    return p


def _before_flush(session: Session, _flush_context, _instances) -> None:
    """변경된 컬렉션 id 를 세션에 수집한다. 카운터 UPDATE 는 커밋 직전에 한 번만 수행한다(_before_commit)."""
    try:
        cal_ids, book_ids = collect_changes(session)
    except Exception:
        logger.exception("ctag 변경 수집 실패")
        return
    if not cal_ids and not book_ids:
        return
    pc, pb = _pending(session)
    pc.update(cal_ids)
    pb.update(book_ids)


def _before_commit(session: Session) -> None:
    """커밋 직전 — 남은 변경을 먼저 flush 한 뒤, 수집한 컬렉션의 ctag_seq 를 id 순으로 일괄 증가시킨다.

    flush 마다 UPDATE 를 실행하면 컬렉션 행 잠금을 트랜잭션 동안 보유하게 되고, 서로 다른 순서로 여러 캘린더를
    변경하는 두 트랜잭션이 교착할 수 있다.
    """
    if session.info.get(_PENDING) is None and not (session.new or session.dirty or session.deleted):
        return
    if session.new or session.dirty or session.deleted:
        session.flush()
    p = session.info.pop(_PENDING, None)
    if not p:
        return
    cal_ids, book_ids = p
    if not cal_ids and not book_ids:
        return
    conn = session.connection()
    bump_calendars(conn, sorted(cal_ids))
    bump_address_books(conn, sorted(book_ids))


def _clear_pending(session: Session, transaction) -> None:
    """최상위 트랜잭션이 종료되면 수집한 값을 비운다(커밋이면 이미 비어 있고, 롤백이면 버린다).
    저장점(begin_nested) 롤백에서는 유지한다 — 바깥 트랜잭션의 변경이 남아 있다."""
    if getattr(transaction, "parent", None) is None:
        session.info.pop(_PENDING, None)


def install() -> None:
    """모든 ORM 세션에 훅을 등록한다(반복 호출해도 한 번만 등록된다)."""
    global _installed
    if _installed:
        return
    if not event.contains(Session, "before_flush", _before_flush):
        event.listen(Session, "before_flush", _before_flush)
    if not event.contains(Session, "before_commit", _before_commit):
        event.listen(Session, "before_commit", _before_commit)
    if not event.contains(Session, "after_transaction_end", _clear_pending):
        event.listen(Session, "after_transaction_end", _clear_pending)
    _installed = True
