"""메일 구역 결함 수정 시험.

- 메일 폴러: 정지 사용자 제외, 내장 사서함 새 메일 알림, 받은 메일 필터 자동 적용, 주기 락 연장
- 예약 발송: 중단된 행의 판정(claimed_at)과 조건부 최종 상태, 보낸편지함 사본의 Bcc, 수신확인 Original-Message-ID
- 알림 메일 채널, require_module(db 인자 없는 엔드포인트의 그룹 권한)
- 메일 OAuth 콜백의 브라우저·세션 확인, 제출 발신자 검사 설정
"""

import asyncio
import email
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import HTTPException
from sqlalchemy import select

from app.db.models import (
    MailAccount, MailFilterRule, MailScheduledSend, Notification, NotificationPref, SystemSetting, User,
)
from app.mail import poller, scheduled, smtp_client
from app.mail import router as mail_router
from tests.test_mail_threads_filters import _seed_user, mail_env  # noqa: F401 (픽스처 재사용)


def _session_of(db):
    @asynccontextmanager
    async def _s():
        yield db
    return _s


class _Redis:
    def __init__(self):
        self.kv = {}
        self.pub = []

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, **kw):
        self.kv[k] = v
        return True

    async def publish(self, ch, msg):
        self.pub.append((ch, msg))


@pytest.fixture()
def _no_deliver(monkeypatch):
    from app.notifications import service as ns

    async def _nd(*a, **kw):
        return None

    monkeypatch.setattr(ns, "_deliver", _nd)


# ── 1·7. 폴링 대상 ──


@pytest.mark.asyncio
async def test_poll_targets_include_builtin_and_skip_suspended(db_session, monkeypatch):
    active = User(id="u1", username="u1", email="u1@localhost",
                  password_hash="x", display_name="u1")
    gone = User(id="u2", username="u2", email="u2@localhost",
                password_hash="x", display_name="u2", is_active=False)
    db_session.add_all([active, gone])
    db_session.add(MailAccount(id="ext-1", user_id="u1", display_name="ext", email="a@ext.io", imap_host="imap.ext.io",
                               smtp_host="smtp.ext.io", username="a@ext.io", password_encrypted=""))
    db_session.add(MailAccount(id="ext-2", user_id="u2", display_name="ext", email="b@ext.io", imap_host="imap.ext.io",
                               smtp_host="smtp.ext.io", username="b@ext.io", password_encrypted=""))
    db_session.add(SystemSetting(key="feature.builtin_mailserver", value="1"))
    await db_session.commit()
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    monkeypatch.setattr("app.db.session.async_session", _session_of(db_session))
    from app.config import get_settings
    monkeypatch.setattr(get_settings(), "dovecot_master_user", "m", raising=False)
    monkeypatch.setattr(get_settings(), "dovecot_master_password", "p", raising=False)

    targets = await poller._poll_targets()
    ids = sorted(a.id for a in targets)
    # 활성 사용자의 외부 계정 + 내장 사서함만. 정지 사용자(u2)의 외부 계정·사서함은 받지 않는다
    assert ids == ["builtin-u1", "ext-1"]
    from app.mail import access_guard
    assert access_guard.is_builtin(next(a for a in targets if a.id == "builtin-u1"))

    # 내장 메일서버가 꺼져 있으면 외부 계정만
    (await db_session.get(SystemSetting, "feature.builtin_mailserver")).value = "0"
    await db_session.commit()
    assert [a.id for a in await poller._poll_targets()] == ["ext-1"]


@pytest.mark.asyncio
async def test_builtin_new_mail_notifies_after_empty_baseline(db_session, monkeypatch, _no_deliver):
    user = await _seed_user(db_session)
    acc = SimpleNamespace(id=f"builtin-{user.id}", user_id=user.id, email="u1@x.io", protocol="imap")
    msgs: list[dict] = []

    async def fetch_messages(account, mailbox, page=0, limit=30):
        return list(msgs), len(msgs)

    async def archive_message(*a, **kw):
        return None

    monkeypatch.setattr(poller.imap_client, "fetch_messages", fetch_messages)
    monkeypatch.setattr(poller.archive, "archive_message", archive_message)
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    r = _Redis()
    # 빈 받은편지함에서도 기준점을 남긴다 → 처음 도착한 메일도 알린다
    await poller._poll_account(r, acc)
    assert r.kv[poller._lastuid_key(acc.id)] == "0"
    msgs.append({"id": "1", "subject": "첫 메일", "from_": [{"email": "kim@ex.com"}], "is_unread": True})
    await poller._poll_account(r, acc)
    ns = (await db_session.execute(select(Notification).where(Notification.user_id == user.id))).scalars().all()
    assert [n.title for n in ns] == ["새 메일: 첫 메일"]
    assert ns[0].link == f"/mail?account=builtin-{user.id}&mailbox=INBOX&open=1"


# ── 2. 필터 자동 적용 ──


