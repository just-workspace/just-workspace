"""메모 플러그인 — CRUD API.

리포에 포함된 v1 견본이므로 다른 플러그인이 따를 규약을 적용한다.
- 활성 여부·그룹 권한은 SDK 의 require_module 로 검사한다(DB 기준). 워커 메모리만 참조하는
  is_module_enabled 를 직접 호출하면 활성화 직후 일부 워커가 403 을 반환한다.
- 입력의 길이·문자는 스키마에서 검증한다(DB 오류가 500 으로 노출되지 않게 한다).
- 테이블 생성은 advisory lock 으로 직렬화한다(최초 설치 직후 워커의 동시 요청).
- 수정은 조건부 UPDATE(WHERE updated_at = 기준값)로 확인과 기록을 한 문장에서 처리한다(낙관적 잠금).
- 계정 삭제 시 코어가 user_data_count / on_user_delete 훅으로 이 플러그인의 개인 데이터를 집계·삭제한다.
"""

import asyncio
import uuid
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field, field_validator
from sqlalchemy import delete, desc, func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.db.models import User
from app.db.session import engine, get_db
from app.modules.registry import require_module

from plugin_notes_models import Note, PluginBase

router = APIRouter()

MODULE_ID = "notes"
TITLE_MAX = 255            # models.Note.title = String(255)
CONTENT_MAX = 100_000      # 본문 상한(문자 수). nginx 본문 상한(1MB) 안쪽
MAX_NOTES_PER_USER = 1000  # 사용자별 메모 건수 상한
# 테이블 생성 직렬화용 트랜잭션 advisory lock 키. 코어 키와 겹치지 않는 임의 상수
_TABLE_LOCK_KEY = 0x6E6F7465  # 'note'
# 사용자별 생성 직렬화용 키(두 정수형 advisory lock 의 첫째 값). 둘째 값은 hashtext(user_id)
_CREATE_LOCK_KEY = 0x6E6F7466

_table_created = False
_table_lock = asyncio.Lock()


async def _ensure_table() -> None:
    """plugin_notes 테이블을 생성한다(이미 있으면 생략). 워커 간 경쟁은 PostgreSQL advisory lock 으로 방지한다."""
    global _table_created
    if _table_created:
        return
    async with _table_lock:
        if _table_created:
            return
        async with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text(f"SELECT pg_advisory_xact_lock({_TABLE_LOCK_KEY})"))
            await conn.run_sync(PluginBase.metadata.create_all)
        _table_created = True


# ─── 라이프사이클 훅 ───

async def on_startup(db) -> None:  # noqa: ARG001 — 훅 시그니처
    """워커 기동 시 테이블을 미리 생성한다."""
    await _ensure_table()


async def user_data_count(db: AsyncSession, user_id: str) -> dict[str, int]:
    """계정 삭제 영향 점검용 — 이 사용자의 메모 건수."""
    await _ensure_table()
    n = await db.scalar(select(func.count()).select_from(Note).where(Note.user_id == user_id))
    return {"plugin_notes.user_id": int(n or 0)}


async def on_user_delete(db: AsyncSession, user_id: str) -> None:
    """계정 삭제 시 이 사용자의 메모를 삭제한다. 코어의 삭제 트랜잭션 안에서 호출되므로 커밋하지 않는다."""
    await _ensure_table()
    await db.execute(delete(Note).where(Note.user_id == user_id))


# ─── 스키마 ───

def _clean_text(v: str | None) -> str | None:
    """NUL 은 제거하고(PostgreSQL text 에 저장할 수 없다), 짝이 없는 서로게이트는 거부한다(UTF-8 로 인코딩할 수 없다)."""
    if v is None:
        return v
    v = v.replace("\x00", "")
    try:
        v.encode("utf-8")
    except UnicodeEncodeError as e:
        raise ValueError("올바르지 않은 문자가 포함되어 있습니다") from e
    return v


class NoteCreate(BaseModel):
    title: str = Field("", max_length=TITLE_MAX)
    content: str = Field("", max_length=CONTENT_MAX)

    clean_text_fields = field_validator("title", "content", mode="after")(_clean_text)


class NoteUpdate(BaseModel):
    title: str | None = Field(None, max_length=TITLE_MAX)
    content: str | None = Field(None, max_length=CONTENT_MAX)
    # 편집을 시작한 시점의 updated_at(ISO 8601). 지정하면 서버 값과 다를 때 409 로 거부한다(낙관적 잠금)
    base_updated_at: str | None = Field(None, max_length=64)

    clean_text_fields = field_validator("title", "content", mode="after")(_clean_text)


class NoteResponse(BaseModel):
    id: str
    title: str
    content: str
    created_at: str
    updated_at: str


