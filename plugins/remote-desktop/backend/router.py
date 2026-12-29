"""원격 데스크톱 플러그인 API — /api/plugins/remote-desktop/*(로더가 manifest api_prefix 로 등록한다).

인증 방식 세 가지:
- 회원(세션 쿠키 또는 데스크톱 앱 OAuth Bearer) — 기기 관리·접속 요청·코드 입력·뷰어 토큰
- 호스트(X-Remote-Host: <기기 id>:<호스트 비밀>) — 내 기기 앱의 롱폴링·동의·종료
- 지원 프로그램(X-Remote-Support: <세션 id>:<호스트 비밀>) — 포터블 1회성 지원(계정 없음)

규칙(타 원격 도구의 사고 사례에서 도출 — plugins/remote-desktop/README.md):
- 단말은 포트를 개방하지 않는다. 비밀번호가 아닌 회원 권한·호스트 비밀·1회용 코드로만 접속한다.
- 모든 접속은 화면 앞 사용자의 동의를 거친다(내 기기의 "무인 접속"은 소유자 본인 요청 + 앱·서버 양쪽 동의일 때만 자동).
- 접속 코드는 HMAC 만 저장하며 5분·1회로 제한한다. 발급·입력 모두 레이트리밋을 적용한다.
- 모든 단계를 remote_audit 에 기록한다.
- 세션 상태 전이는 조건부 갱신(_transition)으로만 수행한다. 동의·취소·만료·코드 입력이 겹쳐도 먼저 커밋한 요청만
  유효하며, 나머지는 409·404 를 받는다(조회 후 무조건 덮어쓰면 종료된 세션이 active 로 복원될 수 있다).
- 만료 시각을 경과한 세션은 조회 시점뿐 아니라 주기 작업(reap)으로도 정리한다. 요청자 계정의 정지·권한 회수·
  모듈 비활성화·최대 지속 시간 초과 시에도 진행 중 세션을 종료한다.
"""
# 주의: from __future__ import annotations 를 추가하지 않는다 — FastAPI 가 Pydantic 본문 모델을 쿼리로 오인한다.
import asyncio
import hmac
import importlib.util
import json
import logging
import sys
from datetime import timedelta
from pathlib import Path

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from sqlalchemy import and_, delete, event, func, inspect as sa_inspect, or_, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.admin_guard import ensure_admin, require_admin
from app.auth.deps import get_current_user
from app.auth.sessions import client_ip
from app.config import get_settings
from app.db.models import SystemSetting, User
from app.db.session import async_session, engine, get_db
from app.meetings import livekit as lk
from app.modules.registry import require_module
from app.rate_limit import limiter


def _load_sibling(mod_name: str, file_name: str):
    """플러그인 로더는 router.py 를 경로로 로드한다(패키지 아님) → 인접 파일도 경로로 로드한다."""
    if mod_name in sys.modules:
        return sys.modules[mod_name]
    spec = importlib.util.spec_from_file_location(mod_name, Path(__file__).with_name(file_name))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    spec.loader.exec_module(mod)
    return mod


_models = _load_sibling("plugin_remote-desktop_models", "models.py")  # 로더가 이미 로드했으면 해당 모듈 사용
svc = _load_sibling("plugin_remote-desktop_service", "service.py")
PluginBase = _models.PluginBase
RemoteAudit, RemoteDevice, RemoteSession = _models.RemoteAudit, _models.RemoteDevice, _models.RemoteSession

logger = logging.getLogger(__name__)
settings = get_settings()
MODULE = "remote-desktop"
_tables_ready = False


# 최초 배포 이후 추가된 열(테이블, 열, DDL 형식). create_all 은 기존 테이블에 열을 추가하지 않는다.
_ADDED_COLUMNS = (("plugin_remote_devices", "install_id", "VARCHAR(64)"),)
# 테이블 준비 직렬화용 트랜잭션 advisory lock 키. 코어·다른 플러그인의 키와 겹치지 않는 임의 상수
_TABLE_LOCK_KEY = 0x72646573  # 'rdes'


def _missing_columns(sync_conn) -> list[tuple[str, str, str]]:
    insp = sa_inspect(sync_conn)
    out = []
    for table, col, ddl in _ADDED_COLUMNS:
        if col not in {c["name"] for c in insp.get_columns(table)}:
            out.append((table, col, ddl))
    return out


async def _ensure_tables() -> None:
    """플러그인 테이블은 코어 init_db 의 대상이 아니다 — 첫 요청 또는 기동 시 1회 준비한다(sample-notes 와 동일한 방식).

    이후에 추가된 열도 여기서 추가한다. 여러 워커가 동시에 실행하므로 PostgreSQL 에서는 트랜잭션 advisory lock 으로
    직렬화한다. 실패하면 준비 완료로 기록하지 않으므로 다음 요청에서 다시 시도한다."""
    global _tables_ready
    if not _tables_ready:
        async with engine.begin() as conn:
            if conn.dialect.name == "postgresql":
                await conn.execute(text("SET LOCAL lock_timeout = '10s'"))
                await conn.execute(text(f"SELECT pg_advisory_xact_lock({_TABLE_LOCK_KEY})"))
            await conn.run_sync(PluginBase.metadata.create_all)
            for table, col, ddl in await conn.run_sync(_missing_columns):
                await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}"))
        _tables_ready = True
    _ensure_reaper()


router = APIRouter(dependencies=[Depends(_ensure_tables)])
POLL_MAX = 25          # 롱폴링 최대 대기(초) — nginx proxy_read_timeout 60s 보다 짧게 설정
POLL_STEP = 1.0
JOIN_FAIL_LIMIT = 10   # 회원 1명이 10분 내에 오류 코드를 이 횟수만큼 입력하면 일시 차단
JOIN_FAIL_WINDOW = timedelta(minutes=10)


# ─── 공통 ───

async def _audit(db: AsyncSession, request: Request | None, action: str, *, session: RemoteSession | None = None,
                 device_id: str | None = None, actor_kind: str = "user", actor_id: str | None = None, **detail) -> None:
    db.add(RemoteAudit(
        action=action,
        session_id=session.id if session else None,
        device_id=device_id or (session.device_id if session else None),
        actor_kind=actor_kind, actor_id=actor_id,
        ip=client_ip(request) if request is not None else "",
        detail=json.dumps(detail, ensure_ascii=False) if detail else "",
    ))


async def _module_on(db: AsyncSession) -> None:
    """익명·호스트 엔드포인트용 모듈 검사(require_module 은 kwargs 의 db 를 참조한다)."""
    @require_module(MODULE)
    async def _check(db=None):  # noqa: ARG001
        return True
    await _check(db=db)


async def _org_name(db: AsyncSession) -> str:
    v = await db.scalar(select(SystemSetting.value).where(SystemSetting.key == "branding.site_name"))
    if v:
        try:
            v = json.loads(v)
        except Exception:
            pass
        if isinstance(v, str) and v.strip():
            return v.strip()
    return settings.app_name