@pytest.mark.asyncio
async def test_poller_applies_filters_and_skips_notify_for_moved(db_session, monkeypatch, _no_deliver):
    user = await _seed_user(db_session)
    db_session.add_all([
        MailFilterRule(user_id=user.id, name="뉴스", field="from", match_type="contains",
                       value="news@", target_folder="뉴스레터", priority=0),
        # 다른 계정 전용 규칙은 이 계정에 적용하지 않는다
        MailFilterRule(user_id=user.id, account_id="other-acc", name="견적", field="subject",
                       match_type="contains", value="견적", target_folder="영업", priority=1),
    ])
    await db_session.commit()
    acc = SimpleNamespace(id="acc-1", user_id=user.id, email="u1@x.io", protocol="imap")
    msgs = [
        {"id": "11", "subject": "주간 소식", "from_": [{"email": "news@corp.io"}], "is_unread": True},
        {"id": "12", "subject": "견적 요청", "from_": [{"email": "kim@ex.com"}], "is_unread": True},
    ]
    moves = []

    async def fetch_messages(account, mailbox, page=0, limit=30):
        return msgs, len(msgs)

    async def move_message(account, mailbox, uid, target):
        moves.append((mailbox, uid, target))
        return True

    async def archive_message(*a, **kw):
        return None

    async def list_mailboxes(account):
        return [{"id": "INBOX"}, {"id": "뉴스레터"}, {"id": "영업"}]

    monkeypatch.setattr(poller.imap_client, "fetch_messages", fetch_messages)
    monkeypatch.setattr(poller.imap_client, "list_mailboxes", list_mailboxes)
    monkeypatch.setattr(poller.imap_client, "move_message", move_message)
    monkeypatch.setattr(poller.archive, "archive_message", archive_message)
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    r = _Redis()
    acc.last_seen_uid = 10                       # 외부 계정의 기준은 DB(mail_accounts.last_seen_uid)
    await poller._poll_account(r, acc)

    assert moves == [("INBOX", "11", "뉴스레터")]
    ns = (await db_session.execute(select(Notification).where(Notification.user_id == user.id))).scalars().all()
    assert [n.title for n in ns] == ["새 메일: 견적 요청"]     # 필터로 옮긴 메일은 알리지 않는다
    import json
    evts = [json.loads(m) for _, m in r.pub]
    assert {e["uid"]: e["mailbox"] for e in evts} == {"11": "뉴스레터", "12": "INBOX"}


@pytest.mark.asyncio
async def test_apply_filters_respects_rule_account(db_session, monkeypatch):
    user = await _seed_user(db_session)
    db_session.add_all([
        MailFilterRule(user_id=user.id, account_id="other-acc", name="A", field="subject",
                       match_type="contains", value="견적", target_folder="영업", priority=0),
        MailFilterRule(user_id=user.id, account_id="acc-1", name="B", field="subject",
                       match_type="contains", value="회의", target_folder="회의", priority=1),
    ])
    await db_session.commit()
    acc = SimpleNamespace(id="acc-1", user_id=user.id, email="u1@x.io", protocol="imap")

    async def _get_account(db, u, account_id=None):
        return acc

    moves = []

    class Client:
        async def fetch_messages(self, account, mailbox, page=0, limit=500, **kw):
            return [{"id": "1", "subject": "견적서"}, {"id": "2", "subject": "회의록"}], 2

        async def move_message(self, account, mailbox, uid, target):
            moves.append((uid, target))
            return True

    monkeypatch.setattr(mail_router, "_get_account", _get_account)
    monkeypatch.setattr(mail_router, "_incoming", lambda a: Client())
    res = await mail_router.apply_filter_rules(account_id="acc-1", mailbox_id="INBOX", user=user, db=db_session)
    assert res == {"ok": True, "moved": 1} and moves == [("2", "회의")]


# ── 3. 예약 발송 멈춘 행 ──


@pytest.mark.asyncio
async def test_scheduled_stuck_uses_claimed_at(db_session, mail_env, monkeypatch):
    user = await _seed_user(db_session)
    now = datetime.now(timezone.utc)
    # 예약 시각은 1시간 전이지만 방금 선점된 행 — 발송 중이므로 실패로 돌리면 안 된다
    fresh = MailScheduledSend(user_id=user.id, payload="{}", send_at=now - timedelta(hours=1),
                              status="sending", claimed_at=now - timedelta(seconds=30))
    # 선점 시각이 오래된 행 — 멈춘 것으로 본다
    old = MailScheduledSend(user_id=user.id, payload="{}", send_at=now - timedelta(hours=1),
                            status="sending", claimed_at=now - timedelta(minutes=30))
    # 선점 시각 기록 전의 옛 행 — send_at 으로 판정
    legacy = MailScheduledSend(user_id=user.id, payload="{}", send_at=now - timedelta(hours=1),
                               status="sending", claimed_at=None)
    db_session.add_all([fresh, old, legacy])
    await db_session.commit()
    await scheduled.send_due(db_session, now=now)
    for r in (fresh, old, legacy):
        await db_session.refresh(r)
    assert fresh.status == "sending"
    assert old.status == "failed" and legacy.status == "failed"
    notes = (await db_session.execute(select(Notification).where(Notification.user_id == user.id))).scalars().all()
    assert len(notes) == 2 and all("예약 메일을 발송하지 못했습니다" in n.title for n in notes)
    await scheduled.send_due(db_session, now=now)                     # 이미 실패로 전환한 행은 다시 알리지 않는다
    assert len((await db_session.execute(select(Notification))).scalars().all()) == 2


