"""감사 기록 위변조 탐지 — 봉인 순서 해시 체인(감사 68).

audit_logs 는 앱의 DB 계정이 UPDATE·DELETE 권한을 가진 일반 테이블이다. 같은 계정이 테이블의 소유자이므로 권한 회수나
트리거로는 방지할 수 없다. 방지하는 대신 **수정하거나 삭제하면 드러나게** 한다.

봉인(seal_pending)
  봉인되지 않은 행(chain_hash 가 없음)을 created_at·id 순으로 조회하여 seq(봉인 순번)를 부여하고
    chain_hash = HMAC-SHA256(키, prev_hash + "\\n" + 정규화한 행)
  을 저장한다. prev_hash 는 직전 봉인 행의 chain_hash 이다. 키는 SECRET_KEY 에서 파생하므로 DB 만 획득한 공격자는
  해시를 다시 계산할 수 없다(백엔드 실행 권한까지 획득한 경우는 본 기능의 범위 밖이다). 행을 추가하는 쪽
  (audit.log_action·stage_action)은 변경하지 않는다 — 본 작업의 트랜잭션에 직렬화 잠금을 추가하지 않기 위함이다.
  1분마다 한 워커가 수행한다. 한 주기의 처리량을 제한하므로, 기록이 많은 설치에서는 업데이트 후 기존 행의 봉인이
  여러 주기에 걸쳐 진행된다(SEAL_BATCH × SEAL_BATCHES_PER_RUN 행/분).

한계
  - 아직 봉인되지 않은 행(최근 1분)과, 체인의 끝부분을 봉인 열까지 비운 뒤 수정한 경우는 DB 만으로 판별할 수 없다.
    봉인할 때마다 체인의 끝(seq·chain_hash)을 애플리케이션 로그에 남기므로, 로그를 외부에 수집하여 대조한다.
  - SECRET_KEY 를 변경하면 변경 전의 행이 모두 불일치로 보고된다.

보관 정리
  정책에 따라 삭제하는 행(AI 감사 1~3년, app/ai/ops_retention.py)은 삭제 전에 seq 범위를 audit.retention_purge 행으로
  남긴다. 범위에는 같은 키로 생성한 MAC(details.mac)을 포함하고, 검증은 MAC 이 일치하는 정리 기록의 범위에 있는 빈
  seq 만 정상 정리로 판정한다. 삭제는 기록한 범위(seq <= 기록 시점의 최댓값)와 미봉인 행으로 한정한다 — 기록과 삭제
  사이에 봉인된 행이 범위 밖의 빈칸이 되는 오탐을 방지한다.

검증(verify)
  - 행 무결성: 저장된 prev_hash 로 다시 계산한 chain_hash 가 일치하는지(내용 변조)
  - 연속성: prev_hash 가 직전 봉인 행의 chain_hash 와 같은지, 빈 seq 가 정리 기록으로 설명되는지(삭제)
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
from bisect import bisect_right
from datetime import datetime, timezone

from sqlalchemy import bindparam, func, or_, select, text, update

logger = logging.getLogger(__name__)

GENESIS = "0" * 64
LOCK_NAME = "audit:chain-seal"
# 봉인 트랜잭션의 PostgreSQL advisory lock 키 — Redis 락은 봉인이 TTL 보다 오래 걸리면 만료되므로 별도로 배타를 보장한다
SEAL_LOCK_KEY = 0x6A77_6175
SEAL_INTERVAL = 60
SEAL_BATCH = 2000
SEAL_BATCHES_PER_RUN = 20
PURGE_ACTION = "audit.retention_purge"
PURGE_RANGES_PER_ROW = 2000


def _key() -> bytes:
    from app.config import get_settings

    secret = (get_settings().secret_key or "").encode()
    return hmac.new(secret, b"jw-audit-chain-v1", hashlib.sha256).digest()


def _ts(d: datetime | None) -> str:
    if d is None:
        return ""
    if d.tzinfo is None:
        d = d.replace(tzinfo=timezone.utc)
    return d.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _columns():
    from app.db.models import AuditLog as A

    return (A.id, A.actor_id, A.action, A.resource_type, A.resource_id, A.details, A.ip_address, A.created_at)


def row_hash(key: bytes, prev_hash: str, seq: int, row) -> str:
    """row: _columns() 순서의 값을 가진 행. 해시 대상은 봉인 순번과 행의 모든 내용 열이다."""
    body = json.dumps(
        [int(seq), row.id, row.actor_id, row.action, row.resource_type, row.resource_id, row.details,
         row.ip_address, _ts(row.created_at)],
        ensure_ascii=False, separators=(",", ":"),
    ).encode("utf-8")
    return hmac.new(key, (prev_hash or GENESIS).encode() + b"\n" + body, hashlib.sha256).hexdigest()


async def seal_pending(db, *, limit: int = SEAL_BATCH) -> int:
    """봉인되지 않은 행에 순번과 체인 해시를 부여하고 커밋한다. 봉인한 행 수를 반환한다."""
    from app.db.models import AuditLog

    if db.get_bind().dialect.name == "postgresql":
        if not await db.scalar(text("SELECT pg_try_advisory_xact_lock(:k)"), {"k": SEAL_LOCK_KEY}):
            await db.rollback()
            return 0
    head = (await db.execute(
        select(AuditLog.seq, AuditLog.chain_hash).where(AuditLog.seq.isnot(None))
        .order_by(AuditLog.seq.desc()).limit(1)
    )).first()
    seq, prev = (int(head[0]), head[1]) if head else (0, GENESIS)
    rows = (await db.execute(
        select(*_columns()).where(AuditLog.chain_hash.is_(None))
        .order_by(AuditLog.created_at.asc(), AuditLog.id.asc()).limit(limit)
    )).all()
    if not rows:
        await db.rollback()
        return 0
    key = _key()
    values = []
    for r in rows:
        seq += 1
        h = row_hash(key, prev, seq, r)
        values.append({"_id": r.id, "_seq": seq, "_prev": prev, "_hash": h})
        prev = h
    t = AuditLog.__table__
    await (await db.connection()).execute(
        update(t).where(t.c.id == bindparam("_id"))
        .values(seq=bindparam("_seq"), prev_hash=bindparam("_prev"), chain_hash=bindparam("_hash")),
        values,
    )
    await db.commit()
    logger.info("[audit-chain] head seq=%d hash=%s sealed=%d", seq, prev, len(rows))
    return len(rows)


# ─── seq 구간 ───


def _ranges(seqs) -> list[list[int]]:
    out: list[list[int]] = []
    for s in sorted(seqs):
        if out and s == out[-1][1] + 1:
            out[-1][1] = s
        else:
            out.append([s, s])
    return out


def _merge(ranges) -> list[list[int]]:
    out: list[list[int]] = []
    for a, b in sorted(ranges):
        if out and a <= out[-1][1] + 1:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return out


def _uncovered(a: int, b: int, purged: list[list[int]]) -> list[list[int]]:
    """[a, b] 중 정리 구간(병합·정렬된 목록)에 포함되지 않은 부분. seq 가 변조되어 간격이 매우 커도 비용이 일정하다."""
    out = []
    i = max(0, bisect_right(purged, [a, float("inf")]) - 1)
    while a <= b:
        while i < len(purged) and purged[i][1] < a:
            i += 1
        if i >= len(purged) or purged[i][0] > b:
            out.append([a, b])
            break
        if purged[i][0] > a:
            out.append([a, purged[i][0] - 1])
        a = purged[i][1] + 1
    return out


# ─── 보관 정리 기록 ───


def purge_mac(reason: str, ranges) -> str:
    """정리 기록의 MAC — 사유와 seq 범위를 봉인 키로 묶는다."""
    body = json.dumps([str(reason), [[int(a), int(b)] for a, b in ranges]], separators=(",", ":"))
    return hmac.new(_key(), b"purge|" + body.encode(), hashlib.sha256).hexdigest()


async def record_purge(db, where, *, reason: str, actor_id: str | None = None):
    """정책 삭제 직전에 호출한다 — 삭제할 봉인 행의 seq 범위를 감사 기록으로 남긴다(같은 트랜잭션).

    반환값은 삭제 조건에 AND 로 추가할 조건이다(기록한 범위의 봉인 행 + 아직 봉인되지 않은 행).
    기록 후에 봉인된 행은 seq 가 기록 시점의 최댓값보다 크므로 이번 삭제에서 제외되고 다음 정리에서 기록된다.
    """
    from app.admin import audit
    from app.db.models import AuditLog

    seqs = [int(s) for s in (await db.execute(
        select(AuditLog.seq).where(where, AuditLog.seq.isnot(None))
    )).scalars().all()]
    if not seqs:
        return AuditLog.seq.is_(None)
    ranges = _ranges(seqs)
    for i in range(0, len(ranges), PURGE_RANGES_PER_ROW):
        part = ranges[i:i + PURGE_RANGES_PER_ROW]
        audit.stage_action(db, actor_id, PURGE_ACTION, "audit", None,
                           {"reason": reason, "seq_ranges": part, "count": sum(b - a + 1 for a, b in part),
                            "mac": purge_mac(reason, part)})
    return or_(AuditLog.seq.is_(None), AuditLog.seq <= max(seqs))


async def _purged(db) -> tuple[list[list[int]], list[str]]:
    """MAC 이 일치하는 정리 기록의 구간(병합)과, 일치하지 않는 정리 기록의 id."""
    from app.db.models import AuditLog

    ranges: list[list[int]] = []
    forged: list[str] = []
    for rid, d in (await db.execute(
        select(AuditLog.id, AuditLog.details).where(AuditLog.action == PURGE_ACTION)
    )).all():
        try:
            info = json.loads(d or "{}")
            part = [[int(a), int(b)] for a, b in (info.get("seq_ranges") or [])]
            ok = hmac.compare_digest(str(info.get("mac") or ""), purge_mac(info.get("reason") or "", part))
        except (TypeError, ValueError, AttributeError):
            ok = False
        if ok:
            ranges += part
        else:
            forged.append(rid)
    return _merge(ranges), forged


# ─── 검증 ───


async def verify(db, *, batch: int = 5000, max_problems: int = 50) -> dict:
    """체인을 처음부터 끝까지 확인한다. 동시에 진행 중인 봉인·정리의 영향을 받지 않으려면 snapshot_verify 를 사용한다."""
    from app.db.models import AuditLog

    key = _key()
    purged, forged = await _purged(db)
    problems: list[dict] = [{"id": rid, "kind": "forged_purge"} for rid in forged[:max_problems]]
    checked = gaps_purged = last_seq = 0
    last_hash = GENESIS
    while len(problems) < max_problems:
        rows = (await db.execute(
            select(*_columns(), AuditLog.seq, AuditLog.prev_hash, AuditLog.chain_hash)
            .where(AuditLog.seq.isnot(None), AuditLog.seq > last_seq).order_by(AuditLog.seq.asc()).limit(batch)
        )).all()
        if not rows:
            break
        for r in rows:
            seq = int(r.seq)
            if r.chain_hash != row_hash(key, r.prev_hash or GENESIS, seq, r):
                problems.append({"seq": seq, "id": r.id, "kind": "modified"})
            if seq > last_seq + 1:
                missing = _uncovered(last_seq + 1, seq - 1, purged)
                if missing:
                    problems.append({"seq": seq, "kind": "missing", "missing": missing[:20]})
                else:
                    gaps_purged += seq - last_seq - 1
            elif (r.prev_hash or GENESIS) != last_hash:
                problems.append({"seq": seq, "id": r.id, "kind": "broken_link"})
            last_seq, last_hash = seq, r.chain_hash
            checked += 1
            if len(problems) >= max_problems:
                break
        await asyncio.sleep(0)     # 기록이 많은 설치에서 이벤트 루프를 점유하지 않는다
    unsealed = int((await db.execute(
        select(func.count(AuditLog.id)).where(AuditLog.chain_hash.is_(None))
    )).scalar() or 0)
    return {
        "ok": not problems,
        "checked": checked,
        "head": {"seq": last_seq, "hash": last_hash if checked else None},
        "purged_gaps": gaps_purged,
        "unsealed": unsealed,
        "problems": problems,
        "truncated": len(problems) >= max_problems,
    }


async def snapshot_verify() -> dict:
    """별도 세션의 단일 스냅샷에서 검증한다 — 검증 중 정리 작업이 행을 삭제해도 누락으로 오판하지 않는다."""
    from app.db.session import async_session

    async with async_session() as db:
        if db.get_bind().dialect.name == "postgresql":
            await db.connection(execution_options={"isolation_level": "REPEATABLE READ"})
        return await verify(db)


# ─── 주기 실행 ───


async def _seal_once() -> None:
    from app.db.session import async_session

    async with async_session() as db:
        for _ in range(SEAL_BATCHES_PER_RUN):
            if await seal_pending(db) < SEAL_BATCH:
                break


async def run_sealer(interval_seconds: int = SEAL_INTERVAL) -> None:
    """한 워커만 봉인한다(Redis 락). 실패하면 다음 주기에 다시 시도한다."""
    from app.jobs.lock import run_exclusive

    await asyncio.sleep(30)
    while True:
        try:
            await run_exclusive(LOCK_NAME, max(30, interval_seconds - 5), _seal_once)
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("[audit-chain] 봉인 실패 — 다음 주기에 다시 시도한다")
        await asyncio.sleep(interval_seconds)
