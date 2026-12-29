"""회의 DB 저장소 — 예약 회의·초대 대상·참석 응답·상태.

Redis 메타(store.py)는 "지금 열려 있는 방"의 빠른 조회용 상태(참가 신청·녹화)를 보관하고, 본 모듈은
회의 자체를 장기 보존한다. Redis 메타가 소멸했으면(24시간 TTL) 본 모듈의 행으로 복원한다.

상태 흐름: scheduled → live(참가자 입장, 웹훅) → ended(방 종료, 웹훅·종료 버튼)
          scheduled → cancelled(시작 전에 호스트가 삭제)
목록에 표시하는 상태는 LiveKit 방의 존재 여부와 예약 시간대를 함께 확인하여 결정한다(effective_status).
"""

from __future__ import annotations

import logging
from datetime import datetime, timedelta, timezone

from sqlalchemy import and_, delete, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import MeetingDB, MeetingInvitee, MeetingInviteMailLog, User

logger = logging.getLogger(__name__)

ACTIVE = ("scheduled", "live")
RESPONSES = ("pending", "accepted", "declined", "tentative")
DEFAULT_DURATION = 60
PAST_DAYS = 30          # 목록에 포함하는 지난 회의 범위
PAST_LIMIT = 50

# 테스트에서 SQLite 세션 팩토리로 교체한다. None 이면 앱 세션을 사용한다.
_session_factory = None


def session():
    if _session_factory is not None:
        return _session_factory()
    from app.db.session import async_session
    return async_session()


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    # SQLite 는 시간대를 보존하지 않는다 — 저장은 항상 UTC 이므로 UTC 로 지정한다
    if dt is not None and dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt


def window(row: MeetingDB) -> tuple[datetime, datetime]:
    """회의 시간대(시작, 끝). 예약 없이 즉시 생성한 방은 생성 시각부터."""
    start = _aware(row.scheduled_at) or _aware(row.created_at) or _now()
    return start, start + timedelta(minutes=row.duration_minutes or DEFAULT_DURATION)


def effective_status(row: MeetingDB, live: bool, now: datetime | None = None) -> str:
    """목록에 표시할 상태 — live | scheduled | ended | cancelled."""
    if row.status == "cancelled":
        return "cancelled"
    if live:
        return "live"
    if row.status == "ended":
        return "ended"
    now = now or _now()
    _, end = window(row)
    return "ended" if now > end else "scheduled"


async def find_active(db: AsyncSession, room_name: str) -> MeetingDB | None:
    """해당 방 이름으로 아직 종료되지 않은 가장 최근 회의."""
    return (await db.execute(
        select(MeetingDB)
        .where(MeetingDB.room_name == room_name, MeetingDB.status.in_(ACTIVE))
        .order_by(MeetingDB.created_at.desc())
        .limit(1)
    )).scalars().first()


async def find_latest_closed(db: AsyncSession, room_name: str, host_user_id: str) -> MeetingDB | None:
    """해당 방 이름으로 이 호스트가 개설한, 목록에 아직 남아 있는 가장 최근의 지난(종료·취소) 회의."""
    return (await db.execute(
        select(MeetingDB)
        .where(MeetingDB.room_name == room_name, MeetingDB.host_user_id == host_user_id,
               MeetingDB.status.not_in(ACTIVE), MeetingDB.deleted_at.is_(None))
        .order_by(MeetingDB.created_at.desc())
        .limit(1)
    )).scalars().first()


async def find_by_token(db: AsyncSession, token: str) -> MeetingDB | None:
    return (await db.execute(
        select(MeetingDB).where(MeetingDB.share_token == token)
    )).scalars().first()


async def get_invitees(db: AsyncSession, meeting_id: str) -> list[MeetingInvitee]:
    return list((await db.execute(
        select(MeetingInvitee)
        .where(MeetingInvitee.meeting_id == meeting_id)
        .order_by(MeetingInvitee.created_at)
    )).scalars().all())


