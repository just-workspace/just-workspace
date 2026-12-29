"""묶음 파일 작업(app/files/bundles.py)의 행. 작업 상태의 단일 출처이며, 서버가 재시작되면 다른 워커가 이 행을 보고 이어서 만든다."""

import uuid
from datetime import datetime, timezone

from sqlalchemy import BigInteger, DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from app.db.models import Base


def _now():
    return datetime.now(timezone.utc)


class FileBundleJob(Base):
    __tablename__ = "file_bundle_jobs"

    id: Mapped[str] = mapped_column(String(36), primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id: Mapped[str] = mapped_column(String(36), index=True)
    name: Mapped[str] = mapped_column(String(255))                 # 다운로드 시 표시되는 zip 이름
    paths: Mapped[str] = mapped_column(Text, default="[]")         # JSON — 선택한 가상 경로
    # queued | running | ready | failed | canceled | expired
    status: Mapped[str] = mapped_column(String(16), default="queued", index=True)
    error: Mapped[str | None] = mapped_column(String(32), nullable=True)   # 실패 사유 코드(app/files/bundles.py ERRORS)
    total_bytes: Mapped[int | None] = mapped_column(BigInteger, nullable=True)
    total_files: Mapped[int | None] = mapped_column(Integer, nullable=True)
    done_bytes: Mapped[int] = mapped_column(BigInteger, default=0)
    done_files: Mapped[int] = mapped_column(Integer, default=0)
    skipped: Mapped[int] = mapped_column(Integer, default=0)       # 권한이 없거나 읽을 수 없어 제외한 항목 수
    size: Mapped[int | None] = mapped_column(BigInteger, nullable=True)   # 완성된 zip 의 크기
    attempts: Mapped[int] = mapped_column(Integer, default=0)      # 작업을 시작한 횟수(재시작 후 이어서 만든 횟수 포함)
    claimed_by: Mapped[str | None] = mapped_column(String(80), nullable=True)
    heartbeat_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    downloads: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), default=_now)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    expires_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
