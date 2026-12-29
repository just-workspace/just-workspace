"""감사 1211 — 감사 기록 해시 체인(#68): 봉인, 변조·삭제·행위자 변경 탐지, 보관 정리 구간의 허용, 정리 기록 위조 탐지."""
from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone

import pytest
from sqlalchemy import delete, select, update

from app.admin import audit_chain
from app.db.models import AuditLog, User
from tests.test_audit1211_module_gate import _login, clean, make_user  # noqa: F401


async def _user(db, name):
    u = User(id=str(uuid.uuid4()), username=name, email=f"{name}@x", password_hash="x", is_active=True)
    db.add(u)
    await db.commit()
    return u


async def _rows(db, n, actor=None, action="settings.update", start=None):
    base = start or datetime.now(timezone.utc) - timedelta(minutes=10)
    ids = []
    for i in range(n):
        rid = str(uuid.uuid4())
        db.add(AuditLog(id=rid, actor_id=actor, action=action, resource_type="settings", resource_id=str(i),
                        details='{"k": %d}' % i, ip_address="203.0.113.1", created_at=base + timedelta(seconds=i)))
        ids.append(rid)
    await db.commit()
    return ids


async def _seq_of(db, rid):
    return (await db.execute(select(AuditLog.seq).where(AuditLog.id == rid))).scalar()


@pytest.mark.asyncio
async def test_seal_and_verify_clean(db_session):
    db = db_session
    await _rows(db, 5)
    assert await audit_chain.seal_pending(db) == 5
    assert await audit_chain.seal_pending(db) == 0
    out = await audit_chain.verify(db)
    assert out["ok"] and out["checked"] == 5 and out["head"]["seq"] == 5 and out["unsealed"] == 0
    # 이후의 행은 이어서 봉인된다
    await _rows(db, 2, start=datetime.now(timezone.utc))
    await audit_chain.seal_pending(db)
    out = await audit_chain.verify(db)
    assert out["ok"] and out["head"]["seq"] == 7


@pytest.mark.asyncio
async def test_detects_modification_and_deletion(db_session):
    db = db_session
    ids = await _rows(db, 6)
    await audit_chain.seal_pending(db)
    await db.execute(update(AuditLog).where(AuditLog.id == ids[2]).values(details='{"k": 999}'))
    await db.commit()
    out = await audit_chain.verify(db)
    assert not out["ok"] and {"seq": 3, "id": ids[2], "kind": "modified"} in out["problems"]

    await db.execute(update(AuditLog).where(AuditLog.id == ids[2]).values(details='{"k": 2}'))
    await db.execute(delete(AuditLog).where(AuditLog.id == ids[4]))
    await db.commit()
    out = await audit_chain.verify(db)
    kinds = [p["kind"] for p in out["problems"]]
    assert kinds == ["missing"] and out["problems"][0]["missing"] == [[5, 5]]


@pytest.mark.asyncio
async def test_retention_purge_gap_is_allowed(db_session):
    db = db_session
    old = datetime.now(timezone.utc) - timedelta(days=800)
    await _rows(db, 3, action="ai_tool.call", start=old)
    await _rows(db, 3)
    await audit_chain.seal_pending(db)
    from app.ai.ops_retention import purge_ai_audit

    assert await purge_ai_audit(db, 1) == 3
    await audit_chain.seal_pending(db)          # 정리 기록 행도 봉인
    out = await audit_chain.verify(db)
    assert out["ok"], out["problems"]
    assert out["purged_gaps"] == 3


@pytest.mark.asyncio
async def test_actor_change_is_detected(db_session):
    """행위자 열도 해시 대상이다. 사용자를 삭제해도 행위자 id 는 보존되므로(외래 키 없음) 비우거나 바꾸면 변조이다."""
    db = db_session
    alice, bob = await _user(db, "alice"), await _user(db, "bob")
    a, b = alice.id, bob.id
    ids = await _rows(db, 3, actor=a)
    await audit_chain.seal_pending(db)
    await db.execute(delete(User).where(User.id == a))
    await db.commit()
    assert (await audit_chain.verify(db))["ok"]
    await db.execute(update(AuditLog).where(AuditLog.id == ids[0]).values(actor_id=None))
    await db.execute(update(AuditLog).where(AuditLog.id == ids[1]).values(actor_id=b))
    await db.commit()
    out = await audit_chain.verify(db)
    assert [(p["seq"], p["kind"]) for p in out["problems"]] == [(1, "modified"), (2, "modified")]


@pytest.mark.asyncio
async def test_hash_depends_on_secret_key(db_session, monkeypatch):
    db = db_session
    await _rows(db, 2)
    await audit_chain.seal_pending(db)
    assert (await audit_chain.verify(db))["ok"]
    monkeypatch.setattr(audit_chain, "_key", lambda: b"other-key")
    assert not (await audit_chain.verify(db))["ok"]