@pytest.mark.asyncio
async def test_scheduled_failure_notifies_only_after_the_last_attempt(db_session, mail_env, monkeypatch):
    user = await _seed_user(db_session)
    row = await scheduled.enqueue(db_session, user, None, {"from_name": "u", "to": [{"email": "b@x.io"}], "subject": "견적"},
                                  [], datetime.now(timezone.utc) - timedelta(minutes=1))

    async def boom(*_a):
        raise ConnectionError("smtp down")

    monkeypatch.setattr(mail_router, "perform_send", boom)
    counts = []
    for _ in range(scheduled._MAX_ATTEMPTS + 1):
        await scheduled.send_due(db_session)
        counts.append(len((await db_session.execute(select(Notification))).scalars().all()))
    await db_session.refresh(row)
    assert row.status == "failed" and counts[0] == 0 and counts[-1] == 1
    note = (await db_session.execute(select(Notification))).scalars().one()
    assert note.user_id == user.id and "견적" in note.title and "smtp down" in note.body


@pytest.mark.asyncio
async def test_scheduled_claim_records_time_and_send_sets_sent(db_session, mail_env):
    user = await _seed_user(db_session)
    row = await scheduled.enqueue(db_session, user, None, {"from_name": "u", "to": [{"email": "b@x.io"}]},
                                  [], datetime.now(timezone.utc) - timedelta(hours=2))
    assert await scheduled.send_due(db_session) == 1
    await db_session.refresh(row)
    assert row.status == "sent" and row.claimed_at is not None and row.sent_at is not None


@pytest.mark.asyncio
async def test_scheduled_failure_does_not_override_other_state(db_session, mail_env, monkeypatch):
    """발송 실패 기록은 sending 일 때만 — 그사이 다른 워커가 바꾼 상태를 되살리지 않는다."""
    user = await _seed_user(db_session)
    row = await scheduled.enqueue(db_session, user, None, {"from_name": "u", "to": [{"email": "b@x.io"}]},
                                  [], datetime.now(timezone.utc) - timedelta(minutes=1))
    rid = row.id

    async def boom(db, u, account, payload, atts):
        from sqlalchemy import update
        await db.execute(update(MailScheduledSend).where(MailScheduledSend.id == rid).values(status="failed"))
        await db.commit()
        raise ConnectionError("smtp down")

    monkeypatch.setattr(mail_router, "perform_send", boom)
    await scheduled.send_due(db_session)
    await db_session.refresh(row)
    assert row.status == "failed"          # pending 으로 되살아나 재발송되지 않는다


# ── 4. 보낸편지함 사본 Bcc ──


@pytest.mark.asyncio
async def test_sent_copy_keeps_bcc_but_wire_does_not(monkeypatch):
    sent = {}

    async def fake_send(msg, **kw):
        sent["wire"] = msg.as_bytes()
        sent["rcpt"] = kw.get("recipients")

    monkeypatch.setattr(smtp_client.aiosmtplib, "send", fake_send)

    async def _hosts(account):
        return None, None

    monkeypatch.setattr(smtp_client.access_guard, "ensure_account_hosts", _hosts)
    monkeypatch.setattr(smtp_client.access_guard, "login_credentials", lambda a, d: ("u", "p", False))
    acc = SimpleNamespace(id="acc-1", email="me@x.io", username="me@x.io", smtp_host="smtp.x.io",
                          smtp_port=465, smtp_security="ssl", auth_method="password", password_encrypted="")
    raw = await smtp_client.send_message(
        account=acc, from_name="나", to=[{"email": "a@x.io"}], cc=None,
        bcc=[{"email": "hidden@x.io", "name": "숨은"}], subject="s", text_body="hi",
    )
    assert "hidden@x.io" in sent["rcpt"]
    assert email.message_from_bytes(sent["wire"]).get("Bcc") is None      # 전송본에는 없다
    assert "hidden@x.io" in (email.message_from_bytes(raw).get("Bcc") or "")  # 사본에는 있다


# ── 5. 수신확인 Original-Message-ID ──


@pytest.mark.asyncio
async def test_mdn_uses_original_message_id(db_session, monkeypatch):
    user = await _seed_user(db_session)
    acc = SimpleNamespace(id="acc-1", email="u1@x.io", protocol="imap")
    captured = {}

    async def _get_account(db, u, account_id=None):
        return acc

    class Client:
        async def fetch_message(self, account, mailbox, uid):
            return {"id": uid, "subject": "원본", "message_id": "<orig@ex.com>",
                    "in_reply_to": "<older@ex.com>", "disposition_notification_to": "kim@ex.com",
                    "mdn_sent": False}

        async def update_flags(self, *a, **kw):
            return True

    async def send_mdn(**kw):
        captured.update(kw)
        return True

    monkeypatch.setattr(mail_router, "_get_account", _get_account)
    monkeypatch.setattr(mail_router, "_incoming", lambda a: Client())
    monkeypatch.setattr(mail_router.smtp_client, "send_mdn", send_mdn)
    await mail_router.send_read_receipt(message_uid="7", mailbox_id="INBOX", account_id=None,
                                        user=user, db=db_session)
    assert captured["original_message_id"] == "<orig@ex.com>"


