"""DAV-specific database queries."""

import hashlib
import json
import uuid
from datetime import datetime
from urllib.parse import quote

from sqlalchemy import and_, or_, select, func
from sqlalchemy.ext.asyncio import AsyncSession

from app.dav import ctag as _ctag
from app.dav.ical_utils import event_to_ical
from app.db.models import (
    CalendarDB, CalendarEventDB,
    AddressBookDB, ContactDB, User,
)

_ctag.install()


# ── Helpers ──

# 직렬화 형식 변경 시 값을 올린다 — ETag·ctag 가 전부 1회 변경되어 휴대폰이 재수신한다.
# RRULE·EXDATE·RECURRENCE-ID·ATTENDEE·VTIMEZONE(캘린더), TITLE·CATEGORIES·PHOTO(연락처) 추가.
# 이 값이 없으면 이미 동기화된 반복 일정은 수정 전까지 휴대폰에서 단일 일정으로 유지된다.
# p5: 종일 DTSTART·DTEND·EXDATE·RECURRENCE-ID·UNTIL 을 가장 가까운 UTC 자정 기준으로 변경(과거 기기 자정 행이 하루 앞당겨 표시되던 문제).
SERIAL_VERSION = "p5"


def compute_etag(row_id: str, updated_at: datetime | None) -> str:
    raw = f"{row_id}:{updated_at.isoformat() if updated_at else ''}:{SERIAL_VERSION}"
    return hashlib.md5(raw.encode()).hexdigest()


def _ctag_value(mx: datetime | None, seq: int | None) -> str:
    """max(updated_at) + 변경 카운터(app/dav/ctag.py). 카운터가 0 이면 기존 값과 동일하다(업데이트 직후 전체 재동기화 방지)."""
    if not seq:
        if mx:
            return hashlib.md5(f"{mx.isoformat()}:{SERIAL_VERSION}".encode()).hexdigest()
        return "empty"
    base = mx.isoformat() if mx else "empty"
    return hashlib.md5(f"{base}:{seq}:{SERIAL_VERSION}".encode()).hexdigest()


async def calendar_ctag(db: AsyncSession, calendar_id: str) -> str:
    result = await db.execute(
        select(func.max(CalendarEventDB.updated_at))
        .where(CalendarEventDB.calendar_id == calendar_id)
    )
    mx = result.scalar()
    seq = (await db.execute(
        select(CalendarDB.ctag_seq).where(CalendarDB.id == calendar_id)
    )).scalar()
    return _ctag_value(mx, seq)


async def addressbook_ctag(db: AsyncSession, book_id: str) -> str:
    result = await db.execute(
        select(func.max(ContactDB.updated_at))
        .where(ContactDB.address_book_id == book_id)
    )
    mx = result.scalar()
    seq = (await db.execute(
        select(AddressBookDB.ctag_seq).where(AddressBookDB.id == book_id)
    )).scalar()
    return _ctag_value(mx, seq)


# ── 리소스 이름(href 파일명) ──
#
# 클라이언트가 PUT 으로 새 리소스를 생성할 때 지정한 이름을 그대로 href 로 반환해야 한다(RFC 4791 5.3.2).
# 이름이 id 컬럼(36자) 이내이면 기존과 같이 id 로 사용하고, 초과하면(원본 UID 를 파일명으로 사용하는 클라이언트 —
# '...@google.com', Exchange 040000008200E000...) 새 UUID 를 id 로 발급하고 이름은 dav_name 에 저장한다.

ID_MAX = 36
DAV_NAME_MAX = 255
# href 에 퍼센트 인코딩 없이 사용할 문자(RFC 3986 pchar 중 하위 구분자·@·:)
_HREF_SAFE = "@:!$&'()*+,;=-._~"


def name_fits_id(name: str) -> bool:
    return 0 < len(name) <= ID_MAX


def href_name(row) -> str:
    """일정·연락처의 href 파일명(확장자 제외, 퍼센트 인코딩)."""
    return quote(getattr(row, "dav_name", None) or row.id, safe=_HREF_SAFE)


def new_resource_ids(name: str) -> tuple[str, str | None]:
    """새 리소스의 (id, dav_name)."""
    if name_fits_id(name):
        return name, None
    return str(uuid.uuid4()), name


