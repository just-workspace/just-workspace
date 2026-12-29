"""회의 초대 메일 — HTML·ICS 이스케이프, 초대 수 상한·외부 초대 하루 상한, 중복 발송 차단(2026-12-11 감사 #49)."""

from email import message_from_bytes

import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app.auth.schemas import ProfileUpdateRequest
from app.db.models import SystemSetting
from app.meetings import invite
from app.meetings import router as mr
from app.meetings.schemas import MAX_INVITEES_PER_REQUEST, InviteeItem, RoomCreate, RoomUpdate
from tests.test_meetings_store_db import _tomorrow, _u, env  # noqa: F401


EVIL_NAME = '<a href="//evil.example/login">비밀번호 재설정</a>'


def test_ics_escapes_text_and_organizer_param():
    from datetime import datetime, timedelta, timezone
    now = datetime.now(timezone.utc)
    ics = invite.generate_ics(
        summary="주간; 회의, 1차", description="줄1\n줄2", location="https://x/j/1",
        start=now, end=now + timedelta(hours=1),
        organizer_name='악당\r\nATTENDEE:mailto:victim@x"', organizer_email="a@x",
    )
    lines = ics.split("\r\n")
    assert "SUMMARY:주간\\; 회의\\, 1차" in lines
    assert "DESCRIPTION:줄1\\n줄2" in lines
    org = next(l for l in lines if l.startswith("ORGANIZER"))
    assert org.startswith('ORGANIZER;CN="악당') and org.endswith('victim@x\'":mailto:a@x')
    # 주입한 속성이 별도 줄로 생기지 않는다
    assert not any(l.startswith("ATTENDEE") for l in lines)


async def test_invite_email_html_is_escaped(monkeypatch):
    from datetime import datetime, timezone
    sent = []

    class Cfg:
        from_addr = "noreply@x"

    async def _cfg(_db):
        return Cfg()

    import app.admin.settings as adm
    monkeypatch.setattr(adm, "get_smtp_config", _cfg)
    monkeypatch.setattr(adm, "send_system_email", lambda cfg, msg: sent.append(msg))

    class _S:
        async def __aenter__(self):
            return None

        async def __aexit__(self, *a):
            return False
    import app.db.session as dbs
    monkeypatch.setattr(dbs, "async_session", lambda: _S())

    await invite.send_invite_email(
        to_email="v@ext", meeting_name="<b>굵게</b>", host_name=EVIL_NAME,
        join_url="https://x/meetings/join/t", scheduled_at=datetime.now(timezone.utc),
        duration_minutes=30, ics_content="BEGIN:VCALENDAR", password="<pw>",
    )
    msg = message_from_bytes(sent[0].as_bytes())
    html_part = next(p for p in msg.walk() if p.get_content_type() == "text/html")
    body = html_part.get_payload(decode=True).decode("utf-8")
    assert "<a href=\"//evil.example" not in body
    assert "&lt;a href=&quot;//evil.example/login&quot;&gt;" in body
    assert "<b>굵게</b>" not in body and "&lt;pw&gt;" in body
    assert "\n" not in sent[0]["Subject"]


def test_profile_display_name_rejects_control_chars():
    with pytest.raises(ValidationError):
        ProfileUpdateRequest(display_name="이름\r\nATTENDEE:mailto:x")
    with pytest.raises(ValidationError):
        ProfileUpdateRequest(display_name="x" * 101)
    assert ProfileUpdateRequest(display_name="  홍길동 ").display_name == "홍길동"
    assert ProfileUpdateRequest(display_name=None).display_name is None
    assert ProfileUpdateRequest(display_name="").display_name == ""


def test_invitee_count_capped():
    many = [InviteeItem(type="external", email=f"u{i}@ext") for i in range(MAX_INVITEES_PER_REQUEST + 1)]
    with pytest.raises(ValidationError):
        RoomCreate(name="대량", invitees=many)
    with pytest.raises(ValidationError):
        RoomUpdate(add_invitees=many)


async def test_duplicate_invitees_get_one_mail(env):
    alice = await _u(env, "alice")
    body = RoomCreate(
        name="dup", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
        invitees=[InviteeItem(type="external", email="guest@ext") for _ in range(5)],
    )
    await mr.create_room(body, user=alice, db=env["db"])
    assert env["mails"] == ["guest@ext"]


async def test_external_daily_quota(env):
    db = env["db"]
    db.add(SystemSetting(key=mr.INVITE_EXTERNAL_DAILY_LIMIT_KEY, value="3"))
    await db.commit()
    alice = await _u(env, "alice")
    ok = RoomCreate(name="q1", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                    invitees=[InviteeItem(type="external", email=f"g{i}@ext") for i in range(2)])
    await mr.create_room(ok, user=alice, db=db)
    over = RoomCreate(name="q2", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                      invitees=[InviteeItem(type="external", email=f"h{i}@ext") for i in range(2)])
    with pytest.raises(HTTPException) as e:
        await mr.create_room(over, user=alice, db=db)
    assert e.value.status_code == 429
    assert "q2" not in env["lk"]["created"]          # 상한 초과면 방도 만들지 않는다
    # 내부 초대는 상한과 무관
    internal = RoomCreate(name="q3", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                          invitees=[InviteeItem(type="internal", user_id="bob", username="bob")])
    await mr.create_room(internal, user=alice, db=db)


# ── 외부 초대 상한의 우회 ──