def _own_email(user) -> str:
    """초대 주소와 비교 가능한 이 계정의 주소(소문자) — 본인이 변경할 수 없는 주소만. 없으면 "".

    로컬 계정의 주소는 가입 시 시스템이 지정한다. LDAP 등 외부 인증 계정은 로그인할 때마다 디렉터리의
    mail 속성으로 덮어쓰는데(auth/router._try_ldap_login), 디렉터리에서 해당 값을 직접 변경할 수 있는 사용자가
    타인에게 발송된 초대 주소와 일치시켜 대기실·비밀번호 없이 입장할 수 있다 — 이러한 계정은 주소로 매칭하지 않는다
    (계정을 지정한 초대나 초대 링크로 입장한다).
    """
    email = (getattr(user, "email", None) or "").strip().lower()
    if not email:
        return ""
    from app.auth.router import is_local_account
    return email if is_local_account(user) else ""


def _is_me(inv: MeetingInvitee, user) -> bool:
    if inv.user_id and inv.user_id == str(user.id):
        return True
    email = _own_email(user)
    return bool(email and inv.email and inv.email.lower() == email)


async def my_invite(db: AsyncSession, meeting_id: str, user) -> MeetingInvitee | None:
    for inv in await get_invitees(db, meeting_id):
        if _is_me(inv, user):
            return inv
    return None


async def can_view(db: AsyncSession, row: MeetingDB, user) -> bool:
    """회의 상세를 열람할 수 있는 사용자 — 호스트 또는 초대 대상."""
    if row.host_user_id == str(user.id):
        return True
    return await my_invite(db, row.id, user) is not None


async def _resolve_invitees(db: AsyncSession, existing: list[MeetingInvitee], items) -> list[dict]:
    """InviteeItem 목록 → 새로 추가할 초대 대상(중복·기존 대상 제외). DB 는 변경하지 않는다.

    내부 대상은 user_id 로 매칭하고(username 만 전달되면 조회한다) 주소는 계정 주소(users.email)를 사용한다 — 요청에
    함께 전달된 email 은 무시한다. 계정을 찾지 못한 내부 항목은 외부 주소 초대로 처리한다(발송 상한에 포함된다).

    각 원소: {"user_id", "email", "name", "mail_to", "cal_username"}
      mail_to      — 초대 메일 수신 주소. 계정이면 계정 주소, 아니면 검증된 단일 주소.
      cal_username — 캘린더 일정을 생성할 계정 username(계정이 확인된 내부 초대만).
    """
    have_users = {i.user_id for i in existing if i.user_id}
    have_emails = {(i.email or "").lower() for i in existing if i.email}
    out: list[dict] = []
    for it in items:
        uid = None
        email = (it.email or "").strip() or None
        name = it.display_name or it.username or email or ""
        cal_username = None
        if it.type == "internal":
            u = None
            if it.user_id:
                u = await db.get(User, it.user_id)
            if u is None and it.username:
                u = (await db.execute(select(User).where(User.username == it.username))).scalars().first()
            if u is not None:
                uid = u.id
                email = (u.email or "").strip() or None
                name = it.display_name or u.display_name or u.username
                cal_username = u.username or None
        if uid and uid in have_users:
            continue
        if not uid and (not email or email.lower() in have_emails):
            continue
        # 디렉터리에 메일 주소가 없는 계정의 자리표시 주소(app/auth/router.py)로는 발송하지 않는다
        mail_to = None if (uid and email and email.lower().endswith(("@ldap.local", ".idp.local"))) else email
        out.append({"user_id": uid, "email": email, "name": name, "mail_to": mail_to, "cal_username": cal_username})
        if uid:
            have_users.add(uid)
        if email:
            have_emails.add(email.lower())
    return out


