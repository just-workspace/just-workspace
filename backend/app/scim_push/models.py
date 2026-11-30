"""SCIM 내보내기 대상과 대응표.

- 대상의 베어러 토큰은 app.mail.crypto.encrypt_password 로 암호화하여 token_enc 에만 둔다. 평문은 저장하지 않는다.
- 대응표는 로컬 식별자와 원격 SCIM id 를 잇는다. 로컬 사용자·그룹이 삭제되어도 원격 정리를 위해 남아야 하므로
  users·groups 로의 외래 키를 두지 않는다. 대상이 삭제되면 대응표도 함께 삭제된다(원격 객체는 건드리지 않는다).
- last_hash 는 마지막으로 성공한 전송 내용의 해시이다. 같으면 전송을 생략한다.
"""
import uuid
from datetime import datetime, timezone

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


def _now() -> datetime:
    return datetime.now(timezone.utc)


class ScimTarget(Base):
    __tablename__ = "scim_targets"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    name: Mapped[str] = mapped_column(String(100))
    base_url: Mapped[str] = mapped_column(String(500))
    token_enc: Mapped[str | None] = mapped_column(Text, nullable=True)
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    # all = 활성 사용자 전체, groups = group_ids(JSON 배열)에 든 그룹의 활성 구성원
    scope: Mapped[str] = mapped_column(String(16), default="all")
    group_ids: Mapped[str] = mapped_column(Text, default="[]")
    push_groups: Mapped[bool] = mapped_column(Boolean, default=False)
    # 참이면 정지·삭제된 사용자를 PATCH active=false 로 비활성화, 거짓이면 DELETE 로 삭제
    deactivate_on_remove: Mapped[bool] = mapped_column(Boolean, default=True)
    last_run_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_status: Mapped[str | None] = mapped_column(String(16), nullable=True)  # ok | partial | error
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_counts: Mapped[str | None] = mapped_column(Text, nullable=True)       # JSON
    recent_errors: Mapped[str] = mapped_column(Text, default="[]")             # JSON, 최근 20건
    created_by: Mapped[str | None] = mapped_column(String(36), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now, onupdate=_now)


class ScimUserMap(Base):
    __tablename__ = "scim_user_maps"
    __table_args__ = (UniqueConstraint("target_id", "user_id", name="uq_scim_user_map"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    target_id: Mapped[str] = mapped_column(String(36), ForeignKey("scim_targets.id", ondelete="CASCADE"), index=True)
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    username: Mapped[str | None] = mapped_column(String(150), nullable=True)  # 표시용(로컬 삭제 뒤에도 남는다)
    remote_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    remote_active: Mapped[bool] = mapped_column(Boolean, default=True)
    adopted: Mapped[bool] = mapped_column(Boolean, default=False)  # 원격에 이미 있던 객체를 연결한 경우
    last_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ScimGroupMap(Base):
    __tablename__ = "scim_group_maps"
    __table_args__ = (UniqueConstraint("target_id", "group_id", name="uq_scim_group_map"),)

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    target_id: Mapped[str] = mapped_column(String(36), ForeignKey("scim_targets.id", ondelete="CASCADE"), index=True)
    group_id: Mapped[str] = mapped_column(String(36), index=True)
    name: Mapped[str | None] = mapped_column(String(100), nullable=True)
    remote_id: Mapped[str | None] = mapped_column(String(255), nullable=True)
    adopted: Mapped[bool] = mapped_column(Boolean, default=False)
    last_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    last_pushed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    last_error_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
