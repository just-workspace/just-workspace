"""캘린더 초대의 본인 판정 — 외부 인증 계정의 주소로 다른 사용자의 초대를 열람·응답하지 못한다."""

from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import select

import app.main  # noqa: F401 — 모든 모델 등록
from app.calendar import service
from app.db.models import CalendarDB, CalendarEventAttendee, CalendarEventDB, User

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from app.notifications import service as ns

    async def _no_deliver(*a, **kw):
        return None
    monkeypatch.setattr(ns, "_deliver", _no_deliver)


async def _seed_invite(db):
    db.add(User(id="org", username="org", email="org@x.io", password_hash="x"))
    db.add(User(id="victim", username="victim", email="victim@x.io", password_hash="x"))
    # LDAP 계정이 디렉터리 mail 을 피해자 주소로 바꿨다
    db.add(User(id="ldap", username="ldap", email="victim@x.io", password_hash="x", auth_source="ldap"))
    db.add(CalendarDB(id="cal-org", user_id="org", name="c"))
    now = datetime.now(UTC)
    db.add(CalendarEventDB(id="ev1", calendar_id="cal-org", title="비밀 회의",
                           start=now + timedelta(days=1), end=now + timedelta(days=1, hours=1)))
    db.add(CalendarEventAttendee(event_id="ev1", email="victim@x.io", user_id=None))
    await db.commit()


async def test_external_account_cannot_claim_invite_by_email(db_session):
    db = db_session
    await _seed_invite(db)
    ldap = await db.get(User, "ldap")
    victim = await db.get(User, "victim")
    assert await service._invited_event_ids(db, ldap) == []
    assert not await service._is_attendee(db, ldap, "ev1")
    assert await service.rsvp(db, ldap, "ev1", "accepted") is None
    row = (await db.execute(select(CalendarEventAttendee))).scalar_one()
    assert row.user_id is None and row.response == "needs-action"
    # 로컬 계정(진짜 주인)은 그대로 된다
    assert await service._invited_event_ids(db, victim) == ["ev1"]
    assert await service.rsvp(db, victim, "ev1", "accepted") is not None
    row = (await db.execute(select(CalendarEventAttendee))).scalar_one()
    assert row.user_id == "victim"


async def test_set_attendees_binds_unique_active_account_any_source(db_session):
    """초대 시점에 주소가 정확히 하나 일치하는 활성 계정은 인증 출처와 무관하게 묶는다(LDAP 계정도 초대를 받는다).
    같은 주소의 활성 계정이 둘 이상이면 묶지 않는다."""
    db = db_session
    db.add(User(id="org", username="org", email="org@x.io", password_hash="x"))
    db.add(User(id="ldap", username="ldap", email="target@x.io", password_hash="x", auth_source="ldap"))
    db.add(User(id="d1", username="d1", email="dup@x.io", password_hash="x"))
    db.add(User(id="d2", username="d2", email="DUP@x.io", password_hash="x", auth_source="ldap"))
    db.add(User(id="gone", username="gone", email="old@x.io", password_hash="x", is_active=False))
    db.add(CalendarDB(id="cal-org", user_id="org", name="c"))
    now = datetime.now(UTC)
    ev = CalendarEventDB(id="ev2", calendar_id="cal-org", title="t", start=now, end=now + timedelta(hours=1))
    db.add(ev)
    await db.commit()
    new_ids = await service._set_attendees(
        db, ev, [{"email": "target@x.io"}, {"email": "dup@x.io"}, {"email": "old@x.io"}],
        actor_id="org", notify=False,
    )
    await db.commit()
    rows = {r.email: r for r in (await db.execute(
        select(CalendarEventAttendee).where(CalendarEventAttendee.event_id == "ev2"))).scalars().all()}
    assert rows["target@x.io"].user_id == "ldap"
    assert rows["dup@x.io"].user_id is None
    assert rows["old@x.io"].user_id is None
    assert new_ids == ["ldap"]
    # 묶인 외부 인증 계정은 user_id 로 본인 판정 — 초대 목록·열람·응답이 된다
    ldap = await db.get(User, "ldap")
    assert await service._is_attendee(db, ldap, "ev2")
    assert "ev2" in await service._invited_event_ids(db, ldap)