async def external_invite_addresses(db: AsyncSession, meeting_id: str | None, items, exclude_ids=None) -> list[str]:
    """이 요청으로 새로 초대될, 계정으로 지정되지 않은 주소(소문자, 중복 제거) — 발송 상한 사전 판정용.

    exclude_ids 는 같은 요청에서 삭제할 초대 행 id 이다. 이 행은 이미 초대된 대상으로 보지 않는다 — 삭제하고 같은
    주소를 다시 추가하는 요청이 상한 판정을 우회하지 못하도록 한다.
    """
    existing = await get_invitees(db, meeting_id) if meeting_id else []
    if exclude_ids:
        drop = set(exclude_ids)
        existing = [inv for inv in existing if inv.id not in drop]
    return list(dict.fromkeys(
        r["mail_to"].lower() for r in await _resolve_invitees(db, existing, items)
        if r["user_id"] is None and r["mail_to"]
    ))


async def add_invitees(db: AsyncSession, meeting_id: str, items, host_user_id: str | None = None) -> list[MeetingInvitee]:
    """InviteeItem 목록을 초대 행으로 변환한다(_resolve_invitees 규칙). 이미 존재하는 대상은 생략한다.
    새로 추가된 행만 반환한다(커밋은 호출자가 수행).

    계정으로 지정되지 않은 주소의 초대는 발송 기록(MeetingInviteMailLog)을 같은 트랜잭션에 남긴다 — 초대 행을 삭제해도
    하루 발송 상한이 회복되지 않는다. host_user_id 가 없으면 기록하지 않는다.
    """
    existing = await get_invitees(db, meeting_id)
    added: list[MeetingInvitee] = []
    for r in await _resolve_invitees(db, existing, items):
        inv = MeetingInvitee(meeting_id=meeting_id, user_id=r["user_id"], email=r["email"],
                             display_name=(r["name"] or "")[:255])
        # 초대 메일은 실제로 추가된 대상에게만, 서버가 정한 주소로 발송한다
        inv._mail_to = r["mail_to"]
        inv._cal_username = r["cal_username"]
        db.add(inv)
        added.append(inv)
        if host_user_id and r["user_id"] is None and r["mail_to"]:
            db.add(MeetingInviteMailLog(user_id=str(host_user_id), email=r["mail_to"].lower()[:255]))
    await db.flush()
    return added


def invite_recipients(added: list[MeetingInvitee]) -> list[tuple[str | None, str | None]]:
    """add_invitees 가 반환한 새 초대 행 → (초대 메일 수신 주소, 캘린더 일정 username) 목록."""
    return [(getattr(inv, "_mail_to", None), getattr(inv, "_cal_username", None)) for inv in added]


async def count_recent_external_invites(db: AsyncSession, host_user_id: str, since: datetime) -> int:
    """이 사용자가 since 이후 계정으로 지정하지 않은 주소에 보낸 초대 메일 수 — 하루 발송 상한 판정용.
    초대 행이 아니라 발송 기록으로 집계한다. 판정 기간의 두 배보다 오래된 기록은 이때 삭제한다."""
    await db.execute(delete(MeetingInviteMailLog).where(
        MeetingInviteMailLog.user_id == str(host_user_id),
        MeetingInviteMailLog.sent_at < since - (_now() - since),
    ))
    return int((await db.execute(
        select(func.count(MeetingInviteMailLog.id)).where(
            MeetingInviteMailLog.user_id == str(host_user_id),
            MeetingInviteMailLog.sent_at >= since,
        )
    )).scalar_one() or 0)


def invitee_dict(inv: MeetingInvitee) -> dict:
    return {
        "id": inv.id,
        "user_id": inv.user_id,
        "email": inv.email,
        "display_name": inv.display_name,
        "response": inv.response or "pending",
        "responded_at": _aware(inv.responded_at).isoformat() if inv.responded_at else None,
    }