def _livekit_ready() -> None:
    if not lk.is_configured():
        raise HTTPException(503, "원격 데스크톱 중계 서버(LiveKit)가 설정되지 않았습니다")


def _split_cred(raw: str | None) -> tuple[str, str]:
    if not raw or ":" not in raw:
        raise HTTPException(401, "인증 정보가 없습니다")
    a, b = raw.split(":", 1)
    if not a or not b or len(a) > 64 or len(b) > 128:
        raise HTTPException(401, "인증 정보가 올바르지 않습니다")
    return a, b


async def _user_allowed(db: AsyncSession, user_id: str | None) -> bool:
    """세션 요청자·기기 소유자가 이 기능을 계속 사용할 수 있는지 판정한다 — 계정 활성 + 모듈 그룹 권한.
    권한 시스템의 오류는 차단 사유로 보지 않는다(require_module 과 동일한 가용성 원칙)."""
    if not user_id:
        return True  # 코드 입력 전 지원 세션(요청자 없음)
    u = await db.get(User, user_id)
    if u is None or not u.is_active:
        return False
    if u.is_admin:
        return True
    try:
        from app.groups import service as _gs
        return bool(await _gs.user_can_access(db, u.id, MODULE, False))
    except Exception:  # noqa: BLE001
        return True


async def _host_device(db: AsyncSession, cred: str | None) -> RemoteDevice:
    did, secret = _split_cred(cred)
    dev = await db.get(RemoteDevice, did)
    # 기기가 없을 때도 비교를 1회 수행해 응답 시간 차이로 존재 여부가 노출되지 않도록 함
    ok = svc.secret_matches(secret, dev.host_secret_hash if dev else svc.sha256("x"))
    if not dev or not ok or dev.revoked_at is not None:
        raise HTTPException(401, "기기 인증 실패")
    return dev


async def _support_session(db: AsyncSession, cred: str | None) -> RemoteSession:
    sid, secret = _split_cred(cred)
    s = await db.get(RemoteSession, sid)
    ok = svc.secret_matches(secret, s.host_secret_hash if s else svc.sha256("x"))
    if not s or not ok or s.kind != "support":
        raise HTTPException(401, "지원 세션 인증 실패")
    return s


TERMINAL = ("ended", "denied", "expired")
LIVE = ("waiting_code", "pending", "active")


async def _transition(db: AsyncSession, s: RemoteSession, from_status: str | tuple[str, ...], *conds, **values) -> bool:
    """세션 상태를 조건부로 변경한다 — UPDATE ... WHERE id=:id AND status IN (:from) [AND conds].

    그 사이 다른 요청이 상태를 변경하였으면 갱신된 행이 0건이므로 False 를 반환한다(먼저 커밋한 요청이 유효하다).
    PostgreSQL READ COMMITTED 에서는 같은 행을 갱신 중인 트랜잭션의 커밋을 기다린 후 새 값으로 조건을 다시
    평가하므로, 조회 후 덮어쓰는 경쟁이 발생하지 않는다. 어느 경우든 s 는 DB 의 현재 값으로 다시 조회된다."""
    froms = (from_status,) if isinstance(from_status, str) else tuple(from_status)
    res = await db.execute(
        update(RemoteSession)
        .where(RemoteSession.id == s.id, RemoteSession.status.in_(froms), *conds)
        .values(**values)
        .execution_options(synchronize_session=False))
    await db.refresh(s)
    return res.rowcount == 1


async def _expire_if_due(db: AsyncSession, s: RemoteSession, request: Request | None = None) -> None:
    """상태별 만료 시각을 경과한 세션을 정리한다(조회 시마다 + 주기 작업 reap)."""
    if s.status in TERMINAL:
        return
    if svc.expired(s.expires_at):
        prev = s.status
        now = svc.now()
        if prev == "active":
            # 그 사이 하트비트가 연장되었으면 종료하지 않는다
            await _end(db, s, "host_lost", request, actor_kind="system", conds=(RemoteSession.expires_at < now,))
        elif await _transition(db, s, prev, RemoteSession.expires_at < now,
                               status="expired", ended_at=now, end_reason=f"{prev}_timeout", code_hash=None):
            await _audit(db, request, "session.expired", session=s, actor_kind="system", prev=prev)


class EndBody(BaseModel):
    """호스트(데스크톱 앱·지원 프로그램)가 자체 종료할 때의 사유 — 진단용(감사 기록 detail). 선택 항목."""
    reason: str | None = Field(None, max_length=40, pattern=r"^[a-z_]+$")
    detail: str | None = Field(None, max_length=300)


def _client_end(body: EndBody | None) -> dict:
    if not body:
        return {}
    out: dict = {}
    if body.reason:
        out["client_reason"] = body.reason
    if body.detail:
        out["client_detail"] = "".join(ch for ch in body.detail if ch.isprintable())[:300]
    return out


async def _close_room(room: str | None) -> None:
    if room and lk.is_configured():
        try:
            await lk.delete_room(room)  # 방을 닫아 잔여 토큰으로 재접속해도 상대가 없도록 함
        except Exception as e:  # noqa: BLE001 — 종료 여부의 기준은 DB
            logger.warning("remote: LiveKit 방 닫기 실패 %s: %s", room, e)


_ROOMS_KEY = "remote_rooms_to_close"


async def _commit(db: AsyncSession) -> None:
    """커밋한 후 이 트랜잭션에서 종료한 세션의 LiveKit 방을 닫는다.
    방 닫기는 네트워크 왕복이므로 행 잠금을 보유한 상태(커밋 전)로 대기하지 않는다."""
    await db.commit()
    rooms = db.info.pop(_ROOMS_KEY, [])
    for room in rooms:
        await _close_room(room)


async def _end(db: AsyncSession, s: RemoteSession, reason: str, request: Request | None, *,
               actor_kind: str, actor_id: str | None = None, conds: tuple = (), **detail) -> bool:
    """진행 중인 세션을 종료한다(조건부). 이미 종료되었거나 그 사이 다른 요청이 종료하였으면 False.
    방 이름은 전이 후 다시 조회한 값을 사용한다 — 동의와 겹쳐 방이 방금 생성된 경우도 포함된다.
    방은 즉시 닫지 않고 _commit 이 커밋 후에 닫는다(호출부는 db.commit 대신 _commit 을 사용한다)."""
    if s.status in TERMINAL:
        return False
    if not await _transition(db, s, LIVE, *conds, status="ended", ended_at=svc.now(), end_reason=reason, code_hash=None):
        return False
    await _audit(db, request, "session.ended", session=s, actor_kind=actor_kind, actor_id=actor_id, reason=reason, **detail)
    if s.room:
        db.info.setdefault(_ROOMS_KEY, []).append(s.room)
    return True


