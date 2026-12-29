"""CalDAV/CardDAV 결함 재발 방지(2026-12-11 감사).

- 일정·연락처의 삭제·이동에도 getctag 가 변경된다(컬렉션 변경 카운터 ctag_seq, #52)
- 36자를 초과하는 리소스 이름(원본 UID 파일명)도 저장·조회·삭제된다(dav_name, #53)
"""

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import app.main  # noqa: F401 — 모든 모델 등록
from app.calendar import service as cal_service
from app.contacts import service as contact_service
from app.dav import service as dav_svc
from app.dav.router import DavApp
from app.db.models import AddressBookDB, CalendarDB, CalendarEventDB, ContactDB, User

UTC = timezone.utc
GOOGLE_NAME = "7kukuqrfedlm2f9t0vvmks5qjp_20261201T010000Z@google.com"
EXCHANGE_NAME = "040000008200E00074C5B7101A82E00800000000D0A1B2C3D4E5F6A7B8C9D0E1F2A3B4C5"


def _ics(uid: str, title: str = "외부 일정") -> str:
    return (
        "BEGIN:VCALENDAR\r\nVERSION:2.0\r\nPRODID:-//test//EN\r\nBEGIN:VEVENT\r\n"
        f"UID:{uid}\r\nDTSTAMP:20261201T000000Z\r\nDTSTART:20261210T010000Z\r\n"
        f"DTEND:20261210T020000Z\r\nSUMMARY:{title}\r\nEND:VEVENT\r\nEND:VCALENDAR\r\n"
    )


def _vcf(name: str) -> str:
    return f"BEGIN:VCARD\r\nVERSION:3.0\r\nFN:{name}\r\nN:{name};;;;\r\nEND:VCARD\r\n"


class Req:
    def __init__(self, body: str | bytes = b"", headers: dict | None = None):
        self._body = body.encode() if isinstance(body, str) else body
        self.headers = headers or {}

    async def body(self):
        return self._body


async def _seed(db):
    db.add(User(id="owner", username="owner", email="owner@x.io", password_hash="x"))
    await db.commit()
    db.add(CalendarDB(id="cal-a", user_id="owner", name="A"))
    db.add(CalendarDB(id="cal-b", user_id="owner", name="B"))
    db.add(AddressBookDB(id="ab-1", user_id="owner", name="연락처"))
    db.add(AddressBookDB(id="ab-2", user_id="owner", name="회사"))
    await db.commit()
    return await db.get(User, "owner")


async def _event(db, eid, cal="cal-a", minutes=0):
    t = datetime(2026, 12, 10, 1, tzinfo=UTC)
    ev = CalendarEventDB(id=eid, calendar_id=cal, title=eid, start=t, end=t + timedelta(hours=1),
                         updated_at=t + timedelta(minutes=minutes))
    db.add(ev)
    await db.commit()
    return ev


# ── #52 ctag ──

async def test_ctag_changes_when_non_latest_event_deleted(db_session):
    db = db_session
    await _seed(db)
    await _event(db, "old", minutes=0)
    await _event(db, "new", minutes=10)
    before = await dav_svc.calendar_ctag(db, "cal-a")
    assert await cal_service.delete_event(db, "owner", "old")
    assert await dav_svc.calendar_ctag(db, "cal-a") != before


async def test_ctag_changes_on_move_for_both_calendars(db_session):
    db = db_session
    await _seed(db)
    await _event(db, "e1", minutes=0)
    await _event(db, "e2", minutes=10)
    a0, b0 = await dav_svc.calendar_ctag(db, "cal-a"), await dav_svc.calendar_ctag(db, "cal-b")
    assert await cal_service.update_event(db, "owner", "e1", {"calendar_id": "cal-b"})
    assert await dav_svc.calendar_ctag(db, "cal-a") != a0
    assert await dav_svc.calendar_ctag(db, "cal-b") != b0


async def test_ctag_stable_without_changes_and_legacy_value_when_untouched(db_session):
    db = db_session
    await _seed(db)
    db.add(CalendarDB(id="cal-legacy", user_id="owner", name="L", ctag_seq=0))
    await db.commit()
    assert await dav_svc.calendar_ctag(db, "cal-legacy") == "empty"     # 예전 값 그대로(재동기화 없음)
    await _event(db, "x")
    c1 = await dav_svc.calendar_ctag(db, "cal-a")
    assert await dav_svc.calendar_ctag(db, "cal-a") == c1


