"""예약 발송 — 대기열 저장과 백그라운드 발송 루프.

- 워커 8개가 동시에 실행되므로 주기마다 Redis 락(jobs.lock.try_acquire)으로 한 워커만 조회한다.
- 락 만료 후에도 동일 행을 중복 발송하지 않도록 행 단위로 pending → sending 조건부 UPDATE 로
  선점한다(rowcount 가 1 인 워커만 발송한다).
- 발송 중 중단된 행(선점 시각 claimed_at 으로부터 10분 초과)은 다음 주기에 failed 로 전환한다. 이중 발송보다
  "못 보냄" 표시가 적절하다(사용자가 재예약할 수 있다). 판정 기준은 send_at 이 아니다 — send_at 기준이면
  재시도·지연된 행처럼 예약 시각이 오래 지난 행을 다른 워커가 발송 도중에 실패로 전환한다.
- 발송하는 동안 별도 세션으로 claimed_at 을 갱신한다(_HEARTBEAT). failed 로 전환되는 행은 워커가 종료되어
  갱신이 중단된 행뿐이다.
- 최종 상태(sent·pending·failed)는 status == sending 조건부 UPDATE 로 기록한다.
- 첨부는 예약 시점에 storage_root/mail_scheduled/<id>/ 로 이동해 둔다.
"""

from __future__ import annotations

import asyncio
import json
import logging
import shutil
from datetime import datetime, timedelta, timezone
from pathlib import Path

from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import MailScheduledSend, User

logger = logging.getLogger(__name__)

POLL_INTERVAL = 30
_MAX_ATTEMPTS = 3
_STUCK_AFTER = timedelta(minutes=10)
# 발송 중 claimed_at 갱신 주기(초). _STUCK_AFTER 보다 충분히 짧아야 한다.
_HEARTBEAT = 60


def _dir(scheduled_id: str) -> Path:
    return Path(get_settings().storage_root) / "mail_scheduled" / scheduled_id


def remove_files(scheduled_id: str) -> None:
    try:
        shutil.rmtree(_dir(scheduled_id), ignore_errors=True)
    except Exception:
        pass


async def enqueue(
    db: AsyncSession, user: User, account_id: str | None, payload: dict,
    attachments: list[dict] | None, send_at: datetime,
) -> MailScheduledSend:
    row = MailScheduledSend(
        user_id=user.id,
        account_id=account_id,
        subject=(payload.get("subject") or "")[:500],
        payload="{}",
        send_at=send_at,
        status="pending",
    )
    db.add(row)
    await db.flush()
    metas = []
    if attachments:
        d = _dir(row.id)
        d.mkdir(parents=True, exist_ok=True)
        for i, att in enumerate(attachments):
            (d / str(i)).write_bytes(att["data"])
            metas.append({"file": str(i), "name": att.get("name"), "type": att.get("type")})
    row.payload = json.dumps({**payload, "attachments": metas}, ensure_ascii=False)
    await db.commit()
    await db.refresh(row)
    return row


def _load_attachments(scheduled_id: str, metas: list[dict]) -> list[dict]:
    out = []
    d = _dir(scheduled_id)
    for m in metas:
        p = d / m["file"]
        if not p.is_file():
            raise FileNotFoundError(f"예약 첨부가 없습니다: {m.get('name')}")
        out.append({"data": p.read_bytes(), "name": m.get("name"), "type": m.get("type")})
    return out


async def _claim(db: AsyncSession, row_id: str) -> bool:
    res = await db.execute(
        update(MailScheduledSend)
        .where(MailScheduledSend.id == row_id, MailScheduledSend.status == "pending")
        .values(
            status="sending",
            attempts=MailScheduledSend.attempts + 1,
            claimed_at=datetime.now(timezone.utc),
        )
    )
    await db.commit()
    return res.rowcount == 1


async def _heartbeat(row_id: str, interval: float) -> None:
    """발송하는 동안 claimed_at 을 갱신한다. 발송 세션과 별개의 세션을 사용한다(한 세션의 동시 사용 금지)."""
    from app.db.session import async_session

    while True:
        await asyncio.sleep(interval)
        try:
            async with async_session() as hdb:
                await hdb.execute(
                    update(MailScheduledSend)
                    .where(MailScheduledSend.id == row_id, MailScheduledSend.status == "sending")
                    .values(claimed_at=datetime.now(timezone.utc))
                )
                await hdb.commit()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 갱신 실패로 발송을 중단하지 않는다
            logger.warning("예약 메일 %s 선점 시각 갱신 실패", row_id, exc_info=True)


async def _send_with_heartbeat(send, row_id: str, *args) -> None:
    hb = asyncio.create_task(_heartbeat(row_id, _HEARTBEAT))
    try:
        await send(*args)
    finally:
        hb.cancel()
        await asyncio.gather(hb, return_exceptions=True)