def _org_domain() -> str:
    """동의 창의 "조직 · 도메인" — 이 워크스페이스 주소의 호스트 이름"""
    try:
        from urllib.parse import urlparse
        return urlparse(settings.app_url).hostname or ""
    except Exception:  # noqa: BLE001
        return ""


def _duration_s(s: RemoteSession) -> int | None:
    st, en = svc.aware(s.started_at), svc.aware(s.ended_at)
    if not st:
        return None
    return int(((en or svc.now()) - st).total_seconds())


def _session_out(s: RemoteSession) -> dict:
    return {
        "id": s.id, "kind": s.kind, "status": s.status, "device_id": s.device_id,
        "requester_name": s.requester_name, "requester_email": s.requester_email or "",
        "duration_s": _duration_s(s),
        "created_at": svc.aware(s.created_at).isoformat() if s.created_at else None,
        "expires_at": svc.aware(s.expires_at).isoformat() if s.expires_at else None,
        "started_at": svc.aware(s.started_at).isoformat() if s.started_at else None,
        "ended_at": svc.aware(s.ended_at).isoformat() if s.ended_at else None,
        "end_reason": s.end_reason,
    }


def _device_out(d: RemoteDevice, owner_name: str = "") -> dict:
    return {
        "id": d.id, "name": d.name, "platform": d.platform, "os_name": d.os_name or "", "owner_id": d.owner_id, "owner_name": owner_name,
        "allow_remote": bool(d.allow_remote), "unattended": bool(d.unattended),
        "online": svc.is_online(d.last_seen_at),
        "last_seen_at": svc.aware(d.last_seen_at).isoformat() if d.last_seen_at else None,
        "revoked": d.revoked_at is not None,
    }


def _issue(s: RemoteSession, *, host: bool, name: str) -> dict:
    """세션당 LiveKit 토큰. 방 이름은 활성화 시 결정한 무작위 값이며, 정체성은 세션에 귀속된다."""
    assert s.room
    if host:
        tok = svc.make_token(svc.host_identity(s.id), name, svc.host_grants(s.room), {"role": "host", "session": s.id})
    else:
        tok = svc.make_token(svc.viewer_identity(s.id), name, svc.viewer_grants(s.room), {"role": "viewer", "session": s.id})
    s.tokens_issued = (s.tokens_issued or 0) + 1
    return {
        "ws_url": lk.get_ws_url(), "token": tok, "room": s.room,
        # 상대 정체성 — 데이터 채널 메시지는 이 정체성에서 송신된 것만 수신한다
        "peer_identity": svc.viewer_identity(s.id) if host else svc.host_identity(s.id),
    }


async def _activate(db: AsyncSession, s: RemoteSession, *, heartbeat: bool = True) -> bool:
    """pending → active 조건부 전이. 그 사이 취소·만료·다른 결정이 먼저 커밋되었으면 False.
    LiveKit 방은 전이를 커밋한 후 _open_room 으로 생성한다(네트워크 왕복 동안 상태를 점유하지 않는다).
    heartbeat=False 는 연결 중에 폴링하지 않는 구버전 지원 프로그램이다 — 하트비트 만료를 적용하지 않고 최대 지속 시간만 적용한다."""
    now = svc.now()
    return await _transition(db, s, "pending", RemoteSession.expires_at >= now,
                             status="active", room=svc.new_room(), started_at=now,
                             expires_at=now + (svc.ACTIVE_HEARTBEAT if heartbeat else svc.ACTIVE_MAX))


async def _open_room(db: AsyncSession, s: RemoteSession) -> None:
    """활성화를 커밋한 후 방을 생성한다. 생성하는 동안 세션이 종료되었으면 방을 다시 닫는다."""
    room = s.room
    if not room or not lk.is_configured():
        return
    try:
        await lk.create_room(room, empty_timeout=60, max_participants=2)
    except Exception as e:  # noqa: BLE001 — auto_create 서버에서는 입장 시 생성됨
        logger.warning("remote: LiveKit 방 만들기 실패 %s: %s", room, e)
    await db.refresh(s)
    if s.status != "active":
        await _close_room(room)


async def _end_if_disallowed(db: AsyncSession, s: RemoteSession, request: Request | None = None) -> None:
    """진행 중(동의 대기 포함) 세션을 유지할 수 없으면 종료한다.
    - active 가 최대 지속 시간(ACTIVE_MAX)을 초과함 — 하트비트로 무기한 연장되지 않게 한다
    - 요청자 계정이 정지·삭제되었거나 모듈 그룹 권한을 상실함"""
    if s.status not in ("pending", "active"):
        return
    st = svc.aware(s.started_at)
    if s.status == "active" and st and svc.now() - st > svc.ACTIVE_MAX:
        await _end(db, s, "max_duration", request, actor_kind="system")
        return
    if not await _user_allowed(db, s.requester_id):
        await _end(db, s, "requester_inactive", request, actor_kind="system")


async def _module_enabled_now(db: AsyncSession) -> bool:
    try:
        await _module_on(db)
        return True
    except HTTPException:
        return False


async def reap(db: AsyncSession) -> int:
    """진행 중인 세션 일괄 정리 — 조회하는 클라이언트가 없어도 만료·권한·모듈 상태를 반영한다.
    모듈이 비활성이면 모두 종료한다. 조건부 전이이므로 여러 워커가 동시에 실행해도 한 번만 처리된다.
    세션마다 커밋하여 행 잠금 시간을 줄이고, LiveKit 방은 커밋 후에 닫는다.
    처리(종료·만료)한 세션 수를 반환한다."""
    on = await _module_enabled_now(db)
    ids = (await db.execute(select(RemoteSession.id).where(RemoteSession.status.in_(LIVE)))).scalars().all()
    await _commit(db)
    n = 0
    for sid in ids:
        s = await db.get(RemoteSession, sid)
        if s is None or s.status in TERMINAL:
            continue
        if not on:
            n += int(await _end(db, s, "module_disabled", None, actor_kind="system"))
        else:
            await _expire_if_due(db, s)
            await _end_if_disallowed(db, s)
            n += int(s.status in TERMINAL)
        await _commit(db)
    return n


_reaper_task: asyncio.Task | None = None


async def _reaper_loop(initial_delay: float) -> None:
    await asyncio.sleep(initial_delay)
    while True:
        try:
            await _ensure_tables()
            async with async_session() as db:
                await reap(db)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001 — 다음 주기에 재시도
            logger.warning("remote: 세션 정리 실패: %s", e)
        await asyncio.sleep(svc.REAP_INTERVAL_S)