async def test_addressbook_ctag_changes_on_delete_and_move(db_session):
    db = db_session
    await _seed(db)
    t = datetime(2026, 12, 1, tzinfo=UTC)
    db.add(ContactDB(id="c-old", address_book_id="ab-1", full_name="옛", updated_at=t))
    db.add(ContactDB(id="c-new", address_book_id="ab-1", full_name="새", updated_at=t + timedelta(hours=1)))
    db.add(ContactDB(id="c-mv", address_book_id="ab-1", full_name="이동", updated_at=t))
    await db.commit()
    before = await dav_svc.addressbook_ctag(db, "ab-1")
    assert await contact_service.delete_contact(db, "owner", "c-old")
    after_del = await dav_svc.addressbook_ctag(db, "ab-1")
    assert after_del != before
    assert await contact_service.update_contact(db, "owner", "c-mv", {"address_book_id": "ab-2"})
    assert await dav_svc.addressbook_ctag(db, "ab-1") != after_del


# ── #53 긴 리소스 이름 ──

@pytest.mark.parametrize("name", [GOOGLE_NAME, EXCHANGE_NAME])
async def test_long_event_resource_name_roundtrip(db_session, name):
    db = db_session
    owner = await _seed(db)
    app = DavApp()
    route = {"type": "event", "username": "owner", "col": "cal-a", "rid": name}
    resp = await app._put(Req(_ics(name)), route, owner, db, "/dav")
    assert resp.status_code == 201
    assert resp.headers["location"].endswith(f"{name}.ics")
    ev = await dav_svc.find_event_by_name(db, "cal-a", name)
    assert ev is not None and len(ev.id) == 36 and ev.dav_name == name

    # 같은 이름 PUT 은 갱신(204), 새 행을 만들지 않는다
    resp = await app._put(Req(_ics(name, "바뀐 제목")), route, owner, db, "/dav")
    assert resp.status_code == 204
    got = await app._get(route, owner, db)
    assert got.status_code == 200 and "바뀐 제목" in got.body.decode()

    # PROPFIND 목록 href 는 클라이언트가 고른 이름
    pf = await app._propfind(Req(b"", {"depth": "1"}), {"type": "calendar", "username": "owner", "col": "cal-a"},
                             owner, db, "/dav")
    assert f"{name}.ics" in pf.body.decode()

    # multiget — 퍼센트 인코딩된 href 도 찾는다
    href = "/dav/calendars/owner/cal-a/" + name.replace("@", "%40") + ".ics"
    body = ('<?xml version="1.0"?><C:calendar-multiget xmlns:D="DAV:" xmlns:C="urn:ietf:params:xml:ns:caldav">'
            f'<D:prop><D:getetag/><C:calendar-data/></D:prop><D:href>{href}</D:href></C:calendar-multiget>')
    rep = await app._report(Req(body), {"type": "calendar", "username": "owner", "col": "cal-a"}, owner, db, "/dav")
    assert rep.status_code == 207 and "바뀐 제목" in rep.body.decode()

    # DELETE
    assert (await app._delete(route, owner, db)).status_code == 204
    assert await dav_svc.find_event_by_name(db, "cal-a", name) is None


async def test_short_name_still_used_as_id(db_session):
    db = db_session
    owner = await _seed(db)
    route = {"type": "event", "username": "owner", "col": "cal-a", "rid": "a1b2c3"}
    resp = await DavApp()._put(Req(_ics("uid-1")), route, owner, db, "/dav")
    assert resp.status_code == 201
    ev = await db.get(CalendarEventDB, "a1b2c3")
    assert ev is not None and ev.dav_name is None


async def test_too_long_name_rejected(db_session):
    db = db_session
    owner = await _seed(db)
    route = {"type": "event", "username": "owner", "col": "cal-a", "rid": "x" * 300}
    resp = await DavApp()._put(Req(_ics("u")), route, owner, db, "/dav")
    assert resp.status_code == 414