@pytest.mark.asyncio
async def test_send_mdn_report_has_original_id_and_thread_headers(monkeypatch):
    sent = {}

    async def fake_send(msg, **kw):
        sent["msg"] = msg

    monkeypatch.setattr(smtp_client.aiosmtplib, "send", fake_send)

    async def _hosts(account):
        return None, None

    monkeypatch.setattr(smtp_client.access_guard, "ensure_account_hosts", _hosts)
    monkeypatch.setattr(smtp_client.access_guard, "login_credentials", lambda a, d: ("u", "p", False))
    acc = SimpleNamespace(id="acc-1", email="me@x.io", username="me@x.io", smtp_host="smtp.x.io",
                          smtp_port=465, smtp_security="ssl", auth_method="password")
    assert await smtp_client.send_mdn(acc, "me@x.io", "kim@ex.com", "<orig@ex.com>", "원본")
    def _report(m):
        part = next(p for p in m.walk() if p.get_content_type() == "message/disposition-notification"
                    or p.get_content_subtype() == "disposition-notification")
        return part.get_payload(decode=True).decode("utf-8")

    assert "Original-Message-ID: <orig@ex.com>" in _report(sent["msg"])
    assert sent["msg"]["In-Reply-To"] == "<orig@ex.com>"
    # 원본에 Message-ID 가 없으면 필드를 생략한다
    assert await smtp_client.send_mdn(acc, "me@x.io", "kim@ex.com", None, "원본")
    assert "Original-Message-ID" not in _report(sent["msg"])
    assert sent["msg"]["In-Reply-To"] is None


# ── 8. 알림 메일 채널 ──


@pytest.mark.asyncio
async def test_email_pref_default_off_and_state(db_session, _no_deliver):
    from app.notifications import service as ns

    user = await _seed_user(db_session)
    assert (await ns.get_type_pref(db_session, user.id, "mention"))[2] is False
    d = await ns.create_notification(db_session, user.id, "mention", "멘션")
    n = await db_session.get(Notification, d["id"])
    assert n.email_state is None                          # 기본값 끔 → 메일 대상 아님
    db_session.add(NotificationPref(user_id=user.id, type="mention", in_app=True, push=True, email=True))
    db_session.add(NotificationPref(user_id=user.id, type="new_mail", in_app=True, push=True, email=True))
    db_session.add(NotificationPref(user_id=user.id, type="system", in_app=False, push=True, email=True))
    await db_session.commit()
    a = await db_session.get(Notification, (await ns.create_notification(db_session, user.id, "mention", "m"))["id"])
    b = await db_session.get(Notification, (await ns.create_notification(db_session, user.id, "new_mail", "n"))["id"])
    c = await db_session.get(Notification, (await ns.create_notification(db_session, user.id, "system", "s"))["id"])
    assert (a.email_state, b.email_state, c.email_state) == ("pending", None, "pending_any")


@pytest.mark.asyncio
async def test_email_digest_sends_unread_when_away(db_session):
    from app.notifications import email_digest as ed

    user = await _seed_user(db_session)
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=20)
    db_session.add(NotificationPref(user_id=user.id, type="mention", in_app=True, push=True, email=True))
    unread = Notification(user_id=user.id, type="mention", title="안 읽음", link="/chat/1",
                          created_at=old, email_state="pending")
    read = Notification(user_id=user.id, type="mention", title="읽음", is_read=True,
                        created_at=old, email_state="pending")
    fresh = Notification(user_id=user.id, type="mention", title="방금", created_at=now,
                         email_state="pending")
    stale = Notification(user_id=user.id, type="mention", title="옛것", created_at=now - timedelta(days=2),
                         email_state="pending")
    db_session.add_all([unread, read, fresh, stale])
    await db_session.commit()
    outbox = []

    async def send(msg):
        outbox.append(msg)

    async def online(uid):
        return False

    async def away(uid):
        return True

    # 접속 중이면 미룬다
    assert await ed.run_once(db_session, now=now, send=send, is_away=online) == 0
    await db_session.refresh(unread)
    assert unread.email_state == "pending" and outbox == []

    assert await ed.run_once(db_session, now=now, send=send, is_away=away) == 1
    for n in (unread, read, fresh, stale):
        await db_session.refresh(n)
    assert (unread.email_state, read.email_state, fresh.email_state, stale.email_state) == \
        ("sent", "skipped", "pending", "expired")
    msg = outbox[0]
    assert msg["To"] == "u1@x.io" and msg["Date"] and msg["Message-ID"]
    assert msg["Auto-Submitted"] == "auto-generated"
    body = msg.get_payload(decode=True).decode("utf-8")
    assert "안 읽음" in body and "읽음 —" not in body and "/chat/1" in body

    # 관리자가 끄면 보내지 않는다
    db_session.add(SystemSetting(key=ed.KEY_ENABLED, value="0"))
    fresh.created_at = old
    await db_session.commit()
    assert await ed.run_once(db_session, now=now, send=send, is_away=away) == 0


@pytest.mark.asyncio
async def test_email_digest_rechecks_pref(db_session):
    from app.notifications import email_digest as ed

    user = await _seed_user(db_session)
    now = datetime.now(timezone.utc)
    n = Notification(user_id=user.id, type="mention", title="x", created_at=now - timedelta(minutes=30),
                     email_state="pending")
    db_session.add(n)   # 설정 행이 없음 = 기본값 끔(그사이 사용자가 끈 것과 같다)
    await db_session.commit()

    async def send(msg):
        raise AssertionError("보내면 안 된다")

    async def away(uid):
        return True

    assert await ed.run_once(db_session, now=now, send=send, is_away=away) == 0
    await db_session.refresh(n)
    assert n.email_state == "skipped"