@pytest.mark.asyncio
async def test_forged_purge_record_does_not_hide_deletion(db_session):
    """DB 만 획득한 공격자가 행을 삭제하고 정리 기록을 위조하여 추가해도 삭제로 드러난다(MAC 없음·불일치)."""
    import json as _json

    db = db_session
    ids = await _rows(db, 5)
    await audit_chain.seal_pending(db)
    await db.execute(delete(AuditLog).where(AuditLog.id == ids[2]))
    db.add(AuditLog(id=str(uuid.uuid4()), action=audit_chain.PURGE_ACTION, resource_type="audit",
                    details=_json.dumps({"reason": "x", "seq_ranges": [[3, 3]], "count": 1}),
                    created_at=datetime.now(timezone.utc)))
    await db.commit()
    await audit_chain.seal_pending(db)          # 위조 기록도 자동 봉인된다
    out = await audit_chain.verify(db)
    kinds = sorted(p["kind"] for p in out["problems"])
    assert not out["ok"] and kinds == ["forged_purge", "missing"]

    # 다른 범위의 MAC 을 복사해도 일치하지 않는다
    await db.execute(delete(AuditLog).where(AuditLog.action == audit_chain.PURGE_ACTION))
    db.add(AuditLog(id=str(uuid.uuid4()), action=audit_chain.PURGE_ACTION, resource_type="audit",
                    details=_json.dumps({"reason": "x", "seq_ranges": [[3, 3]], "count": 1,
                                         "mac": audit_chain.purge_mac("x", [[4, 4]])}),
                    created_at=datetime.now(timezone.utc)))
    await db.commit()
    out = await audit_chain.verify(db)
    assert "missing" in [p["kind"] for p in out["problems"]]


@pytest.mark.asyncio
async def test_purge_skips_rows_sealed_after_record(db_session, monkeypatch):
    """정리 기록과 삭제 사이에 봉인된 행은 이번 삭제에서 제외된다 — 범위 밖의 빈칸(오탐)을 만들지 않는다."""
    db = db_session
    old = datetime.now(timezone.utc) - timedelta(days=800)
    await _rows(db, 2, action="ai_tool.call", start=old)
    await audit_chain.seal_pending(db)
    await _rows(db, 2, action="ai_tool.call", start=old + timedelta(minutes=5))   # 아직 봉인 전

    real = audit_chain.record_purge

    async def _record_then_seal(db_, where, **kw):
        bound = await real(db_, where, **kw)
        # 기록 직후 봉인 작업이 남은 행(정리 기록 포함)을 봉인한 상황
        await db_.flush()
        await audit_chain.seal_pending(db_)
        return bound

    monkeypatch.setattr(audit_chain, "record_purge", _record_then_seal)
    from app.ai.ops_retention import purge_ai_audit

    assert await purge_ai_audit(db, 1) == 2          # 기록한 봉인 행 2개만
    await audit_chain.seal_pending(db)
    out = await audit_chain.verify(db)
    assert out["ok"], out["problems"]
    monkeypatch.setattr(audit_chain, "record_purge", real)
    assert await purge_ai_audit(db, 1) == 2          # 다음 정리에서 나머지
    await audit_chain.seal_pending(db)
    out = await audit_chain.verify(db)
    assert out["ok"], out["problems"]


@pytest.mark.asyncio
async def test_broken_link_and_huge_gap(db_session):
    """해시를 다시 계산할 수 없는 공격자가 순번·연결 값을 변경한 경우. 순번이 매우 커도 검증이 끝나야 한다."""
    db = db_session
    ids = await _rows(db, 4)
    await audit_chain.seal_pending(db)
    await db.execute(update(AuditLog).where(AuditLog.id == ids[3]).values(seq=9_000_000_000_000_000_000))
    await db.commit()
    out = await audit_chain.verify(db)
    assert {p["kind"] for p in out["problems"]} == {"modified", "missing"}
    assert next(p for p in out["problems"] if p["kind"] == "missing")["missing"] == [[4, 8_999_999_999_999_999_999]]


def test_uncovered_intervals():
    f = audit_chain._uncovered
    assert f(1, 10, []) == [[1, 10]]
    assert f(1, 10, [[1, 10]]) == [] and f(3, 5, [[1, 10]]) == []
    assert f(1, 10, [[2, 3], [5, 5], [9, 20]]) == [[1, 1], [4, 4], [6, 8]]
    assert f(4, 10, [[1, 2], [3, 5]]) == [[6, 10]]
    assert audit_chain._merge([[5, 6], [1, 2], [3, 3], [6, 9]]) == [[1, 3], [5, 9]]


@pytest.mark.asyncio
async def test_many_purge_ranges_are_split(db_session, monkeypatch):
    """AI 감사와 다른 기록이 번갈아 있으면 정리 구간이 많아진다 — 여러 정리 기록으로 나누어도 검증이 통과한다."""
    db = db_session
    monkeypatch.setattr(audit_chain, "PURGE_RANGES_PER_ROW", 2)
    old = datetime.now(timezone.utc) - timedelta(days=800)
    for i in range(5):
        await _rows(db, 1, action="ai_tool.call", start=old + timedelta(minutes=2 * i))
        await _rows(db, 1, start=old + timedelta(minutes=2 * i + 1))
    await audit_chain.seal_pending(db)
    from app.ai.ops_retention import purge_ai_audit

    assert await purge_ai_audit(db, 1) == 5
    await audit_chain.seal_pending(db)
    out = await audit_chain.verify(db)
    assert out["ok"], out["problems"]
    assert out["purged_gaps"] == 5
    n = len((await db.execute(select(AuditLog.id).where(AuditLog.action == audit_chain.PURGE_ACTION))).all())
    assert n == 3


@pytest.mark.asyncio
async def test_verify_endpoint_is_admin_only(client, clean):
    u = await make_user()
    await _login(client, u)
    assert (await client.get("/api/admin/audit-logs/verify")).status_code == 403
    await _login(client, await make_user(is_admin=True))
    r = await client.get("/api/admin/audit-logs/verify")
    assert r.status_code == 200 and {"ok", "checked", "head", "unsealed", "problems"} <= set(r.json())