async def test_long_name_isolated_per_calendar_and_cleared_on_move(db_session):
    db = db_session
    owner = await _seed(db)
    app = DavApp()
    for cal in ("cal-a", "cal-b"):
        route = {"type": "event", "username": "owner", "col": cal, "rid": GOOGLE_NAME}
        assert (await app._put(Req(_ics(GOOGLE_NAME)), route, owner, db, "/dav")).status_code == 201
    a = await dav_svc.find_event_by_name(db, "cal-a", GOOGLE_NAME)
    b = await dav_svc.find_event_by_name(db, "cal-b", GOOGLE_NAME)
    assert a.id != b.id
    # 웹에서 A 의 일정을 C 로 옮기면 이름을 비운다(이동 대상의 같은 이름과 충돌 방지)
    db.add(CalendarDB(id="cal-c", user_id="owner", name="C"))
    await db.commit()
    assert await cal_service.update_event(db, "owner", a.id, {"calendar_id": "cal-c"})
    moved = await db.get(CalendarEventDB, a.id)
    await db.refresh(moved)
    assert moved.calendar_id == "cal-c" and moved.dav_name is None


async def test_long_contact_resource_name_roundtrip(db_session):
    db = db_session
    owner = await _seed(db)
    app = DavApp()
    name = "contact-" + "9f" * 30
    route = {"type": "contact", "username": "owner", "col": "ab-1", "rid": name}
    resp = await app._put(Req(_vcf("홍길동")), route, owner, db, "/dav")
    assert resp.status_code == 201 and resp.headers["location"].endswith(f"{name}.vcf")
    c = await dav_svc.find_contact_by_name(db, "ab-1", name)
    assert c is not None and c.dav_name == name and len(c.id) == 36
    got = await app._get(route, owner, db)
    assert got.status_code == 200 and "홍길동" in got.body.decode()
    assert (await app._delete(route, owner, db)).status_code == 204
    assert await dav_svc.find_contact_by_name(db, "ab-1", name) is None


# ── ctag 카운터는 커밋 직전 한 번만, 롤백하면 버린다 ──

async def _seq(db, cid):
    from sqlalchemy import select
    return (await db.execute(select(CalendarDB.ctag_seq).where(CalendarDB.id == cid))).scalar_one() or 0


async def test_ctag_bumped_once_per_commit_and_not_on_rollback(db_session):
    db = db_session
    await _seed(db)
    base_a = await _seq(db, "cal-a")
    t = datetime(2026, 12, 10, 1, tzinfo=UTC)
    # 여러 번 flush 해도 커밋 한 번에 1만 오른다
    for i in range(3):
        db.add(CalendarEventDB(id=f"m{i}", calendar_id="cal-a", title="m", start=t, end=t + timedelta(hours=1)))
        await db.flush()
    await db.commit()
    assert await _seq(db, "cal-a") == base_a + 1
    # 롤백한 변경은 카운터를 올리지 않고, 다음 커밋에도 끌려가지 않는다
    db.add(CalendarEventDB(id="rb", calendar_id="cal-b", title="r", start=t, end=t + timedelta(hours=1)))
    await db.flush()
    base_b = await _seq(db, "cal-b")
    await db.rollback()
    db.add(User(id="other", username="other", email="o@x.io", password_hash="x"))
    await db.commit()
    assert await _seq(db, "cal-b") == base_b


# ── multiget href 는 경로를 나눈 뒤 마지막 세그먼트만 디코딩 ──

def test_href_names_split_before_unquote():
    from app.dav.router import _href_names
    names = _href_names([
        "/dav/calendars/davis/cal-1/abc.ics",                 # '/dav' 로 시작하는 사용자명
        "/dav/calendars/u/cal-1/a%2Fb.ics",                   # 이름 안의 인코딩된 '/'
        "/dav/calendars/u/cal-1/x%40google.com.ics",
        "https://h.example/dav/addressbooks/u/ab/c%20d.vcf",
        "/dav/calendars/u/cal-1/",                            # 리소스가 아님
        "/dav/calendars/u/cal-1/.ics",
    ])
    assert names == ["abc", "a/b", "x@google.com", "c d"]