def _ensure_reaper(initial_delay: float | None = None) -> None:
    """이 워커의 주기 정리 작업을 시작한다(이미 실행 중이면 유지한다).
    on_startup·on_enable 뿐 아니라 플러그인 API 요청마다(_ensure_tables 의존성) 호출하므로, 모듈이 비활성인 상태로
    기동한 워커도 활성화 이후 첫 요청에서 정리를 시작한다."""
    global _reaper_task
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return  # 이벤트 루프 외부 — 다음 호출에서 재시도
    if _reaper_task is not None and not _reaper_task.done() and _reaper_task.get_loop() is loop:
        return
    try:
        delay = svc.REAP_INTERVAL_S if initial_delay is None else initial_delay
        _reaper_task = loop.create_task(_reaper_loop(delay))
    except RuntimeError:
        pass  # 루프 종료 중


# ─── 플러그인 라이프사이클(app/plugins/sdk.py) ───

async def on_startup(db):  # noqa: ARG001
    """워커 기동 시 주기 정리를 시작한다. 첫 정리는 즉시 백그라운드에서 실행한다 — LiveKit 방 닫기 등의
    네트워크 왕복이 워커 기동을 지연시키지 않도록 여기서 대기하지 않는다(테이블 준비도 정리 작업이 수행한다)."""
    _ensure_reaper(initial_delay=0)


async def on_enable(db):
    await _ensure_tables()
    _ensure_reaper()


async def on_disable(db):
    """모듈을 비활성화하면 진행 중 세션을 모두 종료하고 LiveKit 방을 닫는다."""
    await _ensure_tables()
    rows = (await db.execute(select(RemoteSession).where(RemoteSession.status.in_(LIVE)))).scalars().all()
    for s in rows:
        await _end(db, s, "module_disabled", None, actor_kind="system")
    await _commit(db)


# ─── 계정 삭제(app/plugins/loader.py run_user_delete_hooks) ───

_closing: set[asyncio.Task] = set()


def _user_sessions(user_id: str):
    """이 사용자가 요청하였거나 이 사용자의 기기에 대한 세션"""
    return or_(RemoteSession.requester_id == user_id,
               RemoteSession.device_id.in_(select(RemoteDevice.id).where(RemoteDevice.owner_id == user_id)))


async def user_data_count(db, user_id: str) -> dict[str, int]:
    await _ensure_tables()
    return {
        "plugin_remote_devices.owner_id": int(await db.scalar(
            select(func.count()).select_from(RemoteDevice).where(RemoteDevice.owner_id == user_id)) or 0),
        "plugin_remote_sessions.requester_id": int(await db.scalar(
            select(func.count()).select_from(RemoteSession).where(_user_sessions(user_id))) or 0),
    }


async def on_user_delete(db, user_id: str) -> None:
    """계정 삭제 시 이 사용자의 기기와 접속 기록을 삭제한다. 감사 기록(plugin_remote_audit)은 유지한다.

    코어의 삭제 트랜잭션 안에서 호출되므로 커밋하지 않는다. 진행 중이던 세션의 LiveKit 방은 커밋 후에 닫는다."""
    await _ensure_tables()
    live = (await db.execute(select(RemoteSession.id, RemoteSession.room).where(
        _user_sessions(user_id), RemoteSession.status == "active", RemoteSession.room.is_not(None)))).all()
    await db.execute(delete(RemoteSession).where(_user_sessions(user_id)).execution_options(synchronize_session=False))
    await db.execute(delete(RemoteDevice).where(RemoteDevice.owner_id == user_id)
                     .execution_options(synchronize_session=False))
    if not live:
        return
    loop = asyncio.get_running_loop()

    async def _close_deleted() -> None:
        async with async_session() as fresh:
            left = set((await fresh.execute(select(RemoteSession.id).where(
                RemoteSession.id.in_([r.id for r in live])))).scalars().all())
        for r in live:
            if r.id not in left:  # 삭제가 취소(롤백)된 세션의 방은 닫지 않는다
                await _close_room(r.room)

    def _after_commit(_session) -> None:
        task = loop.create_task(_close_deleted())
        _closing.add(task)
        task.add_done_callback(_closing.discard)

    event.listen(db.sync_session, "after_commit", _after_commit)


# ─── 상태 ───

