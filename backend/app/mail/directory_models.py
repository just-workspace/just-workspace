"""메일 디렉터리 — 사용자에 속하지 않는 주소(서비스 사서함, 별칭, 예약 주소).

사용자의 사서함 주소는 users.mail_address 에 저장하고 이 표에는 그 밖의 주소만 저장한다. 같은 주소가 양쪽에 있는 경우는
사용자별 전달(forward)뿐이며, 생성·변경 시 app/mail/directory.address_conflict 가 겹침을 거부한다.
"""

import uuid
from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base

KIND_MAILBOX = "mailbox"   # 사용자에 속하지 않는 사서함(noreply 등). targets 가 있으면 사서함 대신 대상으로 전달한다
KIND_ALIAS = "alias"       # 별칭·배포 목록·별칭 도메인. targets 로 전달한다
KIND_FORWARD = "forward"   # 사용자 사서함의 전달. targets 에 자기 주소가 있으면 사본을 남긴다
KIND_RETIRED = "retired"   # 삭제된 사용자의 주소. 수신을 거부하고 다른 사람에게 다시 부여하지 않는다


class MailRoute(Base):
    __tablename__ = "mail_routes"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    # 소문자. "local@domain" 또는 "@domain"(도메인 전체)
    address: Mapped[str] = mapped_column(String(255), unique=True, index=True)
    kind: Mapped[str] = mapped_column(String(16))
    # 각 항목: 주소 | "@domain"(별칭 도메인) | "user:<id>" | "group:<id>"
    targets: Mapped[list | None] = mapped_column(JSON, nullable=True)
    # mailbox 전용 — dovecot 형식의 해시("{SHA512-CRYPT}$6$..." 등). 비어 있으면 로그인할 수 없다
    password_hash: Mapped[str | None] = mapped_column(String(255), nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, server_default="true")
    note: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), default=lambda: datetime.now(timezone.utc)
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True),
        default=lambda: datetime.now(timezone.utc),
        onupdate=lambda: datetime.now(timezone.utc),
    )