@pytest.mark.asyncio
async def test_prefs_endpoint_email_default_off(db_session):
    from app.notifications import router as nr

    user = await _seed_user(db_session)
    res = await nr.get_prefs(user=user, db=db_session)
    assert all(p["email"] is False and p["in_app"] and p["push"] for p in res["prefs"])


# ── 9. require_module — db 인자 없는 엔드포인트 ──


@pytest.mark.asyncio
async def test_require_module_checks_grants_without_db_param(db_session, monkeypatch):
    from app.groups.models import Group, GroupMember, ModuleGrant
    from app.modules.registry import require_module

    monkeypatch.setattr("app.db.session.async_session", _session_of(db_session))
    inside = await _seed_user(db_session, "in")
    outside = await _seed_user(db_session, "out")
    db_session.add(Group(id="g1", name="메일 사용자"))
    db_session.add(GroupMember(group_id="g1", user_id="in"))
    db_session.add(ModuleGrant(group_id="g1", module_id="mail"))
    db_session.add(SystemSetting(key="module.mail.enabled", value="true"))
    await db_session.commit()

    @require_module("mail")
    async def endpoint(user=None):
        return "ok"

    assert await endpoint(user=inside) == "ok"
    with pytest.raises(HTTPException) as e:
        await endpoint(user=outside)
    assert e.value.status_code == 403


@pytest.mark.asyncio
async def test_mail_upload_endpoints_enforce_grants(db_session, monkeypatch):
    from app.groups.models import Group, ModuleGrant

    monkeypatch.setattr("app.db.session.async_session", _session_of(db_session))
    outside = await _seed_user(db_session, "out")
    db_session.add(Group(id="g1", name="메일 사용자"))
    db_session.add(ModuleGrant(group_id="g1", module_id="mail"))
    await db_session.commit()
    with pytest.raises(HTTPException) as e:
        await mail_router.list_providers(user=outside)
    assert e.value.status_code == 403


# ── 알림 메일 채널 ──


@pytest.mark.asyncio
async def test_email_digest_deferred_user_does_not_block_others(db_session, monkeypatch):
    from app.notifications import email_digest as ed

    monkeypatch.setattr(ed, "PER_USER_LIMIT", 2)
    a = await _seed_user(db_session, "a")   # user_id 순서상 앞자리 — 접속 중이라 미뤄진다
    b = await _seed_user(db_session, "b")
    now = datetime.now(timezone.utc)
    old = now - timedelta(minutes=30)
    for u in (a, b):
        db_session.add(NotificationPref(user_id=u.id, type="mention", in_app=True, push=True, email=True))
    for i in range(5):
        db_session.add(Notification(user_id="a", type="mention", title=f"a{i}",
                                    created_at=old + timedelta(seconds=i), email_state="pending"))
    nb = Notification(user_id="b", type="mention", title="b0", created_at=old, email_state="pending")
    db_session.add(nb)
    await db_session.commit()
    outbox = []

    async def send(msg):
        outbox.append(msg["To"])

    async def away(uid):
        return uid != "a"

    assert await ed.run_once(db_session, now=now, send=send, is_away=away) == 1
    await db_session.refresh(nb)
    assert nb.email_state == "sent" and outbox == ["b@x.io"]
    left = (await db_session.execute(
        select(Notification).where(Notification.user_id == "a", Notification.email_state == "pending")
    )).scalars().all()
    assert len(left) == 5


def test_notification_email_pending_index_declared():
    from app.db.models import Notification as N

    idx = {i.name: i for i in N.__table__.indexes}
    assert "ix_notifications_email_pending" in idx
    assert [c.name for c in idx["ix_notifications_email_pending"].columns] == ["user_id", "created_at"]
    assert "email_state" in str(idx["ix_notifications_email_pending"].dialect_options["postgresql"]["where"])


@pytest.mark.asyncio
async def test_admin_notify_email_settings(db_session):
    from app.admin import router as ar
    from app.notifications import email_digest as ed

    admin = User(id="adm", username="adm", email="adm@x.io", password_hash="x", display_name="adm", is_admin=True)
    db_session.add(admin)
    await db_session.commit()
    req = SimpleNamespace(headers={}, client=SimpleNamespace(host="127.0.0.1"))

    cur = await ar.get_notify_email(admin=admin, db=db_session)
    assert cur["enabled"] is True and cur["delay_minutes"] == ed.DEFAULT_DELAY_MIN

    await ar.update_notify_email(request=req, body=ar.NotifyEmailUpdate(enabled=False, delay_minutes=30),
                                 admin=admin, db=db_session)
    cur = await ar.get_notify_email(admin=admin, db=db_session)
    assert cur["enabled"] is False and cur["delay_minutes"] == 30
    enabled, delay = await ed.config(db_session)
    assert enabled is False and delay == timedelta(minutes=30)

    with pytest.raises(HTTPException) as e:
        await ar.update_notify_email(request=req, body=ar.NotifyEmailUpdate(delay_minutes=0),
                                     admin=admin, db=db_session)
    assert e.value.status_code == 400


# ── 받은 메일 필터 ──