@router.get("/status")
@require_module(MODULE)
async def remote_status(user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    exe = _support_exe()
    return {
        "livekit": lk.is_configured(),
        "org_name": await _org_name(db),
        "org_domain": _org_domain(),
        "support_download": SUPPORT_DOWNLOAD,
        "support_available": exe.is_file(),
        # 웹 "지원 프로그램 다운로드" 옆 안내 — 실제 파일 크기와 요구 사항(파일이 없으면 버튼 숨김)
        "support_size": exe.stat().st_size if exe.is_file() else None,
        "support_requirements": SUPPORT_REQUIREMENTS,
        "desktop_download": "/api/apps/desktop",
        "code_ttl_s": int(svc.CODE_TTL.total_seconds()),
        "is_admin": bool(user.is_admin),
    }


# ─── 1회성 지원 프로그램 다운로드(익명 — 피지원자는 계정이 없음) ───

SUPPORT_FILE = "remote-support.exe"
SUPPORT_REQUIREMENTS = "Windows 10 이상"
SUPPORT_DOWNLOAD = "/api/plugins/remote-desktop/support/download"


def _support_exe() -> Path:
    """apps/desktop `npm run dist:support` 산출물을 관리자가 이 위치에 배치한다(데스크톱 설치본과 동일한 apps 폴더)."""
    return Path(settings.storage_root) / "apps" / SUPPORT_FILE


@router.get("/support/download")
async def support_download(db: AsyncSession = Depends(get_db)):
    await _module_on(db)
    p = _support_exe()
    if not p.is_file():
        raise HTTPException(404, "지원 프로그램이 아직 업로드되지 않았습니다")
    return FileResponse(p, media_type="application/vnd.microsoft.portable-executable",
                        filename="RemoteSupport.exe", headers={"Cache-Control": "no-cache"})


# ─── 기기(회원) ───

class DeviceRegister(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    platform: str = Field(default="", max_length=32)
    os_name: str = Field(default="", max_length=64)
    #: 앱 설치본 식별자(최초 실행 시 생성한 UUID). 구버전 앱은 전송하지 않는다.
    install_id: str | None = Field(default=None, min_length=8, max_length=64, pattern=r"^[A-Za-z0-9-]+$")
    #: 해지된 기기를 사용자가 직접 다시 활성화할 때만 true. 앱의 자동 재등록(401 이후)은 false 로 전송하며,
    #: 이 경우 해지된 기기는 복원되지 않고 409(device_revoked)를 받는다.
    reenable: bool = False


class DevicePatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    allow_remote: bool | None = None
    unattended: bool | None = None


@router.get("/devices")
@require_module(MODULE)
async def list_devices(request: Request, all: bool = Query(False), user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    q = select(RemoteDevice).where(RemoteDevice.revoked_at.is_(None))
    if all and user.is_admin:
        await ensure_admin(request, db, user)  # 전체 회원의 기기 목록
    else:
        q = q.where(RemoteDevice.owner_id == user.id)
    devs = (await db.execute(q.order_by(RemoteDevice.name))).scalars().all()
    names: dict[str, str] = {}
    if devs:
        rows = (await db.execute(select(User.id, User.display_name, User.username)
                                 .where(User.id.in_({d.owner_id for d in devs})))).all()
        names = {r[0]: (r[1] or r[2]) for r in rows}
    return {"devices": [_device_out(d, names.get(d.owner_id, "")) for d in devs]}


@router.post("/devices", status_code=201)
@require_module(MODULE)
async def register_device(request: Request, body: DeviceRegister, user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """데스크톱 앱이 자신을 등록한다. 호스트 비밀은 이 응답에서 1회만 반환한다(재등록 = 비밀 교체).

    기기 식별: 앱이 install_id 를 전송하면 해당 값으로 찾는다(같은 호스트 이름의 PC 두 대가 서로의 비밀을
    교체하지 않게 한다). 없으면(구버전 앱) 소유자·이름·플랫폼으로 찾는다. 같은 조건의 행이 여럿이면 가장 먼저
    생성된 행을 사용한다(중복 행으로 인해 등록이 500 으로 고착되지 않게 한다).
    해지된 기기는 재등록으로 복원하지 않는다. reenable=false(자동 재등록)이면 409, reenable=true(사용자가
    직접 다시 활성화)이면 새 id 의 기기로 생성하고 원격 허용·무인 접속은 비활성 상태로 시작한다."""
    secret = svc.new_secret()
    mine = RemoteDevice.owner_id == user.id
    legacy = and_(RemoteDevice.install_id.is_(None), RemoteDevice.name == body.name,
                  RemoteDevice.platform == body.platform)
    ident = or_(RemoteDevice.install_id == body.install_id, legacy) if body.install_id else and_(
        RemoteDevice.name == body.name, RemoteDevice.platform == body.platform)

    async def _first(*conds):
        return (await db.execute(select(RemoteDevice).where(mine, *conds)
                                 .order_by(RemoteDevice.created_at, RemoteDevice.id).limit(1))).scalars().first()

    existing = None
    if body.install_id:
        existing = await _first(RemoteDevice.revoked_at.is_(None), RemoteDevice.install_id == body.install_id)
    if existing is None:
        existing = await _first(RemoteDevice.revoked_at.is_(None), legacy if body.install_id else ident)
    revoked = None
    if existing is None:
        revoked = await _first(RemoteDevice.revoked_at.is_not(None), ident)
        if revoked is not None and not body.reenable:
            await _audit(db, request, "device.reregister_refused", device_id=revoked.id, actor_id=user.id,
                         name=body.name, platform=body.platform)
            await _commit(db)
            raise HTTPException(409, {"code": "device_revoked",
                                      "message": "해지된 기기입니다. 데스크톱 앱을 최신 버전으로 업데이트한 후 설정에서 원격 접속 허용을 다시 켜십시오."})
    if existing:
        dev = existing
        dev.host_secret_hash = svc.sha256(secret)
        if body.install_id and not dev.install_id:
            dev.install_id = body.install_id
        if body.os_name:
            dev.os_name = body.os_name
        action = "device.rekeyed"
    else:
        dev = RemoteDevice(owner_id=user.id, name=body.name, platform=body.platform, os_name=body.os_name,
                           install_id=body.install_id, allow_remote=False, unattended=False,
                           host_secret_hash=svc.sha256(secret))
        db.add(dev)
        await db.flush()
        action = "device.reenabled" if revoked is not None else "device.registered"
    await _audit(db, request, action, device_id=dev.id, actor_id=user.id, name=body.name, platform=body.platform,
                 **({"prior_device_id": revoked.id} if revoked is not None else {}))
    await _commit(db)
    return {"device": _device_out(dev, user.display_name or user.username), "host_secret": secret}


async def _my_device(db: AsyncSession, device_id: str, user: User, *, admin_ok: bool,
                     request: Request | None = None) -> RemoteDevice:
    """본인의 기기(admin_ok 이면 관리자에게는 다른 사용자의 기기도 허용). 관리자 권한으로 허용하는 경우에는
    관리자 판정의 단일 진입점(ensure_admin)을 거친다."""
    dev = await db.get(RemoteDevice, device_id)
    if not dev or dev.revoked_at is not None:
        raise HTTPException(404, "기기를 찾을 수 없습니다")
    if dev.owner_id != user.id:
        if not (admin_ok and user.is_admin):
            raise HTTPException(404, "기기를 찾을 수 없습니다")
        await ensure_admin(request, db, user)
    return dev


@router.patch("/devices/{device_id}")
@require_module(MODULE)
async def patch_device(request: Request, device_id: str, body: DevicePatch, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    dev = await _my_device(db, device_id, user, admin_ok=False)  # 설정 변경은 소유자만 가능
    changes = {}
    if body.name is not None and body.name != dev.name:
        clash = await db.scalar(select(func.count()).select_from(RemoteDevice).where(
            RemoteDevice.owner_id == dev.owner_id, RemoteDevice.id != dev.id, RemoteDevice.revoked_at.is_(None),
            RemoteDevice.name == body.name, RemoteDevice.platform == dev.platform))
        if clash:
            raise HTTPException(409, "같은 이름의 기기가 이미 있습니다")
    if body.name is not None:
        dev.name = body.name
        changes["name"] = body.name
    if body.allow_remote is not None:
        dev.allow_remote = body.allow_remote
        changes["allow_remote"] = body.allow_remote
    if body.unattended is not None:
        dev.unattended = body.unattended
        changes["unattended"] = body.unattended
    await _audit(db, request, "device.updated", device_id=dev.id, actor_id=user.id, **changes)
    await _commit(db)
    return {"device": _device_out(dev)}


@router.delete("/devices/{device_id}")
@require_module(MODULE)
async def revoke_device(request: Request, device_id: str, user: User = Depends(get_current_user),
                        db: AsyncSession = Depends(get_db)):
    dev = await _my_device(db, device_id, user, admin_ok=True, request=request)
    dev.revoked_at = svc.now()
    dev.allow_remote = False
    live = (await db.execute(select(RemoteSession).where(
        RemoteSession.device_id == dev.id, RemoteSession.status.in_(("pending", "active"))))).scalars().all()
    for s in live:
        await _end(db, s, "device_revoked", request, actor_kind="user", actor_id=user.id)
    await _audit(db, request, "device.revoked", device_id=dev.id, actor_id=user.id)
    await _commit(db)
    return {"ok": True}


@router.get("/devices/{device_id}/sessions")
@require_module(MODULE)
async def device_sessions(device_id: str, limit: int = Query(3, ge=1, le=50), user: User = Depends(get_current_user),
                          db: AsyncSession = Depends(get_db)):
    """이 기기의 접속 수신 기록(최근 순) — 소유자 전용. 관리자 감사는 /audit."""
    dev = await _my_device(db, device_id, user, admin_ok=False)
    rows = (await db.execute(select(RemoteSession).where(RemoteSession.device_id == dev.id)
                             .order_by(RemoteSession.created_at.desc()).limit(limit))).scalars().all()
    return {"sessions": [_session_out(r) for r in rows]}


@router.post("/devices/{device_id}/connect", status_code=201)
@require_module(MODULE)
@limiter.limit("20/minute")
async def connect_device(request: Request, device_id: str, user: User = Depends(get_current_user),
                         db: AsyncSession = Depends(get_db)):
    """접속 요청 — 소유자 또는 관리자. 호스트(화면 앞 사용자)가 동의해야 연결된다.
    기기 행을 잠근 후 진행 중 세션을 집계하고 생성한다 — 동시 요청 두 건이 모두 pending 을 생성하지 못한다."""
    dev = await _my_device(db, device_id, user, admin_ok=True, request=request)
    dev = (await db.execute(select(RemoteDevice).where(RemoteDevice.id == dev.id).with_for_update()
                            .execution_options(populate_existing=True))).scalars().first()
    if dev is None or dev.revoked_at is not None:
        raise HTTPException(404, "기기를 찾을 수 없습니다")
    if not dev.allow_remote:
        raise HTTPException(409, "이 기기는 원격 접속을 허용하지 않습니다")
    if not svc.is_online(dev.last_seen_at):
        raise HTTPException(409, "기기가 오프라인입니다")
    # 같은 요청자가 다시 요청하면(탭을 닫은 후 재접속 등) 해당 요청자의 이전 세션을 종료하고 새로 생성한다.
    # 뷰어가 없는 세션이 남아 재접속이 "이미 진행 중" 으로 거부되는 것을 방지한다. 다른 사용자의 세션은 계속 차단한다.
    mine_live = (await db.execute(select(RemoteSession).where(
        RemoteSession.device_id == dev.id, RemoteSession.requester_id == user.id,
        RemoteSession.status.in_(("pending", "active"))))).scalars().all()
    for old in mine_live:
        await _end(db, old, "replaced", request, actor_kind="user", actor_id=user.id)
    busy = await db.scalar(select(func.count()).select_from(RemoteSession).where(
        RemoteSession.device_id == dev.id, RemoteSession.status.in_(("pending", "active")),
        RemoteSession.expires_at > svc.now()))
    if busy:
        raise HTTPException(409, "이미 진행 중인 원격 접속이 있습니다")
    s = RemoteSession(kind="device", device_id=dev.id, requester_id=user.id,
                      requester_name=user.display_name or user.username, requester_email=user.email or "", status="pending",
                      expires_at=svc.now() + svc.CONSENT_TTL)
    db.add(s)
    await db.flush()
    await _audit(db, request, "session.requested", session=s, actor_id=user.id,
                 as_admin=bool(user.is_admin and dev.owner_id != user.id))
    await _commit(db)
    return {"session": _session_out(s)}


# ─── 세션(뷰어) ───

async def _viewer_session(db: AsyncSession, session_id: str, user: User, request: Request | None = None) -> RemoteSession:
    s = await db.get(RemoteSession, session_id)
    if not s or (s.requester_id != user.id and not user.is_admin):
        raise HTTPException(404, "세션을 찾을 수 없습니다")
    if s.requester_id != user.id:
        await ensure_admin(request, db, user)  # 다른 사용자의 세션 조회·종료
    return s


@router.get("/sessions/{session_id}")
@require_module(MODULE)
async def get_session(request: Request, session_id: str, token: bool = Query(False),
                      user: User = Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    """뷰어 상태 확인. active 이고 token=1 이면 뷰어 LiveKit 토큰을 반환한다(요청자 본인만)."""
    s = await _viewer_session(db, session_id, user, request)
    await _expire_if_due(db, s, request)
    out: dict = {"session": _session_out(s)}
    if token and s.status == "active":
        if s.requester_id != user.id:
            raise HTTPException(403, "요청자만 화면에 들어갈 수 있습니다")
        _livekit_ready()
        out["livekit"] = _issue(s, host=False, name=user.display_name or user.username)
        await _audit(db, request, "token.viewer", session=s, actor_id=user.id)
    await _commit(db)
    return out


@router.post("/sessions/{session_id}/end")
@require_module(MODULE)
async def end_session_viewer(request: Request, session_id: str, user: User = Depends(get_current_user),
                             db: AsyncSession = Depends(get_db)):
    s = await _viewer_session(db, session_id, user, request)
    await _end(db, s, "viewer_end", request, actor_kind="user", actor_id=user.id)
    await _commit(db)
    return {"session": _session_out(s)}


# ─── 1회성 지원: 회원이 코드 입력 ───

class JoinBody(BaseModel):
    code: str = Field(min_length=9, max_length=20)


@router.post("/support/join", status_code=201)
@require_module(MODULE)
@limiter.limit("20/minute")
async def support_join(request: Request, body: JoinBody, user: User = Depends(get_current_user),
                       db: AsyncSession = Depends(get_db)):
    fails = await db.scalar(select(func.count()).select_from(RemoteAudit).where(
        RemoteAudit.action == "support.join_failed", RemoteAudit.actor_id == user.id,
        RemoteAudit.at > svc.now() - JOIN_FAIL_WINDOW))
    if (fails or 0) >= JOIN_FAIL_LIMIT:
        raise HTTPException(429, "코드 입력을 너무 많이 틀렸습니다. 잠시 후 다시 시도하십시오")
    code = svc.normalize_code(body.code)
    s = None
    if code:
        h = svc.code_hash(code)
        cands = (await db.execute(select(RemoteSession).where(
            RemoteSession.code_hash == h, RemoteSession.kind == "support"))).scalars().all()
        for c in cands:
            if c.code_hash and hmac.compare_digest(c.code_hash, h):
                s = c
    if s is not None:
        await _expire_if_due(db, s, request)
    joined = False
    if s is not None and s.status == "waiting_code":
        # 1회성: 코드 사용 시점에 소모(해시 삭제). 조건부 갱신이므로 같은 코드를 동시에 입력한 두 요청 중
        # 먼저 커밋한 한쪽만 연결되고, 다른 쪽은 만료 응답을 받는다(요청자가 변경되지 않는다).
        now = svc.now()
        joined = await _transition(
            db, s, "waiting_code", RemoteSession.code_hash == h, RemoteSession.expires_at >= now,
            code_hash=None, status="pending", requester_id=user.id,
            requester_name=user.display_name or user.username, requester_email=user.email or "",
            expires_at=now + svc.CONSENT_TTL)
    if not joined:
        reason = "format" if not code else ("no_match" if s is None else "expired")
        burned = await _count_near_miss(db, request, code) if reason == "no_match" else 0
        await _audit(db, request, "support.join_failed", actor_id=user.id, reason=reason,
                     **({"burned_codes": burned} if burned else {}))
        await _commit(db)
        msg = {
            "format": "9자리 숫자가 아닙니다. 코드를 다시 확인하십시오.",
            "no_match": "일치하는 지원 요청이 없습니다. 상대방 화면의 코드와 같은지 확인하십시오.",
            "expired": "만료된 코드입니다. 상대방에게 지원 프로그램에서 새 코드를 받으십시오.",
        }[reason]
        raise HTTPException(422 if reason == "format" else 404, {"code": reason, "message": msg})
    await _audit(db, request, "support.joined", session=s, actor_id=user.id)
    await _commit(db)
    return {"session": _session_out(s)}


async def _count_near_miss(db: AsyncSession, request: Request, code: str | None) -> int:
    """오류 코드가 한 자리만 다른 유효 코드를 대상으로 한 것이면 해당 코드의 실패 횟수를 증가시키고,
    MAX_CODE_ATTEMPTS 에 도달하면 해당 코드를 즉시 폐기한다(소수의 오타는 허용하고, 근접 대입은 차단한다).
    폐기한 코드 수를 반환한다."""
    if not code:
        return 0
    hashes = [svc.code_hash(c) for c in svc.neighbor_codes(code)]
    rows = (await db.execute(select(RemoteSession).where(
        RemoteSession.kind == "support", RemoteSession.status == "waiting_code",
        RemoteSession.code_hash.in_(hashes)))).scalars().all()
    burned = 0
    for r in rows:
        r.code_attempts = (r.code_attempts or 0) + 1
        if r.code_attempts >= svc.MAX_CODE_ATTEMPTS:
            attempts = r.code_attempts
            if await _transition(db, r, "waiting_code", code_hash=None, status="expired", ended_at=svc.now(),
                                 end_reason="code_attempts", code_attempts=attempts):
                await _audit(db, request, "support.code_burned", session=r, actor_kind="system", attempts=attempts)
                burned += 1
    return burned


# ─── 1회성 지원: 포터블 프로그램(익명) ───

@router.post("/support/code", status_code=201)
@limiter.limit("10/hour")
async def support_code(request: Request, db: AsyncSession = Depends(get_db)):
    """지원 프로그램이 접속 코드를 발급받는다. 계정 없음 — IP 당 발급 한도로 제한한다."""
    await _module_on(db)
    _livekit_ready()
    code = svc.new_code()
    secret = svc.new_secret()
    s = RemoteSession(kind="support", code_hash=svc.code_hash(code), host_secret_hash=svc.sha256(secret),
                      status="waiting_code", expires_at=svc.now() + svc.CODE_TTL)
    db.add(s)
    await db.flush()
    await _audit(db, request, "support.code_issued", session=s, actor_kind="support")
    await _commit(db)
    return {"session_id": s.id, "code": svc.format_code(code), "host_secret": secret,
            "expires_at": svc.aware(s.expires_at).isoformat(), "org_name": await _org_name(db), "org_domain": _org_domain()}


async def _wait(db: AsyncSession, check, wait: int):
    """롱폴링 — check() 가 값을 반환하거나 시간이 만료될 때까지 1초 간격으로 재확인한다."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(0, min(wait, POLL_MAX))
    while True:
        res = await check()
        if res is not None or loop.time() >= deadline:
            return res
        await _commit(db)       # 트랜잭션을 종료해야 다음 조회에서 다른 워커의 갱신이 반영된다
        db.expire_all()
        await asyncio.sleep(POLL_STEP)


@router.get("/support/poll")
async def support_poll(request: Request, wait: int = Query(0, ge=0, le=POLL_MAX), since: str = Query(""),
                       x_remote_support: str | None = Header(None), db: AsyncSession = Depends(get_db)):
    """지원 프로그램 상태 롱폴링. since(이전 상태)와 달라지면 즉시 반환한다. active 중에는 하트비트로 동작한다."""
    await _module_on(db)
    s = await _support_session(db, x_remote_support)

    async def check():
        await db.refresh(s)
        await _expire_if_due(db, s, request)
        await _end_if_disallowed(db, s, request)
        if s.status == "active":
            s.expires_at = svc.now() + svc.ACTIVE_HEARTBEAT
        if s.status != since:
            return s
        return None

    await _wait(db, check, wait)
    out = {"session": _session_out(s)}
    if s.status == "pending":
        out["org_name"] = await _org_name(db)
        out["org_domain"] = _org_domain()
    await _commit(db)
    return out


class Decision(BaseModel):
    allow: bool
    #: 연결 중에도 상태를 폴링하는 클라이언트인지 여부. 0.5.6 이하의 지원 프로그램은 전송하지 않으며, 연결 후 폴링을 중지한다.
    heartbeat: bool = False


@router.post("/support/decision")
async def support_decision(request: Request, body: Decision, x_remote_support: str | None = Header(None),
                           db: AsyncSession = Depends(get_db)):
    await _module_on(db)
    s = await _support_session(db, x_remote_support)
    await _expire_if_due(db, s, request)
    if s.status != "pending":
        await _commit(db)
        raise HTTPException(409, "동의를 기다리는 요청이 없습니다")
    if not body.allow:
        if not await _transition(db, s, "pending", status="denied", ended_at=svc.now(), end_reason="denied"):
            await _commit(db)
            raise HTTPException(409, "동의를 기다리는 요청이 없습니다")
        await _audit(db, request, "session.denied", session=s, actor_kind="support")
        await _commit(db)
        return {"session": _session_out(s)}
    _livekit_ready()
    if not await _activate(db, s, heartbeat=body.heartbeat):
        await _commit(db)
        raise HTTPException(409, "요청이 취소되었거나 만료되었습니다")
    lkinfo = _issue(s, host=True, name="지원 대상")
    await _audit(db, request, "session.approved", session=s, actor_kind="support")
    await _commit(db)
    await _open_room(db, s)
    return {"session": _session_out(s), "livekit": lkinfo}


@router.post("/support/end")
async def support_end(request: Request, x_remote_support: str | None = Header(None),
                      body: EndBody | None = Body(None), db: AsyncSession = Depends(get_db)):
    """지원 프로그램 종료 또는 [끊기] — 코드·세션 모두 무효화."""
    await _module_on(db)
    s = await _support_session(db, x_remote_support)
    closed = False
    if s.status in ("waiting_code", "pending"):
        prev = s.status
        closed = await _transition(db, s, prev, code_hash=None, status="expired" if prev == "waiting_code" else "denied",
                                   ended_at=svc.now(), end_reason="host_closed")
        if closed:
            await _audit(db, request, "support.closed", session=s, actor_kind="support")
    if not closed:
        # 그 사이 pending → active 로 전이되었으면 여기서 종료한다(이미 종료되었으면 변경하지 않는다)
        await _end(db, s, "host_end", request, actor_kind="support", **_client_end(body))
    await _commit(db)
    return {"session": _session_out(s)}


# ─── 내 기기 호스트(데스크톱 앱) ───

@router.get("/host/poll")
async def host_poll(request: Request, wait: int = Query(0, ge=0, le=POLL_MAX), known: str = Query(""),
                    x_remote_host: str | None = Header(None), db: AsyncSession = Depends(get_db)):
    """호스트 롱폴링 — 동의 대기 요청과 진행 중 세션. known(쉼표로 연결한 "id:status")와 달라지면 즉시 반환한다.

    호출 시마다 기기의 last_seen 과 active 세션 하트비트를 갱신한다.
    앱이 알고 있는 active 세션이 종료되었으면 종료만 먼저 알리고 대기 요청은 다음 폴링에서 전달한다. 이전 버전의 앱(0.5.6)은 새 요청을
    먼저 처리하므로, 같은 요청자의 재접속을 방금 종료된 세션 때문에 "진행 중"으로 거부한다.
    """
    await _module_on(db)
    dev = await _host_device(db, x_remote_host)
    if not await _user_allowed(db, dev.owner_id):
        # 소유자 계정이 정지·삭제되었거나 권한을 상실함 — 진행 중 세션을 종료한다(앱은 403 을 받으면 중지한다)
        rows = (await db.execute(select(RemoteSession).where(
            RemoteSession.device_id == dev.id, RemoteSession.status.in_(LIVE)))).scalars().all()
        for s in rows:
            await _end(db, s, "owner_inactive", request, actor_kind="system")
        await _commit(db)
        raise HTTPException(403, "기기 소유자가 원격 데스크톱을 사용할 수 없는 상태입니다")
    known_set = set(filter(None, known.split(",")))

    async def snapshot():
        await db.refresh(dev)
        dev.last_seen_at = svc.now()
        rows = (await db.execute(select(RemoteSession).where(
            RemoteSession.device_id == dev.id, RemoteSession.status.in_(("pending", "active"))))).scalars().all()
        live = []
        for s in rows:
            await db.refresh(s)
            await _expire_if_due(db, s, request)
            await _end_if_disallowed(db, s, request)
            if s.status == "active":
                s.expires_at = svc.now() + svc.ACTIVE_HEARTBEAT
            if s.status in ("pending", "active"):
                live.append(s)
        return live

    async def check():
        live = await snapshot()
        cur = {f"{s.id}:{s.status}" for s in live}
        return live if cur != known_set else None

    live = await _wait(db, check, wait)
    if live is None:
        live = await snapshot()
    active = {f"{s.id}:active" for s in live if s.status == "active"}
    if any(k.endswith(":active") and k not in active for k in known_set):
        live = [s for s in live if s.status != "pending"]
    sessions = []
    for s in live:
        d = _session_out(s)
        # 무인 접속: 소유자 본인 요청 + 서버 설정(unattended) — 앱도 자체 설정을 재확인한다
        d["auto_allow"] = bool(s.status == "pending" and s.requester_id == dev.owner_id and bool(dev.unattended))
        d["requester_is_owner"] = s.requester_id == dev.owner_id
        sessions.append(d)
    out = {"device": _device_out(dev), "sessions": sessions, "org_name": await _org_name(db), "org_domain": _org_domain()}
    await _commit(db)
    return out


async def _host_session(db: AsyncSession, dev: RemoteDevice, session_id: str) -> RemoteSession:
    s = await db.get(RemoteSession, session_id)
    if not s or s.device_id != dev.id:
        raise HTTPException(404, "세션을 찾을 수 없습니다")
    return s


@router.post("/host/sessions/{session_id}/decision")
async def host_decision(request: Request, session_id: str, body: Decision,
                        x_remote_host: str | None = Header(None), db: AsyncSession = Depends(get_db)):
    await _module_on(db)
    dev = await _host_device(db, x_remote_host)
    s = await _host_session(db, dev, session_id)
    await _expire_if_due(db, s, request)
    if s.status != "pending":
        await _commit(db)
        raise HTTPException(409, "동의를 기다리는 요청이 없습니다")
    # 기기 행을 잠근다 — 같은 기기의 두 요청을 동시에 허용하여 active 가 두 건 생성되는 것을 방지한다
    dev = (await db.execute(select(RemoteDevice).where(RemoteDevice.id == dev.id).with_for_update()
                            .execution_options(populate_existing=True))).scalars().first()
    busy = await db.scalar(select(func.count()).select_from(RemoteSession).where(
        RemoteSession.device_id == dev.id, RemoteSession.id != s.id, RemoteSession.status == "active",
        RemoteSession.expires_at > svc.now()))
    reason = "denied"
    if not dev.allow_remote:
        body = Decision(allow=False)
    if busy:
        body, reason = Decision(allow=False), "busy"
    if not body.allow:
        if not await _transition(db, s, "pending", status="denied", ended_at=svc.now(), end_reason=reason):
            await _commit(db)
            raise HTTPException(409, "동의를 기다리는 요청이 없습니다")
        await _audit(db, request, "session.denied", session=s, actor_kind="host", **({"reason": reason} if busy else {}))
        await _commit(db)
        if busy:
            raise HTTPException(409, "이미 진행 중인 원격 접속이 있습니다")
        return {"session": _session_out(s)}
    _livekit_ready()
    if not await _activate(db, s):
        await _commit(db)
        raise HTTPException(409, "요청이 취소되었거나 만료되었습니다")
    lkinfo = _issue(s, host=True, name=dev.name)
    await _audit(db, request, "session.approved", session=s, actor_kind="host")
    await _commit(db)
    await _open_room(db, s)
    return {"session": _session_out(s), "livekit": lkinfo}


@router.post("/host/sessions/{session_id}/end")
async def host_end(request: Request, session_id: str, x_remote_host: str | None = Header(None),
                   body: EndBody | None = Body(None), db: AsyncSession = Depends(get_db)):
    await _module_on(db)
    dev = await _host_device(db, x_remote_host)
    s = await _host_session(db, dev, session_id)
    await _end(db, s, "host_end", request, actor_kind="host", **_client_end(body))
    await _commit(db)
    return {"session": _session_out(s)}


# ─── 감사(관리자) ───

@router.get("/audit")
@require_module(MODULE)
async def audit_log(session_id: str | None = None, limit: int = Query(200, ge=1, le=1000),
                    user: User = Depends(require_admin), db: AsyncSession = Depends(get_db)):
    q = select(RemoteAudit).order_by(RemoteAudit.at.desc()).limit(limit)
    if session_id:
        q = q.where(RemoteAudit.session_id == session_id)
    rows = (await db.execute(q)).scalars().all()
    return {"events": [{
        "at": svc.aware(r.at).isoformat(), "action": r.action, "session_id": r.session_id, "device_id": r.device_id,
        "actor_kind": r.actor_kind, "actor_id": r.actor_id, "ip": r.ip,
        "detail": json.loads(r.detail) if r.detail else {},
    } for r in rows]}
