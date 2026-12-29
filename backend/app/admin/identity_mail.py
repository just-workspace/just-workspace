"""가입 승인 전의 신원 확인 메일 — 관리자가 승인 대기 사용자의 복구 이메일로 확인을 요청한다.

승인제 가입에서는 이름과 아이디만으로 신청자를 판단하기 어렵다. 관리자가 제목과 본문을 수정하여 보내고, 신청자의 답장은
Reply-To 로 지정한 주소에서 받는다.

- 승인 대기 사용자에게만 보낸다. 받는 주소는 사용자가 등록한 복구 이메일로 고정하며 요청에서 지정할 수 없다.
- 본문은 text/plain 이다. 신청자가 정한 이름에 HTML 이 있어도 해석되지 않는다.
- 치환 항목은 정해진 이름만 한 번 치환한다. 치환한 값에 다시 치환 항목이 있어도 해석하지 않는다.
- 기본 문구는 화면의 번역 파일에 있다. 이 서버에는 관리자가 저장한 양식만 보관한다(identity_mail.subject·body).
- 발송은 감사 기록 user.identity_mail 에 남긴다. 화면의 이전 발송 표시에도 이 기록을 사용한다.
"""

from __future__ import annotations

import asyncio
import logging
import re
from datetime import timezone
from email.mime.text import MIMEText
from email.utils import formataddr

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.admin import settings as admin_settings
from app.admin.router import _client_ip, require_admin, user_status
from app.config import get_settings
from app.db.models import AuditLog, User
from app.db.session import get_db

logger = logging.getLogger(__name__)
settings = get_settings()

router = APIRouter(prefix="/api/admin", tags=["admin"])

KEY_SUBJECT = "identity_mail.subject"
KEY_BODY = "identity_mail.body"
AUDIT_ACTION = "user.identity_mail"
SUBJECT_MAX = 200
BODY_MAX = 5000

PLACEHOLDERS = ("name", "username", "requested_at", "site", "admin")
_TOKEN = re.compile(r"\{(" + "|".join(PLACEHOLDERS) + r")\}")
# 주소 하나만 허용한다. 쉼표·공백·꺾쇠·줄바꿈이 있으면 여러 수신자나 다른 머리글로 해석될 수 있다
_ADDRESS = re.compile(r"[^\s@,;:<>()\[\]\\\"]+@[^\s@,;:<>()\[\]\\\"]+\.[^\s@,;:<>()\[\]\\\"]+")


def valid_address(value: str | None) -> str | None:
    v = (value or "").strip()
    return v if len(v) <= 255 and _ADDRESS.fullmatch(v) else None


def one_line(value: str | None) -> str:
    """머리글에 사용할 값 — 제어문자와 줄바꿈을 공백으로 바꾼다."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in value or "").split())


def render(text: str, user: User, admin: User) -> str:
    created = user.created_at
    if created is not None and created.tzinfo is None:
        created = created.replace(tzinfo=timezone.utc)
    values = {
        "name": one_line(user.display_name) or user.username,
        "username": user.username,
        "requested_at": created.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC") if created else "",
        "site": settings.domain,
        "admin": one_line(admin.display_name) or admin.username,
    }
    return _TOKEN.sub(lambda m: values[m.group(1)], text)


async def _default_reply_to(db: AsyncSession, admin: User) -> str | None:
    """관리자의 내장 사서함 주소. 내장 메일을 사용하지 않는 설치는 비워 두고 관리자가 입력하게 한다."""
    from app.mail.directory import builtin_address

    if not await admin_settings.builtin_mailserver_enabled(db):
        return None
    return valid_address(builtin_address(admin))


class SendIn(BaseModel):
    subject: str = Field(min_length=1, max_length=SUBJECT_MAX)
    body: str = Field(min_length=1, max_length=BODY_MAX)
    reply_to: str | None = Field(default=None, max_length=255)


class TemplateIn(BaseModel):
    subject: str | None = Field(default=None, max_length=SUBJECT_MAX)
    body: str | None = Field(default=None, max_length=BODY_MAX)


async def _user(db: AsyncSession, user_id: str) -> User:
    user = await db.get(User, user_id)
    if user is None:
        raise HTTPException(status_code=404, detail="사용자를 찾을 수 없습니다")
    return user


async def _template(db: AsyncSession) -> dict:
    return {"subject": await admin_settings.get_setting(db, KEY_SUBJECT) or None,
            "body": await admin_settings.get_setting(db, KEY_BODY) or None}


@router.put("/identity-mail/template")
async def put_template(data: TemplateIn, request: Request, admin: User = Depends(require_admin),
                       db: AsyncSession = Depends(get_db)):
    """양식을 저장한다. 비우면 화면의 기본 문구를 사용한다."""
    for key, value in ((KEY_SUBJECT, data.subject), (KEY_BODY, data.body)):
        if value and value.strip():
            await admin_settings.set_setting(db, key, value.strip())
        else:
            await admin_settings.delete_setting(db, key)
    await audit.log_action(db, admin.id, "settings.identity_mail.update", "settings", "identity_mail", None, _client_ip(request))
    return await _template(db)


@router.get("/users/{user_id}/identity-mail")
async def get_identity_mail(user_id: str, admin: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    """저장된 양식, 받는 주소, 답장 주소의 기본값, 이전 발송."""
    user = await _user(db, user_id)
    last, count = (await db.execute(
        select(func.max(AuditLog.created_at), func.count(AuditLog.id))
        .where(AuditLog.action == AUDIT_ACTION, AuditLog.resource_id == user.id))).one()
    return {
        "to": valid_address(user.recovery_email), "status": user_status(user), "template": await _template(db),
        "reply_to": await _default_reply_to(db, admin), "last_sent_at": last, "sent_count": count or 0,
    }


@router.post("/users/{user_id}/identity-mail")
async def send_identity_mail(user_id: str, data: SendIn, request: Request, admin: User = Depends(require_admin),
                             db: AsyncSession = Depends(get_db)):
    user = await _user(db, user_id)
    if user_status(user) != "pending":
        raise HTTPException(status_code=400, detail="승인 대기 중인 사용자에게만 보낼 수 있습니다")
    to = valid_address(user.recovery_email)
    if to is None:
        raise HTTPException(status_code=400, detail="사용할 수 있는 복구 이메일이 없습니다")
    reply_to = valid_address(data.reply_to)
    if data.reply_to and data.reply_to.strip() and reply_to is None:
        raise HTTPException(status_code=400, detail="답장 주소의 형식이 올바르지 않습니다")
    subject = one_line(render(data.subject, user, admin))[:SUBJECT_MAX]
    body = render(data.body, user, admin)
    if not subject or not body.strip():
        raise HTTPException(status_code=400, detail="제목과 본문을 입력하십시오")

    cfg = await admin_settings.get_smtp_config(db)
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = cfg.from_addr
    msg["To"] = to
    if reply_to:
        msg["Reply-To"] = formataddr((one_line(admin.display_name) or admin.username, reply_to))
    try:
        await asyncio.to_thread(admin_settings.send_system_email, cfg, msg)
    except Exception as e:  # noqa: BLE001
        logger.warning("[identity-mail] 발송 실패(user=%s): %s", user.id, e)
        raise HTTPException(status_code=502, detail="메일을 보내지 못했습니다. 관리 › 인프라 › 메일 발송의 설정을 확인하십시오") from None
    await audit.log_action(db, admin.id, AUDIT_ACTION, "user", user.id,
                           {"username": user.username, "to": to, "subject": subject}, _client_ip(request))
    return {"message": f"신원 확인 메일을 보냈습니다: {to}"}