@pytest.mark.asyncio
async def test_filter_rule_builtin_account_and_ownership(db_session):
    user = await _seed_user(db_session, "11111111-2222-3333-4444-555555555555")
    builtin_id = f"builtin-{user.id}"
    assert len(builtin_id) == 44
    assert MailFilterRule.__table__.c.account_id.type.length >= len(builtin_id)
    res = await mail_router.create_filter_rule(
        body=mail_router.FilterRuleCreate(name="r", field="from", value="x@", target_folder="F",
                                          account_id=builtin_id),
        user=user, db=db_session,
    )
    assert res["account_id"] == builtin_id
    with pytest.raises(HTTPException) as e:
        await mail_router.create_filter_rule(
            body=mail_router.FilterRuleCreate(name="r", field="from", value="x@", target_folder="F",
                                              account_id="someone-elses-account"),
            user=user, db=db_session,
        )
    assert e.value.status_code == 400


@pytest.mark.asyncio
async def test_poller_skips_unscoped_rule_when_external_folder_missing(db_session, monkeypatch):
    user = await _seed_user(db_session)
    db_session.add_all([
        MailFilterRule(user_id=user.id, name="뉴스", field="from", match_type="contains",
                       value="news@", target_folder="뉴스레터", priority=0),
        MailFilterRule(user_id=user.id, name="영업", field="subject", match_type="contains",
                       value="견적", target_folder="Sales", priority=1),
    ])
    await db_session.commit()
    ext = SimpleNamespace(id="ext-1", user_id=user.id, email="a@ext.io", protocol="imap")
    moves, listed = [], []

    async def list_mailboxes(account):
        listed.append(account.id)
        return [{"id": "INBOX"}, {"id": "Sales"}]

    async def move_message(account, mailbox, uid, target):
        moves.append((account.id, uid, target))
        return True

    monkeypatch.setattr(poller.imap_client, "list_mailboxes", list_mailboxes)
    monkeypatch.setattr(poller.imap_client, "move_message", move_message)
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    new = [
        (1, {"subject": "a", "from_": [{"email": "news@corp.io"}]}),
        (2, {"subject": "b", "from_": [{"email": "news@corp.io"}]}),
        (3, {"subject": "견적", "from_": [{"email": "kim@ex.com"}]}),
    ]
    moved = await poller._apply_filters(ext, new)
    # 외부 계정에 없는 '뉴스레터' 는 건너뛰고, 있는 'Sales' 만 옮긴다. 폴더 목록은 한 번만 조회한다.
    assert moved == {3: "Sales"} and moves == [("ext-1", "3", "Sales")] and listed == ["ext-1"]

    # 내장 사서함은 폴더 목록 조회 없이 그대로 옮긴다
    moves.clear(); listed.clear()
    builtin = SimpleNamespace(id=f"builtin-{user.id}", user_id=user.id, email="u1@x.io", protocol="imap")
    moved = await poller._apply_filters(builtin, new[:1])
    assert moved == {1: "뉴스레터"} and listed == []


# ── 메일 폴러 락 연장 ──


class _LockRedis:
    def __init__(self):
        self.kv, self.ttl = {}, {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, nx=False, ex=None, **kw):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        self.ttl[k] = ex
        return True

    async def expire(self, k, ttl):
        self.ttl[k] = ("extended", ttl)
        return True


@pytest.mark.asyncio
async def test_poll_cycle_extends_lock_while_running(monkeypatch):
    r = _LockRedis()
    monkeypatch.setattr(poller, "_lock_ttl", lambda: 3)   # 연장 간격 1초
    started = asyncio.Event()

    async def slow_poll():
        started.set()
        await asyncio.sleep(1.3)

    monkeypatch.setattr(poller, "_poll_once", slow_poll)
    task = asyncio.create_task(poller._poll_cycle(r))
    await started.wait()
    # 같은 주기에 다른 워커는 락을 잡지 못한다
    assert await poller._poll_cycle(r) is False
    assert await task is True
    assert r.ttl[poller._LOCK_KEY] == ("extended", 3)


@pytest.mark.asyncio
async def test_keep_lock_stops_when_token_changed(monkeypatch):
    r = _LockRedis()
    r.kv[poller._LOCK_KEY] = "other"
    real_sleep = asyncio.sleep

    async def fast_sleep(s):
        await real_sleep(0)

    monkeypatch.setattr(poller.asyncio, "sleep", fast_sleep)
    await asyncio.wait_for(poller._keep_lock(r, "mine", 3), timeout=2)
    assert poller._LOCK_KEY not in r.ttl     # 남의 락은 연장하지 않는다


# ── 예약 발송 claimed_at 갱신 ──


@pytest.mark.asyncio
async def test_scheduled_heartbeat_refreshes_claimed_at(db_session, monkeypatch):
    user = await _seed_user(db_session)
    old = datetime.now(timezone.utc) - timedelta(minutes=9)
    row = MailScheduledSend(user_id=user.id, payload="{}", send_at=old, status="sending", claimed_at=old)
    db_session.add(row)
    await db_session.commit()
    monkeypatch.setattr("app.db.session.async_session", _session_of(db_session))

    task = asyncio.create_task(scheduled._heartbeat(row.id, interval=0.05))
    await asyncio.sleep(0.2)
    task.cancel()
    await asyncio.gather(task, return_exceptions=True)
    await db_session.refresh(row)
    claimed = row.claimed_at if row.claimed_at.tzinfo else row.claimed_at.replace(tzinfo=timezone.utc)
    assert claimed > old + timedelta(minutes=8)

    # 발송이 끝나면 갱신 작업이 정리된다
    calls = []

    async def send(*a):
        calls.append(a)

    await scheduled._send_with_heartbeat(send, row.id, 1, 2)
    assert calls == [(1, 2)]


