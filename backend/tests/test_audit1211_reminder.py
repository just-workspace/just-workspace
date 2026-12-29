"""일정 리마인더 — 한 일정의 실패가 같은 주기의 다른 리마인더를 중단시키지 않는다(2026-12-11 감사 #56)."""

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError
from sqlalchemy import select

import app.main  # noqa: F401 — 모든 모델 등록
from app.calendar import reminder
from app.calendar.schemas import EventCreate, EventUpdate
from app.db.models import CalendarDB, CalendarEventDB, Notification, User

UTC = timezone.utc


@pytest.fixture(autouse=True)
def _quiet(monkeypatch):
    from app.notifications import service as ns

    async def _no_deliver(*a, **kw):
        return None
    monkeypatch.setattr(ns, "_deliver", _no_deliver)


def test_event_title_length_validated():
    with pytest.raises(ValidationError):
        EventCreate(calendar_id="c", title="x" * 256, start="2026-01-01T00:00:00Z", end="2026-01-01T01:00:00Z")
    with pytest.raises(ValidationError):
        EventUpdate(title="x" * 256)
    assert EventCreate(calendar_id="c", title="x" * 255, start="2026-01-01T00:00:00Z",
                       end="2026-01-01T01:00:00Z").title == "x" * 255


async def test_long_title_reminder_does_not_block_others(db_session):
    db = db_session
    db.add(User(id="u1", username="u1", email="u1@x.io", password_hash="x"))
    db.add(CalendarDB(id="cal1", user_id="u1", name="c"))
    soon = datetime.now(UTC) + timedelta(minutes=5)
    db.add(CalendarEventDB(id="a-long", calendar_id="cal1", title="가" * 255, start=soon,
                           end=soon + timedelta(hours=1), reminder_minutes=10))
    db.add(CalendarEventDB(id="b-next", calendar_id="cal1", title="다음 일정", start=soon,
                           end=soon + timedelta(hours=1), reminder_minutes=10))
    await db.commit()
    sent = await reminder.check_and_send_reminders(db)
    assert sent == 2
    titles = [n.title for n in (await db.execute(select(Notification))).scalars().all()]
    assert len(titles) == 2 and all(len(t) <= 255 for t in titles)
    for eid in ("a-long", "b-next"):
        ev = await db.get(CalendarEventDB, eid)
        await db.refresh(ev)
        assert ev.reminder_sent is True
    # 다음 주기에 중복 발송하지 않는다
    assert await reminder.check_and_send_reminders(db) == 0


async def test_reminder_failure_rolls_back_and_continues(db_session, monkeypatch):
    db = db_session
    db.add(User(id="u1", username="u1", email="u1@x.io", password_hash="x"))
    db.add(CalendarDB(id="cal1", user_id="u1", name="c"))
    soon = datetime.now(UTC) + timedelta(minutes=5)
    for eid in ("e1", "e2", "e3"):
        db.add(CalendarEventDB(id=eid, calendar_id="cal1", title=eid, start=soon,
                               end=soon + timedelta(hours=1), reminder_minutes=10))
    await db.commit()
    real = reminder.create_notification
    calls = {"n": 0}

    async def flaky(db, **kw):
        calls["n"] += 1
        if calls["n"] == 1:
            # 커밋 실패 재현 — 세션이 롤백 대기 상태가 된다
            db.add(Notification(id="dup", user_id="u1", type="system", title="t"))
            db.add(Notification(id="dup", user_id="u1", type="system", title="t"))
            await db.commit()
        return await real(db=db, **kw)
    monkeypatch.setattr(reminder, "create_notification", flaky)
    sent = await reminder.check_and_send_reminders(db)
    assert sent == 2


async def test_reminder_failure_keeps_previous_event_flag(db_session, monkeypatch):
    """실패 직전 일정의 발송 표시가 롤백으로 사라지지 않는다(다음 주기 중복 발송 방지)."""
    db = db_session
    db.add(User(id="u1", username="u1", email="u1@x.io", password_hash="x"))
    db.add(CalendarDB(id="cal1", user_id="u1", name="c"))
    soon = datetime.now(UTC) + timedelta(minutes=5)
    for eid in ("f1", "f2", "f3"):
        db.add(CalendarEventDB(id=eid, calendar_id="cal1", title=eid, start=soon,
                               end=soon + timedelta(hours=1), reminder_minutes=10))
    await db.commit()
    real = reminder.create_notification
    calls = {"n": 0}
    notified: list[str] = []

    async def flaky(db, **kw):
        calls["n"] += 1
        if calls["n"] == 2:
            raise RuntimeError("발송 실패")
        notified.append(kw["link"].split("event=")[1])
        return await real(db=db, **kw)
    monkeypatch.setattr(reminder, "create_notification", flaky)
    assert await reminder.check_and_send_reminders(db) == 2
    for eid in ("f1", "f2", "f3"):
        ev = await db.get(CalendarEventDB, eid)
        await db.refresh(ev)
        assert ev.reminder_sent is (eid in notified)
    # 다음 주기에는 실패했던 일정 하나만 다시 발송된다
    monkeypatch.setattr(reminder, "create_notification", real)
    assert await reminder.check_and_send_reminders(db) == 1
