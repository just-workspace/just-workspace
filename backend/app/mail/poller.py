"""메일 인박스 폴러 — 새 INBOX 메일 감지 → 받은 메일 필터 적용·새 메일 알림·AI 소비자용 이벤트 발행.

- 대상: 활성 사용자의 외부 메일 계정(mail_accounts)과, 내장 메일서버가 활성인 경우 활성 사용자의 내장 사서함
  (마스터 인증, router._builtin_account). 정지된 사용자, 메일 모듈을 사용할 수 없는 사용자는 제외한다.
- 새 메일에 받은 메일 필터(app/mail/filters.py)를 먼저 적용한다. 다른 폴더로 이동한 메일은 알리지 않는다.

- 8워커 중 매 주기 1개만 폴링(Redis 락).
- 계정별 마지막 UID는 DB(mail_accounts.last_seen_uid)에 저장한다. 첫 폴은 baseline만 기록하고 이벤트 미발행(과거메일 폭주 방지).
  이전에는 Redis 에만 저장했다(`mail:lastuid:<계정>`). DB 에 값이 없을 때 1회 조회하여 이관한다.
  내장 사서함은 DB 행이 없어 Redis 에만 저장한다. 값이 소실되면 기준을 재설정하며 그 사이의 메일은 알리지 않는다.
- 새 메일 → Redis pub 채널 `mail:new` 로 발행. AI 처리는 별도 소비자(플러그인)가 구독.
  (코어는 "감지 → 이벤트"까지만 = 확장 유연. 소비 예: 플러그인이 LLM 으로 분류/요약.)

소비자 예시:
    redis = await get_redis()
    ps = redis.pubsub(); await ps.subscribe("mail:new")
    async for msg in ps.listen(): ... json.loads(msg["data"]) ...
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import uuid

from sqlalchemy import select, update

from app.chat.redis_client import get_redis
from app.db.models import MailAccount, User
from app.db.session import async_session
from app.mail import archive, filters, imap_client

logger = logging.getLogger(__name__)

POLL_INTERVAL = int(os.getenv("MAIL_POLL_INTERVAL", "120"))  # 초
# 계정 동시 폴링 수(내장 사서함을 포함하므로 사용자 수만큼 계정이 증가한다)
POLL_CONCURRENCY = max(1, int(os.getenv("MAIL_POLL_CONCURRENCY", "5")))
EVENT_CHANNEL = "mail:new"
_LOCK_KEY = "mail:poll:lock"
# 한 주기에 이 수를 초과하여 도착하면 "새 메일 n통" 한 건으로 묶는다(알림 폭주 방지)
NOTIFY_EACH_MAX = 3
# 직전 조회에 실패한 계정 — 동일 경고를 주기마다 반복하지 않는다(워커별)
_failing: set[str] = set()


def _is_builtin(account) -> bool:
    return str(getattr(account, "id", "") or "").startswith("builtin-")


def _lastuid_key(account_id: str) -> str:
    """이전 저장 위치(Redis). 조회는 DB 에 값이 없을 때 1회뿐이다."""
    return f"mail:lastuid:{account_id}"


async def _load_last_seen(redis, account: MailAccount) -> int | None:
    """마지막으로 확인한 UID. None = 기준 미설정, 0 = 빈 받은편지함으로 기준 설정."""
    if _is_builtin(account):
        raw = await redis.get(_lastuid_key(account.id))
        if isinstance(raw, (bytes, bytearray)):
            raw = raw.decode()
        try:
            return int(raw) if raw else None
        except ValueError:
            return None
    current = getattr(account, "last_seen_uid", None)
    if current is not None:
        return int(current)
    # DB 에 값 없음. 이전 저장 위치에 값이 있으면 이관한다(업데이트 직후 1회).
    try:
        raw = await redis.get(_lastuid_key(account.id))
    except Exception as e:  # noqa: BLE001
        logger.warning("[mailpoll] %s 예전 위치를 읽지 못했습니다: %s", account.email, e)
        return None
    if isinstance(raw, (bytes, bytearray)):
        raw = raw.decode()
    try:
        legacy = int(raw) if raw else 0
    except ValueError:
        legacy = 0
    if legacy:
        await _save_last_seen(redis, account, legacy, mirror=False)
    return legacy or None


async def _save_last_seen(redis, account: MailAccount, uid: int, *, mirror: bool = True) -> None:
    if _is_builtin(account):
        await redis.set(_lastuid_key(account.id), str(uid))
        return
    async with async_session() as db:
        await db.execute(
            update(MailAccount)
            .where(MailAccount.id == account.id)
            # 계정 설정 수정이 아니므로 수정 시각은 유지한다.
            .values(last_seen_uid=uid, updated_at=MailAccount.updated_at)
        )
        await db.commit()
    account.last_seen_uid = uid
    if not mirror:
        return
    # 이전 저장 위치에도 동일 값을 기록한다(조회하지 않는 사본). 업데이트 실패로 이전 버전으로 롤백되면
    # 해당 버전은 이 키만 조회한다. 오래된 값이 남아 있으면 그 사이의 메일을 새 메일로 재알림한다.
    try:
        await redis.set(_lastuid_key(account.id), str(uid))
    except Exception:  # noqa: BLE001
        pass


def _sender_label(m: dict) -> str:
    f = (m.get("from_") or [None])[0] or {}
    if isinstance(f, dict):
        return (f.get("name") or f.get("email") or "").strip()
    return str(f)


async def _notify_new_mail(account: MailAccount, new: list[tuple[int, dict]]) -> None:
    """읽지 않은 새 메일을 인앱 알림(new_mail)으로 생성한다. 실시간 전달·웹푸시는 알림 서비스가 사용자 설정에 따라 처리한다.

    실패해도 폴링은 계속한다(알림 오류로 새 메일 감지가 중단되어서는 안 된다).
    """
    unread = [(u, m) for u, m in new if m.get("is_unread", True)]
    if not unread or not account.user_id:
        return
    from urllib.parse import quote

    from app.notifications.service import create_notification

    base = f"/mail?account={quote(str(account.id), safe='')}&mailbox=INBOX"
    try:
        async with async_session() as db:
            if len(unread) > NOTIFY_EACH_MAX:
                await create_notification(
                    db, account.user_id, "new_mail", f"새 메일 {len(unread)}통",
                    f"{account.email} 받은편지함", link=base,
                )
                return
            for uid, m in unread:
                sender = _sender_label(m)
                await create_notification(
                    db, account.user_id, "new_mail",
                    f"새 메일: {(m.get('subject') or '(제목 없음)')[:200]}",
                    sender[:200] or account.email,
                    link=f"{base}&open={uid}",
                    actor_name=sender[:255] or None,
                )
    except Exception:
        logger.warning("[mailpoll] 새 메일 알림 실패(%s)", account.email, exc_info=True)


async def _apply_filters(account: MailAccount, new: list[tuple[int, dict]]) -> dict[int, str]:
    """새 메일에 받은 메일 필터를 적용한다. {받은편지함 UID: 이동한 폴더} 반환.

    실패해도 폴링은 계속한다(이동하지 못한 메일은 받은편지함에 남고 통상대로 알린다).
    """
    if not account.user_id:
        return {}
    try:
        async with async_session() as db:
            rules = await filters.active_rules(db, account.user_id, account.id)
    except Exception:
        logger.warning("[mailpoll] 필터 규칙 조회 실패(%s)", account.email, exc_info=True)
        return {}
    if not rules:
        return {}
    folders: set[str] | None = None
    moved: dict[int, str] = {}
    for uid, m in new:
        rule = filters.first_match(rules, m)
        if rule is None or rule.target_folder == "INBOX":
            continue
        if not _is_builtin(account) and not rule.account_id:
            # 계정을 지정하지 않은 규칙의 대상 폴더는 대개 내장 사서함의 폴더이다. 외부 계정에 동일 폴더가 없으면
            # 이동하지 않는다(메일은 받은편지함에 남는다).
            if folders is None:
                try:
                    folders = {str(mb.get("id") or "") for mb in await imap_client.list_mailboxes(account)}
                except Exception:
                    folders = set()
            if rule.target_folder not in folders:
                continue
        try:
            ok = await imap_client.move_message(account, "INBOX", str(uid), rule.target_folder)
        except Exception:
            ok = False
        if ok:
            moved[uid] = rule.target_folder
            logger.info("[mailpoll] 필터 '%s' → %s (%s uid=%s)", rule.name, rule.target_folder, account.email, uid)
        else:
            logger.warning("[mailpoll] 필터 이동 실패 '%s' → %s (%s uid=%s)",
                           rule.name, rule.target_folder, account.email, uid)
    return moved


async def _poll_account(redis, account: MailAccount) -> None:
    # POP3 계정은 서버측 UID/푸시 개념이 없어 폴러 대상 제외(열 때 on-demand 조회).
    if getattr(account, "protocol", "imap") == "pop3":
        return
    try:
        messages, _total = await imap_client.fetch_messages(account, "INBOX", page=0, limit=30)
    except Exception as e:
        logger.log(logging.DEBUG if account.id in _failing else logging.WARNING,
                   "[mailpoll] %s INBOX fetch 실패: %s", account.email, e)
        _failing.add(account.id)
        return
    _failing.discard(account.id)

    last_seen = await _load_last_seen(redis, account)

    uids: list[tuple[int, dict]] = []
    for m in messages:
        try:
            uids.append((int(m["id"]), m))
        except (ValueError, TypeError, KeyError):
            continue
    if not uids:
        if last_seen is None:
            # 빈 받은편지함도 기준을 기록한다. 기록하지 않으면 최초 도착 메일이 기준으로만 사용되고 알림이 누락된다
            await _save_last_seen(redis, account, 0)
        return
    max_uid = max(u for u, _ in uids)

    # 첫 폴: baseline만 기록(과거 메일을 새 메일로 오인해 폭주하는 것 방지)
    if last_seen is None:
        await _save_last_seen(redis, account, max_uid)
        logger.info("[mailpoll] %s baseline uid=%s", account.email, max_uid)
        return

    new = sorted(((u, m) for u, m in uids if u > last_seen), key=lambda x: x[0])
    if not new:
        return
    for uid, m in new:
        # 아카이브가 활성화된 계정이면 원본을 저장한다(필터로 이동하기 전, 받은편지함 UID 기준). 실패 시 무시한다.
        # 백업으로 인해 새 메일 감지가 중단되어서는 안 된다.
        await archive.archive_message(
            account, str(uid), m.get("subject"), m.get("received_at"), "INBOX"
        )

    moved = await _apply_filters(account, new)

    for uid, m in new:
        evt = {
            "account_id": account.id,
            "user_id": account.user_id,
            "email": account.email,
            "uid": str(uid),
            # 필터로 이동한 메일은 mailbox 가 대상 폴더이고 uid 는 받은편지함 기준의 이전 값이다
            "mailbox": moved.get(uid, "INBOX"),
            "moved": uid in moved,
            "from": m.get("from_") or [],
            "subject": m.get("subject"),
            "received_at": m.get("received_at"),
            "is_unread": m.get("is_unread", True),
        }
        await redis.publish(EVENT_CHANNEL, json.dumps(evt, ensure_ascii=False))
        logger.info("[mailpoll] NEW %s uid=%s subj=%r", account.email, uid, (m.get("subject") or "")[:60])

    await _notify_new_mail(account, [(u, m) for u, m in new if u not in moved])
    await _save_last_seen(redis, account, max_uid)


async def _poll_targets() -> list[MailAccount]:
    """이번 주기의 폴링 대상 — 활성 사용자의 외부 계정과, 내장 메일서버가 활성이면 활성 사용자의 내장 사서함."""
    from app.config import get_settings
    from app.mail.router import _builtin_account, _builtin_enabled
    from app.modules.registry import check_module_access

    s = get_settings()
    async with async_session() as db:
        accounts = list((await db.execute(
            select(MailAccount)
            .join(User, User.id == MailAccount.user_id)
            .where(User.is_active == True)  # noqa: E712
        )).scalars().all())
        try:
            builtin_on = await _builtin_enabled(db)
        except Exception:
            logger.warning("[mailpoll] 내장 메일서버 설정 조회 실패", exc_info=True)
            builtin_on = False
        # 마스터 인증 정보가 없으면 내장 사서함에 접속할 수 없다
        builtin_on = builtin_on and bool(s.dovecot_master_user and s.dovecot_master_password)
        cond = [User.is_active == True]  # noqa: E712
        if not builtin_on:
            cond.append(User.id.in_({a.user_id for a in accounts}))
        users = list((await db.execute(select(User).where(*cond))).scalars().all())
        # 웹 메일 엔드포인트와 동일한 기준으로 메일 모듈을 사용할 수 없는 사용자를 제외한다
        allowed: list[User] = []
        for u in users:
            try:
                await check_module_access(db, "mail", u)
            except Exception:
                continue
            allowed.append(u)

    ids = {u.id for u in allowed}
    targets = [a for a in accounts if a.user_id in ids]
    if builtin_on:
        targets += [acc for u in allowed if (acc := _builtin_account(u, True)) is not None]
    return targets


async def _poll_once() -> None:
    accounts = await _poll_targets()
    if not accounts:
        return
    redis = await get_redis()
    sem = asyncio.Semaphore(POLL_CONCURRENCY)

    async def _one(acc: MailAccount) -> None:
        async with sem:
            try:
                await _poll_account(redis, acc)
            except Exception:
                logger.exception("[mailpoll] account %s poll error", getattr(acc, "email", "?"))

    await asyncio.gather(*(_one(a) for a in accounts))


def _lock_ttl() -> int:
    return max(30, POLL_INTERVAL - 5)


async def _keep_lock(redis, token: str, ttl: int) -> None:
    """주기가 락 TTL 보다 길어질 때 다른 워커가 동일 계정을 동시에 폴링하지 않도록 락을 연장한다.

    락이 먼저 만료되면 새 메일 알림과 mail:new 이벤트가 중복된다. 값이 자신의 토큰일 때만 연장한다.
    """
    interval = max(1, ttl // 3)
    while True:
        await asyncio.sleep(interval)
        try:
            cur = await redis.get(_LOCK_KEY)
            if isinstance(cur, (bytes, bytearray)):
                cur = cur.decode()
            if cur != token:
                return
            await redis.expire(_LOCK_KEY, ttl)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 — 연장 실패로 폴링을 중단하지 않는다
            logger.warning("[mailpoll] 락 연장 실패", exc_info=True)


async def _poll_cycle(redis) -> bool:
    """락을 획득하면 한 주기를 수행하고 True 를 반환한다. 수행하는 동안 락을 연장한다."""
    token = uuid.uuid4().hex
    ttl = _lock_ttl()
    if not await redis.set(_LOCK_KEY, token, nx=True, ex=ttl):
        return False
    keeper = asyncio.create_task(_keep_lock(redis, token, ttl))
    try:
        await _poll_once()
    finally:
        keeper.cancel()
        await asyncio.gather(keeper, return_exceptions=True)
    return True


async def run_poller() -> None:
    """매 주기 Redis 락을 획득한 워커 1개만 폴링한다."""
    await asyncio.sleep(15)  # 기동 안정화 대기
    while True:
        try:
            redis = await get_redis()
            await _poll_cycle(redis)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("[mailpoll] cycle error")
        await asyncio.sleep(POLL_INTERVAL)