async def find_event_by_name(db: AsyncSession, cal_id: str, name: str) -> CalendarEventDB | None:
    """href 이름 → 일정. 이 캘린더의 dav_name 을 우선하고, 없으면 id 로 조회한다(다른 캘린더 소속 여부는 호출자가 검사한다)."""
    if not name:
        return None
    if len(name) <= DAV_NAME_MAX:
        row = (await db.execute(
            select(CalendarEventDB).where(
                CalendarEventDB.calendar_id == cal_id, CalendarEventDB.dav_name == name,
            )
        )).scalars().first()
        if row is not None:
            return row
    if name_fits_id(name):
        return await db.get(CalendarEventDB, name)
    return None


async def get_events_by_names(db: AsyncSession, cal_id: str, names: list[str]) -> list[CalendarEventDB]:
    names = [n for n in names if n]
    if not names:
        return []
    ids = [n for n in names if name_fits_id(n)]
    dav = [n for n in names if len(n) <= DAV_NAME_MAX]
    conds = []
    if ids:
        conds.append(CalendarEventDB.id.in_(ids))
    if dav:
        conds.append(and_(CalendarEventDB.calendar_id == cal_id, CalendarEventDB.dav_name.in_(dav)))
    res = await db.execute(select(CalendarEventDB).where(or_(*conds)))
    return list({r.id: r for r in res.scalars().all()}.values())


async def find_contact_by_name(db: AsyncSession, book_id: str, name: str) -> ContactDB | None:
    if not name:
        return None
    if len(name) <= DAV_NAME_MAX:
        row = (await db.execute(
            select(ContactDB).where(ContactDB.address_book_id == book_id, ContactDB.dav_name == name)
        )).scalars().first()
        if row is not None:
            return row
    if name_fits_id(name):
        return await db.get(ContactDB, name)
    return None


async def get_contacts_by_names(db: AsyncSession, book_id: str, names: list[str]) -> list[ContactDB]:
    names = [n for n in names if n]
    if not names:
        return []
    ids = [n for n in names if name_fits_id(n)]
    dav = [n for n in names if len(n) <= DAV_NAME_MAX]
    conds = []
    if ids:
        conds.append(ContactDB.id.in_(ids))
    if dav:
        conds.append(and_(ContactDB.address_book_id == book_id, ContactDB.dav_name.in_(dav)))
    res = await db.execute(select(ContactDB).where(or_(*conds)))
    return list({r.id: r for r in res.scalars().all()}.values())


# ── User lookup ──

async def get_user_by_username(db: AsyncSession, username: str) -> User | None:
    result = await db.execute(select(User).where(User.username == username))
    return result.scalar_one_or_none()


# ── Calendar queries ──

async def get_user_calendars(db: AsyncSession, user_id: str) -> list[CalendarDB]:
    result = await db.execute(
        select(CalendarDB)
        .where(CalendarDB.user_id == user_id)
        .order_by(CalendarDB.sort_order, CalendarDB.name)
    )
    return list(result.scalars().all())


async def get_calendar(db: AsyncSession, cal_id: str) -> CalendarDB | None:
    return await db.get(CalendarDB, cal_id)


async def get_calendar_events(db: AsyncSession, cal_id: str) -> list[CalendarEventDB]:
    # 회차 단일 수정 행은 마스터 리소스(.ics) 안에 RECURRENCE-ID 로 포함된다 → 별도 리소스로 반환하지 않는다
    result = await db.execute(
        select(CalendarEventDB)
        .where(CalendarEventDB.calendar_id == cal_id, CalendarEventDB.parent_event_id.is_(None))
        .order_by(CalendarEventDB.start)
    )
    return list(result.scalars().all())


async def event_ical_text(db: AsyncSession, ev: CalendarEventDB, cal: CalendarDB | None = None) -> str:
    """마스터 + 참석자 + 회차 예외(EXDATE·RECURRENCE-ID)를 하나의 VCALENDAR 로 구성."""
    from app.calendar.service import ical_items_for
    if cal is None:
        cal = await db.get(CalendarDB, ev.calendar_id)
    items = await ical_items_for(db, [ev], cal)
    it = items[0]
    return event_to_ical(
        ev, it["attendees"], it["overrides"], it["organizer"], it["override_attendees"],
    )


async def get_event(db: AsyncSession, event_id: str) -> CalendarEventDB | None:
    return await db.get(CalendarEventDB, event_id)


async def get_events_by_ids(
    db: AsyncSession, ids: list[str],
) -> list[CalendarEventDB]:
    if not ids:
        return []
    result = await db.execute(
        select(CalendarEventDB).where(CalendarEventDB.id.in_(ids))
    )
    return list(result.scalars().all())


