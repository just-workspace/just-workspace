"""알림 메일 채널 — 부재 중 누적된 알림을 시스템 메일로 묶어 발송한다.

- 알림 생성 시(service.create_notification) 해당 타입의 메일 항목이 활성이면 email_state 를 pending(인앱 활성)
  또는 pending_any(인앱 비활성)로 표시한다.
- 본 루프가 주기마다(한 워커만, Redis 락) 지연 시간(기본 10분)이 경과한 대기 알림을 사용자별로 모아, 해당 사용자가
  접속해 있지 않고 방해 금지 중이 아니면 한 통으로 발송한다. pending 은 그 시점까지 읽지 않은 것만 발송한다.
- 접속 중이거나 방해 금지 중이면 다음 주기로 연기한다. 보관 기간(24시간)이 경과하도록 발송하지 못한 알림은
  expired 로 종료한다(누적된 알림이 한꺼번에 발송되지 않도록 한다).
- 새 메일 알림(new_mail)은 메일로 발송하지 않는다(service.EMAIL_EXCLUDED_TYPES).

관리자 설정(관리 › 인프라 › 메일 발송 › 알림 메일 = /api/admin/settings/notify-email)
- notifications.email_digest          : 메일 채널 전체 활성 여부(기본 활성. 사용자별 항목의 기본값은 비활성)
- notifications.email_delay_minutes   : 알림 후 발송까지의 대기 시간(분, 기본 10)

발송은 시스템 SMTP(app.admin.settings.get_smtp_config)를 사용한다. SMTP 가 구성되지 않았으면 발송하지 않는다.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import datetime, timedelta, timezone
from email.mime.text import MIMEText
from email.utils import formatdate, make_msgid

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import Notification, NotificationPref, User

logger = logging.getLogger(__name__)

POLL_INTERVAL = 300  # 초
DEFAULT_DELAY_MIN = 10
KEEP_HOURS = 24
MAX_ITEMS_PER_MAIL = 20
# 한 주기에 사용자 1명당 조회하는 대기 행 상한. 초과분은 다음 주기에 별도 메일로 발송한다.
PER_USER_LIMIT = 200
# 한 주기에 처리하는 사용자 수 상한(대기 행이 있는 사용자만 집계)
USER_LIMIT = 5000
DELAY_MIN_MINUTES = 1
DELAY_MAX_MINUTES = 24 * 60

KEY_ENABLED = "notifications.email_digest"
KEY_DELAY = "notifications.email_delay_minutes"

PENDING_STATES = ("pending", "pending_any")


async def config(db: AsyncSession) -> tuple[bool, timedelta]:
    from app.setup import config_store

    enabled = await config_store.get_bool(db, KEY_ENABLED, True)
    raw = await config_store.get(db, KEY_DELAY)
    try:
        minutes = int(raw) if raw is not None else DEFAULT_DELAY_MIN
    except ValueError:
        minutes = DEFAULT_DELAY_MIN
    minutes = min(max(minutes, DELAY_MIN_MINUTES), DELAY_MAX_MINUTES)
    return enabled, timedelta(minutes=minutes)


async def _is_away(user_id: str) -> bool:
    """접속해 있지 않고 방해 금지 중이 아니면 True(발송 가능)."""
    try:
        from app.realtime.events import is_connected
        if await is_connected(user_id):
            return False
    except Exception:  # noqa: BLE001 — 판정할 수 없으면 다음 주기로 연기한다
        return False
    try:
        from app.notifications.dnd import push_allowed
        if not await push_allowed(user_id):
            return False
    except Exception:  # noqa: BLE001
        pass
    return True


def _absolute(link: str | None) -> str:
    from app.config import get_settings

    base = (getattr(get_settings(), "app_url", "") or "").rstrip("/")
    if not link:
        return base + "/"
    if link.startswith("http://") or link.startswith("https://"):
        return link
    return base + (link if link.startswith("/") else "/" + link)


def build_message(user: User, items: list[Notification], from_addr: str) -> MIMEText:
    """사용자 1명의 알림 묶음 메일."""
    from app.config import get_settings

    domain = getattr(get_settings(), "domain", "") or "workspace"
    shown = items[:MAX_ITEMS_PER_MAIL]
    lines = [f"{user.display_name or user.username} 님, 부재 중 읽지 않은 알림이 {len(items)}건 있습니다.", ""]
    for n in shown:
        when = n.created_at.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if n.created_at else ""
        who = f" — {n.actor_name}" if n.actor_name else ""
        lines.append(f"• {n.title}{who}")
        if n.body:
            lines.append(f"  {n.body[:300]}")
        lines.append(f"  {when}  {_absolute(n.action_url or n.link)}")
        lines.append("")
    if len(items) > len(shown):
        lines.append(f"외 {len(items) - len(shown)}건은 알림 화면에서 확인하십시오: {_absolute('/')}")
        lines.append("")
    lines.append("알림 설정에서 '이메일' 항목을 활성화한 알림만 발송됩니다. 설정 › 알림에서 변경할 수 있습니다.")
    msg = MIMEText("\n".join(lines), "plain", "utf-8")
    first = shown[0].title if shown else "알림"
    subject = f"[{domain}] {first}" if len(items) == 1 else f"[{domain}] 읽지 않은 알림 {len(items)}건"
    msg["Subject"] = subject[:200]
    if from_addr:
        msg["From"] = from_addr
    msg["To"] = user.email or ""
    msg["Date"] = formatdate(localtime=False, usegmt=True)
    from_dom = (from_addr or "").rpartition("@")[2].strip(" >") or domain
    msg["Message-ID"] = make_msgid(domain=from_dom)
    # RFC 3834 — 자동 응답기가 이 메일에 회신하지 않도록 한다
    msg["Auto-Submitted"] = "auto-generated"
    return msg


async def _send_default(msg: MIMEText) -> None:
    from app.admin.settings import get_smtp_config, send_system_email
    from app.db.session import async_session

    async with async_session() as db:
        cfg = await get_smtp_config(db)
    if not cfg.from_addr:
        raise RuntimeError("시스템 메일 발신 주소(smtp.from)가 설정되지 않았습니다")
    if not msg.get("From"):
        msg["From"] = cfg.from_addr
    await asyncio.to_thread(send_system_email, cfg, msg)


async def _from_addr(db: AsyncSession) -> str:
    """발신 주소. SMTP 서버나 발신 주소가 구성되지 않았으면 빈 문자열."""
    from app.admin.settings import get_smtp_config

    try:
        cfg = await get_smtp_config(db)
    except Exception:  # noqa: BLE001
        return ""
    return (cfg.from_addr or "") if cfg.host else ""


async def _set_state(db: AsyncSession, ids: list[str], state: str) -> None:
    if not ids:
        return
    await db.execute(
        update(Notification)
        .where(Notification.id.in_(ids), Notification.email_state.in_(PENDING_STATES))
        .values(email_state=state)
    )


async def run_once(db: AsyncSession, now: datetime | None = None, send=None, is_away=None) -> int:
    """대기 알림을 처리하고 발송한 메일 수를 반환한다. send·is_away 는 시험용 주입."""
    now = now or datetime.now(timezone.utc)
    send = send or _send_default
    is_away = is_away or _is_away

    enabled, delay = await config(db)

    # 보관 기간이 경과한 대기 알림은 종료한다(비활성 상태에서 누적된 것 포함)
    await db.execute(
        update(Notification)
        .where(Notification.email_state.in_(PENDING_STATES),
               Notification.created_at < now - timedelta(hours=KEEP_HOURS))
        .values(email_state="expired")
        .execution_options(synchronize_session="fetch")
    )
    await db.commit()
    if not enabled:
        return 0

    due = (Notification.email_state.in_(PENDING_STATES), Notification.created_at <= now - delay)
    # 사용자 단위로 조회한다. 전체 대기 행을 상한까지만 조회하면 연기된 사용자의 행이 상한을 점유하여
    # 다른 사용자의 알림이 보관 기간 안에 처리되지 못한다.
    user_ids = list((await db.execute(
        select(Notification.user_id).where(*due).distinct().limit(USER_LIMIT)
    )).scalars().all())

    from_addr = await _from_addr(db) if user_ids else ""
    if user_ids and not from_addr:
        logger.debug("[notify-mail] 시스템 메일이 구성되지 않아 발송하지 않습니다")
        return 0
    mails = 0
    for user_id in user_ids:
        items = list((await db.execute(
            select(Notification)
            .where(Notification.user_id == user_id, *due)
            .order_by(Notification.created_at)
            .limit(PER_USER_LIMIT)
        )).scalars().all())
        if not items:
            continue
        user = await db.get(User, user_id)
        if user is None or not user.is_active or not (user.email or "").strip():
            await _set_state(db, [n.id for n in items], "skipped")
            await db.commit()
            continue
        # 이미 확인한 알림(pending 상태에서 읽음)은 발송하지 않는다
        seen = [n.id for n in items if n.email_state == "pending" and n.is_read]
        todo = [n for n in items if n.id not in set(seen)]
        # 발송 직전 설정을 재확인한다 — 대기 중 사용자가 메일 항목을 비활성화했을 수 있다
        prefs = {
            p.type: bool(p.email) for p in (await db.execute(
                select(NotificationPref).where(NotificationPref.user_id == user_id)
            )).scalars().all()
        }
        from app.notifications.service import EMAIL_DEFAULT, EMAIL_EXCLUDED_TYPES
        off = [n.id for n in todo if n.type in EMAIL_EXCLUDED_TYPES or not prefs.get(n.type, EMAIL_DEFAULT)]
        todo = [n for n in todo if n.id not in set(off)]
        await _set_state(db, seen + off, "skipped")
        await db.commit()
        if not todo:
            continue
        if not await is_away(user_id):
            continue  # 접속 중·방해 금지 — 다음 주기에 재확인한다
        try:
            await send(build_message(user, todo, from_addr))
        except Exception as e:  # noqa: BLE001 — 보관 기간 안에서 다음 주기에 재시도
            logger.warning("[notify-mail] %s 발송 실패: %s", user_id, e)
            continue
        await _set_state(db, [n.id for n in todo], "sent")
        await db.commit()
        mails += 1
    return mails


async def run_email_digest() -> None:
    from app.db.session import async_session
    from app.jobs.lock import try_acquire

    await asyncio.sleep(40)  # 기동 안정화
    while True:
        try:
            if await try_acquire("notifications:email", ttl=POLL_INTERVAL - 10):
                async with async_session() as db:
                    n = await run_once(db)
                    if n:
                        logger.info("[notify-mail] 알림 메일 %d통 발송", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("[notify-mail] 루프 오류: %s", e)
        await asyncio.sleep(POLL_INTERVAL)