# ── 외부 계정의 빈 받은편지함 기준·메일 모듈 제한 ──


@pytest.mark.asyncio
async def test_external_empty_inbox_sets_baseline(db_session, monkeypatch, _no_deliver):
    user = await _seed_user(db_session)
    acc = MailAccount(id="ext-9", user_id=user.id, display_name="e", email="a@ext.io", imap_host="i", smtp_host="s",
                      username="a", password_encrypted="")
    db_session.add(acc)
    await db_session.commit()
    msgs: list[dict] = []

    async def fetch_messages(account, mailbox, page=0, limit=30):
        return list(msgs), len(msgs)

    async def archive_message(*a, **kw):
        return None

    monkeypatch.setattr(poller.imap_client, "fetch_messages", fetch_messages)
    monkeypatch.setattr(poller.archive, "archive_message", archive_message)
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    r = _Redis()
    await poller._poll_account(r, acc)
    msgs.append({"id": "7", "subject": "첫 메일", "from_": [], "is_unread": True})
    await poller._poll_account(r, acc)
    ns = (await db_session.execute(select(Notification).where(Notification.user_id == user.id))).scalars().all()
    assert [n.title for n in ns] == ["새 메일: 첫 메일"] and acc.last_seen_uid == 7


@pytest.mark.asyncio
async def test_poll_targets_respect_module_grants_and_master_credentials(db_session, monkeypatch):
    from app.config import get_settings
    from app.groups.models import Group, GroupMember, ModuleGrant

    await _seed_user(db_session, "in")
    await _seed_user(db_session, "out")
    db_session.add(Group(id="g1", name="메일 사용자"))
    db_session.add(GroupMember(group_id="g1", user_id="in"))
    db_session.add(ModuleGrant(group_id="g1", module_id="mail"))
    db_session.add(SystemSetting(key="feature.builtin_mailserver", value="1"))
    await db_session.commit()
    monkeypatch.setattr(poller, "async_session", _session_of(db_session))
    monkeypatch.setattr(get_settings(), "dovecot_master_user", "m", raising=False)
    monkeypatch.setattr(get_settings(), "dovecot_master_password", "p", raising=False)
    assert [a.id for a in await poller._poll_targets()] == ["builtin-in"]
    monkeypatch.setattr(get_settings(), "dovecot_master_password", "", raising=False)
    assert await poller._poll_targets() == []          # 마스터 인증 정보가 없으면 접속할 수 없다


@pytest.mark.asyncio
async def test_digest_without_smtp_keeps_pending(db_session, monkeypatch):
    from app.admin import settings as adm
    from app.notifications import email_digest as ed

    user = await _seed_user(db_session)
    db_session.add(NotificationPref(user_id=user.id, type="mention", in_app=True, push=True, email=True))
    n = Notification(user_id=user.id, type="mention", title="x",
                     created_at=datetime.now(timezone.utc) - timedelta(minutes=30), email_state="pending")
    db_session.add(n)
    await db_session.commit()
    monkeypatch.setattr(adm.get_settings(), "smtp_host", "", raising=False)

    async def send(msg):
        raise AssertionError("발송하지 않아야 한다")

    async def away(uid):
        return True

    assert await ed.run_once(db_session, send=send, is_away=away) == 0
    await db_session.refresh(n)
    assert n.email_state == "pending"


@pytest.mark.asyncio
async def test_mdn_collapses_folded_message_id(monkeypatch):
    sent = {}

    async def fake_send(msg, **kw):
        sent["msg"] = msg

    async def _hosts(account):
        return None, None

    monkeypatch.setattr(smtp_client.aiosmtplib, "send", fake_send)
    monkeypatch.setattr(smtp_client.access_guard, "ensure_account_hosts", _hosts)
    monkeypatch.setattr(smtp_client.access_guard, "login_credentials", lambda a, d: ("u", "p", False))
    acc = SimpleNamespace(id="acc-1", email="me@x.io", username="me@x.io", smtp_host="smtp.x.io",
                          smtp_port=465, smtp_security="ssl", auth_method="password")
    assert await smtp_client.send_mdn(acc, "me@x.io", "kim@ex.com", "<a@b>\r\nX-Evil: 1", "원본")
    raw = sent["msg"].as_string()
    assert "\nX-Evil" not in raw


# ── 메일 OAuth 콜백 ──


