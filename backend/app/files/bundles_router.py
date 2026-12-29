"""묶음 파일 API — 동작 설명은 app/files/bundles.py.

    POST   /api/files/bundles                {paths, dry_run?, force_job?} → {mode: stream|job, reason?, estimate?, job?}
    GET    /api/files/bundles                본인의 작업 목록(최근 30개)
    GET    /api/files/bundles/{id}           작업 하나
    DELETE /api/files/bundles/{id}           진행 중이면 취소, 종료되었으면 삭제
    POST   /api/files/bundles/{id}/link      서명 링크 발급(로그인하지 않는 다운로드 관리자용)
    GET    /api/files/bundles/{id}/download  세션 또는 서명 링크(exp·sig). Range·If-Range·ETag 지원
"""

from __future__ import annotations

import uuid
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.auth.sessions import client_ip
from app.db.models import User
from app.db.session import get_db
from app.files import bundles as bs
from app.files.bundle_models import FileBundleJob

router = APIRouter(prefix="/api/files/bundles", tags=["files"])

NOT_FOUND = "묶음 파일을 찾을 수 없습니다"


class BundleRequest(BaseModel):
    paths: list[str] = Field(default_factory=list)
    dry_run: bool = False
    force_job: bool = False


def _http(e: bs.BundleError) -> HTTPException:
    return HTTPException(status_code=e.status, detail=e.message)


async def _owned(db: AsyncSession, user: User, job_id: str) -> FileBundleJob:
    try:
        uuid.UUID(job_id)
        return await bs.get_owned(db, user.id, job_id)
    except (ValueError, bs.BundleError):
        raise HTTPException(status_code=404, detail=NOT_FOUND) from None


@router.post("")
async def create_bundle(body: BundleRequest, request: Request, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    try:
        return await bs.plan_or_create(db, user, body.paths, dry_run=body.dry_run, force_job=body.force_job,
                                       request=request)
    except bs.BundleError as e:
        raise _http(e) from None


@router.get("")
async def list_bundles(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return {"jobs": await bs.list_jobs(db, user.id)}


@router.get("/{job_id}")
async def get_bundle(job_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    return bs.view(await _owned(db, user, job_id))


@router.delete("/{job_id}")
async def delete_bundle(job_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    await _owned(db, user, job_id)
    return await bs.cancel_or_remove(db, user, job_id)


@router.post("/{job_id}/link")
async def bundle_link(job_id: str, user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    job = await _owned(db, user, job_id)
    try:
        bs.ready_file(job)
    except bs.BundleError as e:
        raise _http(e) from None
    return bs.signed_link(job, user)


def _disposition(name: str) -> str:
    ascii_fallback = name.encode("ascii", "ignore").decode().replace('"', "").strip()
    if len(ascii_fallback) <= len(".zip") or not ascii_fallback.lower().endswith(".zip"):
        ascii_fallback = "files.zip"
    return f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{quote(name)}"


def _first_request(request: Request) -> bool:
    """감사 기록과 다운로드 횟수는 처음부터 받는 요청에만 남긴다(이어받기·분할 다운로드의 요청마다 남기지 않는다)."""
    if request.method != "GET":
        return False
    rng = (request.headers.get("range") or "").replace(" ", "").lower()
    return not rng or (rng.startswith("bytes=0-") and "," not in rng)


async def _link_owner(db: AsyncSession, job: FileBundleJob | None, exp: str, sig: str) -> User | None:
    """서명 링크의 소유자. 정지된 계정과 파일 모듈을 사용할 수 없는 계정의 링크는 무효이다."""
    from app.groups.service import user_can_access

    owner = await db.get(User, job.user_id) if job is not None else None
    if owner is None or not owner.is_active or not bs.check_sig(job, owner, exp, sig):
        return None
    return owner if await user_can_access(db, owner.id, "files", bool(owner.is_admin)) else None


@router.api_route("/{job_id}/download", methods=["GET", "HEAD"])
async def download_bundle(job_id: str, request: Request, exp: str | None = None, sig: str | None = None,
                          db: AsyncSession = Depends(get_db)):
    if exp and sig:
        try:
            uuid.UUID(job_id)
            job = await db.get(FileBundleJob, job_id)
        except ValueError:
            job = None
        user = await _link_owner(db, job, exp, sig)
        if user is None:
            raise HTTPException(status_code=404, detail="링크가 만료되었거나 올바르지 않습니다")
        via = "link"
    else:
        user = await get_current_user(request, request.cookies.get("ws_session"), db)
        job = await _owned(db, user, job_id)
        via = "session"
    try:
        path = bs.ready_file(job)
    except bs.BundleError as e:
        raise _http(e) from None
    if not await bs.still_permitted(db, user, job):
        raise HTTPException(status_code=403, detail="묶음 파일에 포함된 항목의 공유가 해제되어 다운로드할 수 없습니다")

    name, size = job.name, job.size
    if _first_request(request):
        from app.admin import audit

        job.downloads = (job.downloads or 0) + 1
        await db.commit()
        await audit.log_action(db, user.id, "files.bundle.download", "file_bundle", job_id,
                               {"via": via, "size": size}, client_ip(request) or None)
    st = path.stat()
    # FileResponse 가 Content-Length·Accept-Ranges·Range(206)·If-Range·HEAD 를 처리한다
    return FileResponse(str(path), media_type="application/zip", stat_result=st, headers={
        "Content-Disposition": _disposition(name),
        "Cache-Control": "private, no-transform",
        "X-Content-Type-Options": "nosniff",
        "ETag": f'"bundle-{job_id[:8]}-{st.st_size:x}-{int(st.st_mtime):x}"',
    })