async def upsert_event(
    db: AsyncSession, event_id: str, cal_id: str, data: dict, dav_name: str | None = None,
) -> CalendarEventDB:
    """CalDAV PUT. data 는 ical_to_event_bundle 결과({"master", "overrides"}) 또는
    구 형식(마스터 필드 dict). dav_name 은 새로 생성하는 행에만 사용한다(new_resource_ids)."""
    from app.calendar.service import save_ical_bundle
    bundle = data if "master" in data else {"master": data, "overrides": []}
    return await save_ical_bundle(db, cal_id, bundle, event_id=event_id, dav_name=dav_name)


async def delete_event(db: AsyncSession, event_id: str) -> bool:
    ev = await db.get(CalendarEventDB, event_id)
    if not ev:
        return False
    from app.calendar.service import _delete_rows
    res = await db.execute(
        select(CalendarEventDB).where(CalendarEventDB.parent_event_id == ev.id)
    )
    await _delete_rows(db, list(res.scalars().all()) + [ev])
    await db.commit()
    return True


# ── Address Book queries ──

async def get_user_address_books(db: AsyncSession, user_id: str) -> list[AddressBookDB]:
    result = await db.execute(
        select(AddressBookDB)
        .where(AddressBookDB.user_id == user_id)
        .order_by(AddressBookDB.name)
    )
    return list(result.scalars().all())


async def get_address_book(db: AsyncSession, book_id: str) -> AddressBookDB | None:
    return await db.get(AddressBookDB, book_id)


async def get_book_contacts(db: AsyncSession, book_id: str) -> list[ContactDB]:
    result = await db.execute(
        select(ContactDB)
        .where(ContactDB.address_book_id == book_id)
        .order_by(ContactDB.full_name)
    )
    return list(result.scalars().all())


async def get_contact(db: AsyncSession, contact_id: str) -> ContactDB | None:
    return await db.get(ContactDB, contact_id)


async def get_contacts_by_ids(
    db: AsyncSession, ids: list[str],
) -> list[ContactDB]:
    if not ids:
        return []
    result = await db.execute(
        select(ContactDB).where(ContactDB.id.in_(ids))
    )
    return list(result.scalars().all())


async def upsert_contact(
    db: AsyncSession, contact_id: str, book_id: str, data: dict, dav_name: str | None = None,
) -> ContactDB:
    c = await db.get(ContactDB, contact_id)
    if c:
        if "name" in data:
            c.full_name = data["name"]
        if "first_name" in data:
            c.given_name = data["first_name"]
        if "last_name" in data:
            c.surname = data["last_name"]
        if "organization" in data:
            c.organization = data["organization"]
        if "emails" in data:
            c.emails = json.dumps(data["emails"], ensure_ascii=False) if data["emails"] else None
        if "phones" in data:
            c.phones = json.dumps(data["phones"], ensure_ascii=False) if data["phones"] else None
        if "addresses" in data:
            c.addresses = json.dumps(data["addresses"], ensure_ascii=False) if data["addresses"] else None
        if "notes" in data:
            c.notes = data["notes"]
        if "title" in data:
            c.title = data["title"]
        if "groups" in data:
            c.groups = json.dumps(data["groups"], ensure_ascii=False) if data["groups"] else None
        if data.get("photo"):
            c.photo = data["photo"]
    else:
        c = ContactDB(
            id=contact_id,
            address_book_id=book_id,
            full_name=data.get("name", ""),
            given_name=data.get("first_name"),
            surname=data.get("last_name"),
            organization=data.get("organization"),
            emails=json.dumps(data["emails"], ensure_ascii=False) if data.get("emails") else None,
            phones=json.dumps(data["phones"], ensure_ascii=False) if data.get("phones") else None,
            addresses=json.dumps(data["addresses"], ensure_ascii=False) if data.get("addresses") else None,
            notes=data.get("notes"),
            title=data.get("title"),
            groups=json.dumps(data["groups"], ensure_ascii=False) if data.get("groups") else None,
            photo=data.get("photo"),
            dav_name=dav_name,
        )
        db.add(c)
    await db.commit()
    await db.refresh(c)
    return c


async def delete_contact(db: AsyncSession, contact_id: str) -> bool:
    c = await db.get(ContactDB, contact_id)
    if not c:
        return False
    await db.delete(c)
    await db.commit()
    return True
