"""SCIM 내보내기 동기화 — 대상별 대조(reconciliation).

한 번의 동기화(sync_target):
  1. 범위 안 사용자(활성 사용자 전체 또는 선택 그룹의 활성 구성원)마다 전송 내용을 만들고 해시를 낸다.
     - 대응표의 마지막 해시와 같으면 생략한다.
     - 대응이 없으면 userName 필터로 원격에 이미 있는지 먼저 찾아 연결(adopt)하고, 없을 때만 POST 한다.
       POST 가 409 이면 다시 찾아 연결한다.
     - 대응이 있으면 PUT(405·501 이면 PATCH replace). 404 이면 대응을 버리고 다시 만든다.
  2. 대응은 있는데 범위를 벗어난 사용자(정지·삭제·범위 제외)는 deactivate_on_remove 에 따라
     PATCH active=false 또는 DELETE 한다.
  3. push_groups 가 켜져 있으면 그룹을 같은 방식으로 맞춘다. 구성원은 이 대상에 활성으로 대응된
     사용자만 넣는다. 범위를 벗어난 그룹은 이쪽에서 만든 것만 DELETE 하고, 연결(adopt)한 것은 대응만 버린다.
  4. 대상의 마지막 실행 시각·상태·건수·최근 오류(20건)를 남긴다.

주기 루프(run_scim_loop): 20초마다 깨어 한 워커만(job lock) 판단한다. 대상의 마지막 실행이 15분 넘었거나,
변경 훅이 남긴 표시(scim:dirty)·수동 요청이 있으면 실행한다. 실행 자체는 별도 락(scim:run)으로 겹치지 않게 한다.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
from datetime import datetime, timedelta, timezone
from typing import Any

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User
from app.groups.models import Group, GroupMember
from app.scim_push import guard
from app.scim_push.client import (
    GROUP_SCHEMA,
    USER_SCHEMA,
    ScimClient,
    ScimConflict,
    ScimError,
    ScimNotFound,
)
from app.scim_push.models import ScimGroupMap, ScimTarget, ScimUserMap

logger = logging.getLogger(__name__)

FULL_INTERVAL = timedelta(minutes=15)
TICK_SECONDS = 20
RUN_LOCK = "scim:run"
RUN_LOCK_TTL = 1800
DIRTY_KEY = "scim:dirty"
MANUAL_KEY = "scim:manual"   # Redis SET — 수동 동기화를 요청한 대상 id
RECENT_ERRORS_MAX = 20


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def _hash(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def load_ids(text: str | None) -> list[str]:
    try:
        v = json.loads(text or "[]")
    except ValueError:
        return []
    return [str(x) for x in v if isinstance(x, (str, int))] if isinstance(v, list) else []


# ── 전송 내용 ─────────────────────────────────────────────
def user_payload(u: User, active: bool = True) -> dict:
    display = (u.display_name or "").strip() or u.username
    p: dict[str, Any] = {
        "schemas": [USER_SCHEMA],
        "userName": u.username,
        "externalId": u.id,
        "displayName": display,
        "name": {"formatted": display},
        "active": bool(active),
    }
    if u.email:
        p["emails"] = [{"value": u.email, "primary": True, "type": "work"}]
    return p


def group_payload(g: Group, member_remote_ids: list[str]) -> dict:
    return {
        "schemas": [GROUP_SCHEMA],
        "displayName": g.name,
        "externalId": g.id,
        "members": [{"value": rid} for rid in sorted(set(member_remote_ids))],
    }


# ── 범위 ─────────────────────────────────────────────
async def users_in_scope(db: AsyncSession, target: ScimTarget) -> list[User]:
    q = select(User).where(User.is_active == True)  # noqa: E712
    if target.scope == "groups":
        gids = load_ids(target.group_ids)
        if not gids:
            return []
        sub = select(GroupMember.user_id).where(GroupMember.group_id.in_(gids))
        q = q.where(User.id.in_(sub))
    return list((await db.execute(q.order_by(User.username))).scalars().all())


async def groups_in_scope(db: AsyncSession, target: ScimTarget) -> list[Group]:
    if not target.push_groups:
        return []
    q = select(Group)
    if target.scope == "groups":
        gids = load_ids(target.group_ids)
        if not gids:
            return []
        q = q.where(Group.id.in_(gids))
    return list((await db.execute(q.order_by(Group.name))).scalars().all())


# ── 한 대상 동기화 ─────────────────────────────────────────
class _Run:
    def __init__(self) -> None:
        self.counts = {"created": 0, "adopted": 0, "updated": 0, "skipped": 0,
                       "deactivated": 0, "deleted": 0, "failed": 0,
                       "groups_created": 0, "groups_updated": 0, "groups_deleted": 0, "groups_failed": 0}
        self.errors: list[dict] = []

    def error(self, kind: str, ref: str, message: str) -> None:
        self.errors.append({"at": _now().isoformat(), "kind": kind, "ref": ref, "message": message[:500]})


def _decrypt_token(target: ScimTarget) -> str:
    if not target.token_enc:
        return ""
    from app.mail.crypto import decrypt_password
    return decrypt_password(target.token_enc)


async def open_client(target: ScimTarget, transport: httpx.AsyncBaseTransport | None = None) -> ScimClient:
    """주소 검사(SSRF)를 통과해야 클라이언트를 만든다. 실패는 guard.TargetUrlError."""
    norm, pin_ip = await guard.check_target(target.base_url)
    return ScimClient(norm, _decrypt_token(target), pin_ip=pin_ip, transport=transport)


async def _push_user(client: ScimClient, m: ScimUserMap, u: User, payload: dict, run: _Run) -> None:
    """대응 m 에 맞춰 사용자를 만들거나 고친다. 성공하면 m 을 갱신한다."""
    if m.remote_id:
        try:
            await client.replace_user(m.remote_id, payload)
            run.counts["updated"] += 1
            return
        except ScimNotFound:
            m.remote_id = None  # 원격에서 지워졌다 — 다시 만든다
    found = await client.find_user(u.username)
    if found:
        m.remote_id = str(found["id"])
        m.adopted = True
        await client.replace_user(m.remote_id, payload)
        run.counts["adopted"] += 1
        return
    try:
        m.remote_id = await client.create_user(payload)
        m.adopted = False
        run.counts["created"] += 1
    except ScimConflict:
        found = await client.find_user(u.username)
        if not found:
            raise
        m.remote_id = str(found["id"])
        m.adopted = True
        await client.replace_user(m.remote_id, payload)
        run.counts["adopted"] += 1


async def _push_group(client: ScimClient, m: ScimGroupMap, g: Group, payload: dict, run: _Run) -> None:
    if m.remote_id:
        try:
            await client.update_group(m.remote_id, payload)
            run.counts["groups_updated"] += 1
            return
        except ScimNotFound:
            m.remote_id = None
    found = await client.find_group(g.name)
    if found:
        m.remote_id = str(found["id"])
        m.adopted = True
        await client.update_group(m.remote_id, payload)
        run.counts["groups_updated"] += 1
        return
    try:
        m.remote_id = await client.create_group(payload)
        m.adopted = False
        run.counts["groups_created"] += 1
    except ScimConflict:
        found = await client.find_group(g.name)
        if not found:
            raise
        m.remote_id = str(found["id"])
        m.adopted = True
        await client.update_group(m.remote_id, payload)
        run.counts["groups_updated"] += 1


async def _sync_users(db: AsyncSession, client: ScimClient, target: ScimTarget, run: _Run) -> dict[str, ScimUserMap]:
    desired = await users_in_scope(db, target)
    desired_ids = {u.id for u in desired}
    maps = {m.user_id: m for m in (await db.execute(
        select(ScimUserMap).where(ScimUserMap.target_id == target.id))).scalars().all()}

    for u in desired:
        payload = user_payload(u, active=True)
        h = _hash(payload)
        m = maps.get(u.id)
        if m and m.remote_id and m.last_hash == h and m.remote_active:
            run.counts["skipped"] += 1
            continue
        if m is None:
            m = ScimUserMap(target_id=target.id, user_id=u.id)
            db.add(m)
            maps[u.id] = m
        m.username = u.username
        try:
            await _push_user(client, m, u, payload, run)
            m.last_hash = h
            m.remote_active = True
            m.last_pushed_at = _now()
            m.last_error = None
            m.last_error_at = None
        except ScimError as e:
            m.last_error = e.message[:1000]
            m.last_error_at = _now()
            run.counts["failed"] += 1
            run.error("user", u.username, e.message)

    # 범위를 벗어난 대응 — 정지·삭제·범위 제외
    for uid, m in list(maps.items()):
        if uid in desired_ids:
            continue
        if not m.remote_id:
            await db.delete(m)
            maps.pop(uid, None)
            continue
        ref = m.username or uid
        try:
            if target.deactivate_on_remove:
                if not m.remote_active:
                    run.counts["skipped"] += 1
                    continue
                try:
                    await client.deactivate_user(m.remote_id)
                except ScimNotFound:
                    await db.delete(m)
                    maps.pop(uid, None)
                    continue
                m.remote_active = False
                m.last_hash = None
                m.last_pushed_at = _now()
                m.last_error = None
                m.last_error_at = None
                run.counts["deactivated"] += 1
            else:
                await client.delete_user(m.remote_id)
                await db.delete(m)
                maps.pop(uid, None)
                run.counts["deleted"] += 1
        except ScimError as e:
            m.last_error = e.message[:1000]
            m.last_error_at = _now()
            run.counts["failed"] += 1
            run.error("user", ref, e.message)
    return maps


async def _sync_groups(db: AsyncSession, client: ScimClient, target: ScimTarget,
                       user_maps: dict[str, ScimUserMap], run: _Run) -> None:
    desired = await groups_in_scope(db, target)
    desired_ids = {g.id for g in desired}
    maps = {m.group_id: m for m in (await db.execute(
        select(ScimGroupMap).where(ScimGroupMap.target_id == target.id))).scalars().all()}

    members_by_group: dict[str, list[str]] = {}
    if desired:
        rows = (await db.execute(
            select(GroupMember.group_id, GroupMember.user_id).where(GroupMember.group_id.in_(desired_ids))
        )).all()
        for gid, uid in rows:
            um = user_maps.get(uid)
            if um is not None and um.remote_id and um.remote_active:
                members_by_group.setdefault(gid, []).append(um.remote_id)

    for g in desired:
        payload = group_payload(g, members_by_group.get(g.id, []))
        h = _hash(payload)
        m = maps.get(g.id)
        if m and m.remote_id and m.last_hash == h:
            continue
        if m is None:
            m = ScimGroupMap(target_id=target.id, group_id=g.id)
            db.add(m)
            maps[g.id] = m
        m.name = g.name
        try:
            await _push_group(client, m, g, payload, run)
            m.last_hash = h
            m.last_pushed_at = _now()
            m.last_error = None
            m.last_error_at = None
        except ScimError as e:
            m.last_error = e.message[:1000]
            m.last_error_at = _now()
            run.counts["groups_failed"] += 1
            run.error("group", g.name, e.message)

    for gid, m in list(maps.items()):
        if gid in desired_ids:
            continue
        try:
            if m.remote_id and not m.adopted:
                await client.delete_group(m.remote_id)
                run.counts["groups_deleted"] += 1
            await db.delete(m)
        except ScimError as e:
            m.last_error = e.message[:1000]
            m.last_error_at = _now()
            run.counts["groups_failed"] += 1
            run.error("group", m.name or gid, e.message)


def _finish(target: ScimTarget, run: _Run, fatal: str | None) -> dict:
    target.last_run_at = _now()
    failed = run.counts["failed"] + run.counts["groups_failed"]
    if fatal:
        target.last_status = "error"
        target.last_error = fatal[:1000]
    elif failed:
        target.last_status = "partial"
        target.last_error = run.errors[-1]["message"] if run.errors else None
    else:
        target.last_status = "ok"
        target.last_error = None
    target.last_counts = json.dumps(run.counts)
    if run.errors:
        try:
            prev = json.loads(target.recent_errors or "[]")
            if not isinstance(prev, list):
                prev = []
        except ValueError:
            prev = []
        target.recent_errors = json.dumps((prev + run.errors)[-RECENT_ERRORS_MAX:], ensure_ascii=False)
    return {"status": target.last_status, "counts": run.counts, "error": target.last_error}


async def sync_target(db: AsyncSession, target: ScimTarget,
                      transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """대상 하나를 맞춘다. 결과(status·counts·error)를 돌려주고 대상·대응표를 커밋한다."""
    run = _Run()
    fatal: str | None = None
    try:
        client = await open_client(target, transport)
    except guard.TargetUrlError as e:
        fatal = str(e)
        run.error("target", target.name, fatal)
        result = _finish(target, run, fatal)
        await db.commit()
        return result
    except Exception as e:  # noqa: BLE001 — 토큰 복호화 실패 등
        fatal = f"대상을 열지 못했습니다: {e.__class__.__name__}"
        run.error("target", target.name, fatal)
        result = _finish(target, run, fatal)
        await db.commit()
        return result
    try:
        async with client:
            user_maps = await _sync_users(db, client, target, run)
            await db.flush()
            await _sync_groups(db, client, target, user_maps, run)
    except ScimError as e:
        fatal = e.message
        run.error("target", target.name, fatal)
    except Exception as e:  # noqa: BLE001 — 한 대상의 예외가 루프를 멈추지 않게
        logger.exception("[scim] 대상 %s 동기화 중 예외", target.id)
        fatal = f"동기화 중 예외: {e.__class__.__name__}"
        run.error("target", target.name, fatal)
    result = _finish(target, run, fatal)
    await db.commit()
    return result


async def delete_target_maps(db: AsyncSession, target_id: str) -> None:
    await db.execute(delete(ScimUserMap).where(ScimUserMap.target_id == target_id))
    await db.execute(delete(ScimGroupMap).where(ScimGroupMap.target_id == target_id))


async def check_connection(target: ScimTarget, transport: httpx.AsyncBaseTransport | None = None) -> dict:
    """GET /ServiceProviderConfig → GET /Users?count=1. 각 단계의 성공 여부와 오류를 돌려준다."""
    steps: list[dict] = []
    try:
        client = await open_client(target, transport)
    except guard.TargetUrlError as e:
        return {"ok": False, "steps": steps, "error": str(e)}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "steps": steps, "error": f"대상을 열지 못했습니다: {e.__class__.__name__}"}
    async with client:
        try:
            spc = await client.service_provider_config()
            info = {}
            if isinstance(spc, dict):
                for k in ("patch", "filter", "bulk"):
                    v = spc.get(k)
                    if isinstance(v, dict) and "supported" in v:
                        info[k] = bool(v["supported"])
            steps.append({"step": "service_provider_config", "ok": True, "info": info})
        except ScimError as e:
            steps.append({"step": "service_provider_config", "ok": False, "error": e.message})
            return {"ok": False, "steps": steps, "error": e.message}
        try:
            data = await client.list_users(1)
            total = data.get("totalResults") if isinstance(data, dict) else None
            steps.append({"step": "users", "ok": True, "info": {"total": total}})
        except ScimError as e:
            steps.append({"step": "users", "ok": False, "error": e.message})
            return {"ok": False, "steps": steps, "error": e.message}
    return {"ok": True, "steps": steps, "error": None}


# ── 실행·주기 루프 ─────────────────────────────────────────
async def run_targets(target_ids: list[str]) -> None:
    """지정 대상을 차례로 맞춘다(각자 새 세션). 호출자가 RUN_LOCK 을 잡고 부른다."""
    from app.db.session import async_session
    for tid in target_ids:
        try:
            async with async_session() as db:
                t = await db.get(ScimTarget, tid)
                if t is None:
                    continue
                res = await sync_target(db, t)
                logger.info("[scim] 대상 %s 동기화 %s %s", t.name, res["status"], res["counts"])
        except Exception:  # noqa: BLE001
            logger.exception("[scim] 대상 %s 동기화 실패", tid)


async def is_running() -> bool:
    try:
        from app.chat.redis_client import get_redis
        from app.jobs.lock import lock_key
        return bool(await (await get_redis()).exists(lock_key(RUN_LOCK)))
    except Exception:  # noqa: BLE001
        return False


async def request_sync(target_id: str | None = None) -> None:
    """다음 주기(20초 안)에 동기화하도록 표시한다. target_id 가 있으면 그 대상만 수동 실행 대상으로."""
    from app.chat.redis_client import get_redis
    r = await get_redis()
    if target_id:
        await r.sadd(MANUAL_KEY, target_id)
        await r.expire(MANUAL_KEY, 3600)
    else:
        await r.set(DIRTY_KEY, "1", ex=3600)


async def _take_flags() -> tuple[bool, set[str]]:
    from app.chat.redis_client import get_redis
    r = await get_redis()
    async with r.pipeline(transaction=True) as p:
        p.get(DIRTY_KEY)
        p.delete(DIRTY_KEY)
        p.smembers(MANUAL_KEY)
        p.delete(MANUAL_KEY)
        dirty, _d1, manual, _d2 = await p.execute()
    return bool(dirty), {str(x) for x in (manual or [])}


async def _restore_flags(dirty: bool, manual: set[str]) -> None:
    try:
        if dirty:
            await request_sync(None)
        for tid in manual:
            await request_sync(tid)
    except Exception:  # noqa: BLE001
        pass


async def _tick() -> None:
    from app.db.session import async_session
    from app.jobs.lock import release, try_acquire

    if not await try_acquire("scim:tick", ttl=TICK_SECONDS - 2):
        return
    async with async_session() as db:
        targets = list((await db.execute(select(ScimTarget).where(ScimTarget.enabled == True))).scalars().all())  # noqa: E712
    if not targets:
        # 대상이 없으면 표시만 비운다
        await _take_flags()
        return
    dirty, manual = await _take_flags()
    now = _now()
    due = [t.id for t in targets
           if dirty or t.id in manual or t.last_run_at is None or now - _aware(t.last_run_at) >= FULL_INTERVAL]
    if not due:
        return
    if not await try_acquire(RUN_LOCK, ttl=RUN_LOCK_TTL):
        await _restore_flags(dirty, manual)  # 실행 중이면 다음 주기로 미룬다
        return
    try:
        await run_targets(due)
    finally:
        await release(RUN_LOCK)


async def run_scim_loop() -> None:
    """워커마다 기동한다(app/zones.py 의 LOOPS). 판단·실행은 락을 획득한 한 워커만 수행한다.

    변경 훅(hooks.install)도 여기서 설치한다. 루프와 훅의 등록 조건이 구역 표 한 곳에서 결정된다.
    """
    from app.scim_push import hooks

    hooks.install()
    await asyncio.sleep(45)
    while True:
        try:
            await _tick()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("[scim] 주기 확인 실패: %s", e)
        await asyncio.sleep(TICK_SECONDS)