def _as_utc(dt: datetime) -> datetime:
    # SQLite 는 시간대 없이 반환한다 — 저장 값은 항상 UTC 이다
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt.astimezone(timezone.utc)


def _iso(dt: datetime) -> str:
    return _as_utc(dt).isoformat()


def _to_dict(n: Note) -> dict:
    return {
        "id": n.id,
        "title": n.title,
        "content": n.content,
        "created_at": _iso(n.created_at),
        "updated_at": _iso(n.updated_at),
    }


async def _get_own(db: AsyncSession, note_id: str, user: User) -> Note:
    note = (await db.execute(
        select(Note).where(Note.id == note_id, Note.user_id == user.id)
    )).scalar_one_or_none()
    if not note:
        raise HTTPException(status_code=404, detail="메모를 찾을 수 없습니다")
    return note


# ─── 엔드포인트 ───

@router.get("")
@require_module(MODULE_ID)
async def list_notes(
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """현재 사용자의 메모 목록."""
    await _ensure_table()
    result = await db.execute(
        select(Note).where(Note.user_id == user.id).order_by(desc(Note.updated_at))
    )
    return {"notes": [_to_dict(n) for n in result.scalars().all()]}


@router.post("")
@require_module(MODULE_ID)
async def create_note(
    body: NoteCreate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """메모 생성."""
    await _ensure_table()
    if db.bind is not None and db.bind.dialect.name == "postgresql":
        # 같은 사용자의 동시 생성 요청이 모두 건수 확인을 통과하지 않도록 트랜잭션 종료까지 직렬화한다
        await db.execute(
            text("SELECT pg_advisory_xact_lock(:k, hashtext(:uid))"),
            {"k": _CREATE_LOCK_KEY, "uid": user.id},
        )
    count = await db.scalar(select(func.count()).select_from(Note).where(Note.user_id == user.id))
    if (count or 0) >= MAX_NOTES_PER_USER:
        raise HTTPException(status_code=409, detail=f"메모는 {MAX_NOTES_PER_USER}개까지 생성할 수 있습니다")

    note = Note(id=str(uuid.uuid4()), user_id=user.id, title=body.title, content=body.content)
    db.add(note)
    await db.commit()
    await db.refresh(note)
    return _to_dict(note)


@router.get("/{note_id}")
@require_module(MODULE_ID)
async def get_note(
    note_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """메모 한 건."""
    await _ensure_table()
    return _to_dict(await _get_own(db, note_id, user))


@router.patch("/{note_id}")
@require_module(MODULE_ID)
async def update_note(
    note_id: str,
    body: NoteUpdate,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """메모 수정. base_updated_at 이 서버 값과 다르면 409 와 함께 최신본을 반환한다.

    기준값 비교와 기록은 조건부 UPDATE 한 문장으로 처리한다. SELECT 로 확인한 후 기록하면
    동시에 수신된 두 요청이 모두 확인을 통과하여 앞선 저장을 덮어쓸 수 있다.
    """
    await _ensure_table()
    note = await _get_own(db, note_id, user)

    if body.base_updated_at is not None:
        try:
            base = _as_utc(datetime.fromisoformat(body.base_updated_at))
        except ValueError:
            raise HTTPException(status_code=422, detail="base_updated_at 형식이 올바르지 않습니다")
        if base != _as_utc(note.updated_at):
            raise _conflict(note)

    values: dict = {"updated_at": datetime.now(timezone.utc)}
    if body.title is not None:
        values["title"] = body.title
    if body.content is not None:
        values["content"] = body.content

    stmt = update(Note).where(Note.id == note_id, Note.user_id == user.id)
    if body.base_updated_at is not None:
        # 위에서 조회한 값과 비교한다 — 그 사이 다른 요청이 기록하였으면 갱신된 행이 0건이다
        stmt = stmt.where(Note.updated_at == note.updated_at)
    result = await db.execute(stmt.values(**values).execution_options(synchronize_session=False))
    if result.rowcount == 0:
        await db.rollback()
        current = (await db.execute(
            select(Note).where(Note.id == note_id, Note.user_id == user.id)
        )).scalar_one_or_none()
        if current is None:
            raise HTTPException(status_code=404, detail="메모를 찾을 수 없습니다")
        raise _conflict(current)
    await db.commit()
    await db.refresh(note)
    return _to_dict(note)


def _conflict(note: Note) -> HTTPException:
    return HTTPException(status_code=409, detail={
        "message": "다른 곳에서 먼저 수정되었습니다",
        "current": _to_dict(note),
    })


@router.delete("/{note_id}")
@require_module(MODULE_ID)
async def delete_note(
    note_id: str,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """메모 삭제."""
    await _ensure_table()
    note = await _get_own(db, note_id, user)
    await db.delete(note)
    await db.commit()
    return {"ok": True}