async def _finish(db: AsyncSession, row_id: str, **values) -> bool:
    """이 워커가 선점한 상태(sending)일 때만 최종 상태를 기록한다. 다른 경로가 변경한 상태를 덮어쓰지 않는다."""
    res = await db.execute(
        update(MailScheduledSend)
        .where(MailScheduledSend.id == row_id, MailScheduledSend.status == "sending")
        .values(**values)
    )
    await db.commit()
    return res.rowcount == 1


async def _notify_failed(db: AsyncSession, row_id: str) -> None:
    """최종 실패를 발송자에게 알린다 — 예약함을 열지 않으면 발송되지 않은 사실을 알 수 없다. 실패해도 발송은 계속한다."""
    try:
        from app.notifications.service import create_notification

        row = await db.get(MailScheduledSend, row_id, populate_existing=True)
        if row is None or row.status != "failed":
            return
        await create_notification(
            db, row.user_id, "system", f"예약 메일을 발송하지 못했습니다: {(row.subject or '(제목 없음)')[:200]}",
            body=(row.error or "")[:500] or None, link="/mail?scheduled=1",
        )
    except Exception:  # noqa: BLE001
        logger.warning("예약 메일 %s 실패 알림을 남기지 못했습니다", row_id, exc_info=True)
        await db.rollback()


async def send_due(db: AsyncSession, now: datetime | None = None, sender=None) -> int:
    """send_at 이 경과한 pending 을 발송한다. 발송 건수 반환.

    sender: 테스트용 주입(기본은 mail.router.perform_send).
    """
    from fastapi import HTTPException
    from app.mail import router as mail_router

    now = now or datetime.now(timezone.utc)
    send = sender or mail_router.perform_send

    # 발송 중 중단된 행 정리
    cutoff = now - _STUCK_AFTER
    stuck = (
        MailScheduledSend.status == "sending",
        or_(
            MailScheduledSend.claimed_at < cutoff,
            # 선점 시각을 기록하기 전 버전에서 sending 이 된 행만 send_at 으로 판정한다
            and_(MailScheduledSend.claimed_at.is_(None), MailScheduledSend.send_at < cutoff),
        ),
    )
    stuck_ids = (await db.execute(select(MailScheduledSend.id).where(*stuck))).scalars().all()
    if stuck_ids:
        await db.execute(
            update(MailScheduledSend).where(MailScheduledSend.id.in_(stuck_ids), *stuck)
            .values(status="failed", error="발송 중 서버가 재시작돼 확인되지 않았습니다. 다시 예약하십시오.")
        )
    await db.commit()
    for rid in stuck_ids:
        await _notify_failed(db, rid)

    res = await db.execute(
        select(MailScheduledSend.id)
        .where(MailScheduledSend.status == "pending", MailScheduledSend.send_at <= now)
        .order_by(MailScheduledSend.send_at)
        .limit(50)
    )
    ids = [r[0] for r in res.all()]
    sent = 0
    for rid in ids:
        if not await _claim(db, rid):
            continue
        row = await db.get(MailScheduledSend, rid)
        await db.refresh(row)
        attempts = row.attempts or 0
        try:
            payload = json.loads(row.payload)
            user = await db.get(User, row.user_id)
            if user is None or not user.is_active:
                raise RuntimeError("사용자를 찾을 수 없거나 비활성입니다")
            account = await mail_router._get_account(db, user, row.account_id)
            atts = _load_attachments(row.id, payload.pop("attachments", []) or [])
            await _send_with_heartbeat(send, rid, db, user, account, payload, atts)
        except Exception as e:  # noqa: BLE001
            detail = e.detail if isinstance(e, HTTPException) else str(e)
            # 일시 장애(SMTP 연결 등)는 다음 주기에 재시도, 횟수 초과 시 실패
            retry = attempts < _MAX_ATTEMPTS and not isinstance(e, (HTTPException, FileNotFoundError))
            await _finish(db, rid, status="pending" if retry else "failed", error=str(detail)[:1000])
            logger.warning("예약 메일 %s 발송 실패: %s", rid, detail)
            if not retry:
                await _notify_failed(db, rid)
            continue
        done = {"status": "sent", "error": None, "sent_at": datetime.now(timezone.utc)}
        if not await _finish(db, rid, **done):
            # 판정 기준상 발생하지 않아야 하는 경우이다. 발송 사실은 기록한다(실패로 남으면 재예약으로 중복 발송된다).
            logger.warning("예약 메일 %s: 발송 완료 시점에 상태가 sending 이 아니어서 sent 로 정정합니다", rid)
            await db.execute(update(MailScheduledSend).where(MailScheduledSend.id == rid).values(**done))
            await db.commit()
        remove_files(rid)
        sent += 1
    return sent


async def run_scheduled_sender() -> None:
    from app.db.session import async_session
    from app.jobs.lock import try_acquire

    await asyncio.sleep(20)  # 기동 안정화
    while True:
        try:
            if await try_acquire("mail:scheduled", ttl=POLL_INTERVAL - 5):
                async with async_session() as db:
                    n = await send_due(db)
                    if n:
                        logger.info("예약 메일 %d건 발송", n)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("예약 메일 루프 오류: %s", e)
        await asyncio.sleep(POLL_INTERVAL)