async def _limit(db, n):
    db.add(SystemSetting(key=mr.INVITE_EXTERNAL_DAILY_LIMIT_KEY, value=str(n)))
    await db.commit()


async def test_internal_item_without_account_counts_as_external(env):
    """type=internal 에 계정 없이 email 만 넣어도 외부 초대로 센다."""
    db = env["db"]
    await _limit(db, 1)
    alice = await _u(env, "alice")
    body = RoomCreate(name="i1", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                      invitees=[InviteeItem(type="internal", email="v1@ext"),
                                InviteeItem(type="internal", email="v2@ext")])
    with pytest.raises(HTTPException) as e:
        await mr.create_room(body, user=alice, db=db)
    assert e.value.status_code == 429
    assert env["mails"] == []


async def test_internal_item_mail_goes_to_account_address_only(env):
    """계정을 지정한 내부 초대는 요청의 email 이 아니라 계정 주소로만 보낸다."""
    alice = await _u(env, "alice")
    body = RoomCreate(name="i2", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                      invitees=[InviteeItem(type="internal", user_id="bob", email="victim@ext")])
    await mr.create_room(body, user=alice, db=env["db"])
    assert env["mails"] == ["bob@x"]
    from sqlalchemy import select
    from app.db.models import MeetingInvitee
    inv = (await env["db"].execute(select(MeetingInvitee))).scalars().one()
    assert inv.user_id == "bob" and inv.email == "bob@x"


async def test_remove_and_readd_does_not_reset_quota(env):
    """초대 행을 지웠다 다시 넣어도 발송 기록으로 세므로 상한이 되살아나지 않는다."""
    db = env["db"]
    await _limit(db, 2)
    alice = await _u(env, "alice")
    info = await mr.create_room(
        RoomCreate(name="r1", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                   invitees=[InviteeItem(type="external", email="g1@ext"),
                             InviteeItem(type="external", email="g2@ext")]),
        user=alice, db=db)
    from sqlalchemy import select
    from app.db.models import MeetingInvitee
    ids = [i.id for i in (await db.execute(select(MeetingInvitee))).scalars().all()]
    await mr.update_room("r1", RoomUpdate(remove_invitee_ids=ids), user=alice, db=db)
    with pytest.raises(HTTPException) as e:
        await mr.update_room("r1", RoomUpdate(add_invitees=[InviteeItem(type="external", email="g1@ext")]),
                             user=alice, db=db)
    assert e.value.status_code == 429
    assert sorted(env["mails"]) == ["g1@ext", "g2@ext"]
    assert info.meeting_id


async def test_remove_and_readd_in_same_request_does_not_bypass_quota(env):
    """한 요청에서 같은 주소를 지우고 다시 넣어도 지울 행을 기존 대상으로 보지 않아 상한에 걸린다."""
    db = env["db"]
    await _limit(db, 2)
    alice = await _u(env, "alice")
    await mr.create_room(
        RoomCreate(name="r2", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                   invitees=[InviteeItem(type="external", email="g1@ext"),
                             InviteeItem(type="external", email="g2@ext")]),
        user=alice, db=db)
    from sqlalchemy import select
    from app.db.models import MeetingInvitee
    for _ in range(3):
        ids = [i.id for i in (await db.execute(select(MeetingInvitee))).scalars().all()]
        with pytest.raises(HTTPException) as e:
            await mr.update_room("r2", RoomUpdate(
                remove_invitee_ids=ids,
                add_invitees=[InviteeItem(type="external", email="g1@ext"),
                              InviteeItem(type="external", email="g2@ext")],
            ), user=alice, db=db)
        assert e.value.status_code == 429
    assert sorted(env["mails"]) == ["g1@ext", "g2@ext"]
    # 판정 실패면 지울 행도 그대로 남는다(요청 전체가 거부된다)
    assert len((await db.execute(select(MeetingInvitee))).scalars().all()) == 2


@pytest.mark.parametrize("bad", ["a@x, b@y", "a@x;b@y", "A <a@x>", "a@x\r\nBcc: b@y", "a b@x", "a@b@c"])
def test_invitee_email_must_be_single_address(bad):
    with pytest.raises(ValidationError):
        InviteeItem(type="external", email=bad)
    with pytest.raises(ValidationError):
        InviteeItem(type="internal", email=bad)


def test_invitee_email_accepts_plain_and_type_restricted():
    assert InviteeItem(type="external", email=" guest@ext ").email == "guest@ext"
    assert InviteeItem(type="external", email="o'brien@example.com").email == "o'brien@example.com"
    assert InviteeItem(type="external", email="").email is None
    with pytest.raises(ValidationError):
        InviteeItem(type="bcc", email="a@x")


async def test_directory_account_without_mail_gets_calendar_event_only(env):
    """디렉터리에 메일 주소가 없는 계정의 자리표시 주소로는 발송하지 않는다. 캘린더 일정은 생성한다."""
    from app.db.models import User
    db = env["db"]
    (await db.get(User, "bob")).email = "bob@ldap.local"
    await db.commit()
    body = RoomCreate(name="l1", scheduled_at=_tomorrow().isoformat(), duration_minutes=30,
                      invitees=[InviteeItem(type="internal", user_id="bob", username="bob")])
    await mr.create_room(body, user=await _u(env, "alice"), db=db)
    assert env["mails"] == []
    assert "bob" in [c.get("username") for c in env["cal"]["created"]]