async def list_visible(db: AsyncSession, user, now: datetime | None = None) -> list[MeetingDB]:
    """본인이 호스트이거나 초대받은 회의 — 종료되지 않은 것 전부 + 최근 30일 이내에 종료된 것."""
    now = now or _now()
    # 이메일이 없는 계정은 이메일 조건을 제외한다. 과거에는 "\x00" 을 대신 넣었으나 PostgreSQL 은 NUL 문자를
    # 허용하지 않아 목록 전체가 500 이 됐다(이메일 없는 계정의 회의 목록).
    # 주소 매칭 기준은 _is_me 와 동일하다(로컬 계정의 주소만, 대소문자 무시) — 목록에는 표시되나 입장이 불가한 상황 방지.
    email = _own_email(user)
    conds = [MeetingInvitee.user_id == str(user.id)]
    if email:
        conds.append(and_(MeetingInvitee.email.is_not(None), func.lower(MeetingInvitee.email) == email))
    invited_ids = select(MeetingInvitee.meeting_id).where(or_(*conds))
    rows = (await db.execute(
        select(MeetingDB)
        .where(
            or_(MeetingDB.host_user_id == str(user.id), MeetingDB.id.in_(invited_ids)),
            MeetingDB.status != "cancelled",
            MeetingDB.deleted_at.is_(None),
            MeetingDB.created_at >= now - timedelta(days=365),
        )
        .order_by(MeetingDB.created_at.desc())
        .limit(500)
    )).scalars().all()
    cutoff = now - timedelta(days=PAST_DAYS)
    out, past = [], 0
    for r in rows:
        if effective_status(r, False, now) == "ended":
            if (_aware(r.ended_at) or window(r)[1]) < cutoff:
                continue
            past += 1
            if past > PAST_LIMIT:
                continue
        out.append(r)
    return out


def meta_kwargs(row: MeetingDB) -> dict:
    """Redis RoomMeta 복원 시 사용하는 값."""
    return dict(
        name=row.room_name,
        host_user_id=row.host_user_id,
        host_username="",
        host_display_name=row.host_display_name or "",
        share_token=row.share_token,
        password_hash=row.password_hash,
        scheduled_at=_aware(row.scheduled_at).isoformat() if row.scheduled_at else None,
        duration_minutes=row.duration_minutes,
        waiting_room=bool(row.waiting_room) if row.waiting_room is not None else True,
        meeting_id=row.id,
        max_participants=row.max_participants or 10,
        chat_channel_id=getattr(row, "chat_channel_id", None),
    )


async def load_for_restore(name: str | None = None, token: str | None = None) -> dict | None:
    """Redis 에 메타가 없을 때 DB 에서 조회하여 RoomMeta 인자로 변환한다. 종료됐거나 취소된 회의는 복원하지 않는다."""
    async with session() as db:
        row = await find_active(db, name) if name else await find_by_token(db, token or "")
        if row is None or row.status not in ACTIVE:
            return None
        host = await db.get(User, row.host_user_id)
        kw = meta_kwargs(row)
        if host is not None:
            kw["host_username"] = host.username
        return kw


async def on_room_event(event: str, room_name: str) -> None:
    """LiveKit 웹훅 → 회의 상태. 채널 통화(chan-)는 여기로 전달되지 않는다.

    room_finished 는 입장자 없이 5분이 지나 방이 닫힌 경우에도 수신된다(예약만 된 회의).
    따라서 입장 이력이 있을 때(started_at)만 ended 로 변경한다.
    """
    async with session() as db:
        row = (await db.execute(
            select(MeetingDB)
            .where(MeetingDB.room_name == room_name, MeetingDB.status.in_(("scheduled", "live", "ended")))
            .order_by(MeetingDB.created_at.desc())
            .limit(1)
        )).scalars().first()
        if row is None:
            return
        now = _now()
        if event == "participant_joined":
            if row.status != "live":
                row.status = "live"
                row.ended_at = None
            if row.started_at is None:
                row.started_at = now
        elif event == "room_finished":
            if row.status == "live" or (row.started_at is not None and row.status == "scheduled"):
                row.status = "ended"
                row.ended_at = now
        else:
            return
        await db.commit()