@pytest.mark.asyncio
async def test_mail_oauth_callback_requires_same_browser_and_user(db_session, monkeypatch):
    from starlette.requests import Request

    from app.auth import deps
    from app.mail import oauth

    attacker = await _seed_user(db_session, "attacker")
    victim = await _seed_user(db_session, "victim")
    calls = []

    async def _cfg(db, provider):
        return {"client_id": "gid", "client_secret": "s", "tenant": "common"}

    async def _token(provider, cfg, data):
        calls.append(data)
        import base64
        import json
        p = base64.urlsafe_b64encode(json.dumps({"email": "victim@gmail.test"}).encode()).decode().rstrip("=")
        return {"id_token": f"x.{p}.y", "refresh_token": "r", "access_token": "a", "expires_in": 3600}

    async def _verify(db, data, *a, **kw):
        return {"attacker": attacker, "victim": victim}[data["user_id"]], "sid", None, None

    monkeypatch.setattr(oauth, "_provider_cfg", _cfg)
    monkeypatch.setattr(oauth, "_token_request", _token)
    monkeypatch.setattr(deps, "verify_session_data", _verify)

    def req(cookies: dict, query: str = ""):
        h = [(b"cookie", "; ".join(f"{k}={v}" for k, v in cookies.items()).encode())]
        return Request({"type": "http", "method": "GET", "path": "/", "headers": h, "query_string": query.encode()})

    sess = {u: deps.sign_value({"user_id": u, "tv": 0}) for u in ("attacker", "victim")}
    r = await oauth.oauth_authorize("google", request=req({"ws_session": sess["attacker"]}), user=attacker, db=db_session)
    from urllib.parse import parse_qs, quote, urlparse
    state = parse_qs(urlparse(r.headers["location"]).query)["state"][0]
    name, value = r.headers["set-cookie"].split(";")[0].split("=", 1)
    assert "httponly" in r.headers["set-cookie"].lower() and "samesite=lax" in r.headers["set-cookie"].lower()
    q = f"code=c&state={quote(state)}"

    async def cb(cookies):
        return (await oauth.oauth_callback("google", request=req(cookies, q), db=db_session)).headers["location"]

    # 피해자 브라우저(피해자 세션) · 세션 없는 브라우저 · 같은 사용자의 다른 브라우저 · 쿠키는 있으나 다른 사용자
    for cookies in ({"ws_session": sess["victim"]}, {}, {"ws_session": sess["attacker"]},
                    {"ws_session": sess["victim"], name: value}):
        assert (await cb(cookies)).endswith("oauth_error=session")
    assert calls == []
    assert (await cb({"ws_session": sess["attacker"], name: value})).endswith("oauth=connected")
    assert len(calls) == 1


# ── 제출 발신자 검사 ──

_MS = Path(__file__).resolve().parents[2] / "mailserver" / "config"


@pytest.mark.skipif(not (_MS / "user-patches.sh").exists(), reason="mailserver 설정이 없는 사본")
def test_user_patches_enable_sender_login_check():
    src = (_MS / "user-patches.sh").read_text(encoding="utf-8")
    assert "reject_authenticated_sender_login_mismatch" in src and "smtpd_sender_login_maps = unionmap:" in src
    compose = (_MS.parents[1] / "docker-compose.yml").read_text(encoding="utf-8")
    assert "MAIL_SENDER_LOGIN_CHECK: ${MAIL_SENDER_LOGIN_CHECK:-on}" in compose
    assert "MAIL_SYSTEM_LOGINS: ${MAIL_SYSTEM_LOGINS:-${SMTP_USER:-}}" in compose


# ── rspamd 머리글 From 규칙(ws_sender_match.lua) ─────────────

_LUA = _MS / "rspamd-lua" / "ws_sender_match.lua"


@pytest.mark.skipif(not _LUA.exists(), reason="mailserver 설정이 없는 사본")
def test_sender_match_lua_checks_null_envelope_against_login():
    """빈 봉투 발신자(MAIL FROM:<>)도 머리글 From 을 SASL 로그인과 비교해야 한다(사칭 우회 방지)."""
    src = _LUA.read_text(encoding="utf-8")
    # 봉투가 비었다고 바로 통과시키지 않는다
    assert "env[1].addr == ''" not in src
    assert "M.login_address(user)" in src and "want == ''" in src
    assert "task:get_user()" in src and "set_pre_result('reject'" in src


_CASES = [
    # (로그인, 봉투, 머리글 From 목록, 통과 여부)
    ("alice@x.test", "alice@x.test", ["Alice@X.test"], True),
    ("alice@x.test", "alice@x.test", ["noreply@x.test"], False),
    ("alice@x.test", "", ["noreply@x.test"], False),
    ("alice@x.test", "", ["bob@x.test"], False),
    ("alice@x.test", "", ["alice@x.test"], True),
    ("alice@x.test*master", "", ["alice@x.test"], True),
    ("alice@x.test", "", [], False),
    ("alice@x.test", "alice@x.test", ["alice@x.test", "noreply@x.test"], False),
    (None, "", ["noreply@x.test"], True),
]


def _lua_runner():
    import shutil

    for exe in ("luajit", "lua5.1", "lua5.4", "lua"):
        p = shutil.which(exe)
        if p:
            return [p]
    p = shutil.which("rspamadm")
    if p:
        return [p, "lua"]
    return None


@pytest.mark.skipif(not _LUA.exists() or _lua_runner() is None, reason="lua 해석기가 없는 환경")
def test_sender_match_lua_decide_cases(tmp_path):
    """판정 함수를 실제 lua 로 실행한다(lua·luajit·rspamadm 이 있는 환경에서만)."""
    import subprocess

    def q(v):
        return "nil" if v is None else "'" + v.replace("'", "\\'") + "'"

    lines = ["rspamd_config = nil", f"local M = dofile({q(str(_LUA).replace(chr(92), '/'))})"]
    for user, env, mime, _ in _CASES:
        lines.append("print(M.decide(%s, %s, {%s}) == nil and 'PASS' or 'REJECT')"
                     % (q(user), q(env), ", ".join(q(m) for m in mime)))
    script = tmp_path / "t.lua"
    script.write_text("\n".join(lines) + "\n", encoding="utf-8")
    out = subprocess.run(_lua_runner() + [str(script)], capture_output=True, text=True, timeout=60).stdout.split()
    assert out == ["PASS" if ok else "REJECT" for *_, ok in _CASES]
