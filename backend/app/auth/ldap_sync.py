"""LDAP 디프로비저닝 대조 — 디렉터리에서 삭제되거나 비활성화된 LDAP 계정을 정지한다.

워크스페이스는 로그인 시점에만 디렉터리를 조회하므로, 디렉터리에서 퇴사 처리해도 이미 열린 세션, 앱 비밀번호
(메일·DAV), MCP 개인 토큰, OAuth 리프레시 토큰은 계속 유효하다. 본 모듈은 auth_source='ldap' 활성 계정을 주기적으로
디렉터리와 대조하여, 항목이 없거나 비활성인 계정을 정지하고 자격을 전부 폐기한다. 비활성 판정:
  - Active Directory: userAccountControl 의 ACCOUNTDISABLE 비트
  - 389DS·RHDS: nsAccountLock=TRUE
  - OpenLDAP ppolicy: 관리자 영구 잠금(pwdAccountLockedTime=000001010000Z). 연속 실패에 의한 일시 잠금은 정지 사유가
    아니다 — 타인의 계정으로 비밀번호를 반복해서 틀려 정지시키는 경로가 되기 때문이다.

설정(관리 › 로그인·보안 › 로그인 방식 › LDAP): auth.ldap.deprovision true|false(기본 false — 아무 작업도 하지 않는다)

안전장치
- 디렉터리 연결·검색이 하나라도 실패하면 해당 주기는 중단한다(장애를 "없음"으로 판정하지 않는다).
- 정지 대상이 MAX_ABS 명과 전체 LDAP 계정의 MAX_FRACTION 중 큰 값을 초과하면 중단하고 감사 기록만 남긴다.
- 대조한 계정 전원이 "없음"이면 규모와 무관하게 설정 오류(필터·기준 DN)로 판정하고 중단한다.
  위 두 경우는 관리자가 수동 실행(POST /api/admin/auth/ldap/sync)에서 force 로 진행할 수 있다.
- 미리보기(dry_run)는 아무것도 변경하지 않으며 감사 기록도 남기지 않는다.
- 관리자 계정은 자동 정지하지 않고 결과에 별도로 보고한다(마지막 관리자의 잠김 방지).
"""
from __future__ import annotations

import asyncio
import logging
import time
from datetime import datetime, timezone

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import User

logger = logging.getLogger(__name__)

INTERVAL_SECONDS = 3600
MAX_FRACTION = 0.2
MAX_ABS = 5
_AD_ACCOUNTDISABLE = 0x2
# 잠금 속성은 운영 속성이므로 "*" 에 포함되지 않는다 — 서버 스키마에 정의된 것만 이름으로 요청한다
# (ldap3 는 스키마에 없는 속성 이름을 요청하면 검색 전에 오류를 발생시킨다. AD 에는 둘 다 없다).
_LOCK_ATTRS = ("nsAccountLock", "pwdAccountLockedTime")
# OpenLDAP ppolicy: 관리자가 영구 잠금한 계정의 pwdAccountLockedTime 값
_PPOLICY_PERMANENT_LOCK = "000001010000Z"


def _first(v):
    if isinstance(v, (list, tuple)):
        return v[0] if v else None
    return v


def _entry_state(attrs: dict) -> str:
    """검색된 항목의 속성(소문자 키) → "active" | "disabled"."""
    uac = attrs.get("useraccountcontrol")
    if isinstance(uac, list):
        uac = uac[0] if uac else None
    try:
        if uac is not None and int(uac) & _AD_ACCOUNTDISABLE:
            return "disabled"
    except (TypeError, ValueError):
        pass
    lock = _first(attrs.get("nsaccountlock"))
    if str(lock or "").strip().lower() == "true":
        return "disabled"
    locked_time = _first(attrs.get("pwdaccountlockedtime"))
    if isinstance(locked_time, bytes):
        locked_time = locked_time.decode("ascii", "replace")
    if locked_time is not None and str(locked_time).strip().upper() == _PPOLICY_PERMANENT_LOCK:
        return "disabled"
    return "active"


def _search_attributes(server) -> list[str]:
    """검색에 요청할 속성 — 일반 속성 전부("*")와 스키마에 있는 잠금 운영 속성."""
    out = ["*"]
    schema = getattr(server, "schema", None)
    types = getattr(schema, "attribute_types", None) if schema is not None else None
    for name in _LOCK_ATTRS:
        try:
            if types is not None and name in types:
                out.append(name)
        except Exception:  # noqa: BLE001
            pass
    return out


def _connect(cfg: dict):
    """서비스 계정 Connection — 테스트에서 모의 서버로 대체하는 지점."""
    from app.auth.ldap_client import _connect_service

    return _connect_service(cfg)


def _lookup_sync(cfg: dict, usernames: list[str]) -> dict[str, str]:
    """서비스 계정으로 bind 하여 사용자별 상태를 반환한다: "active" | "disabled" | "missing".

    연결·bind·검색 오류는 LdapUnavailable 로 전파한다(호출자가 해당 주기를 중단한다).
    """
    from ldap3 import SUBTREE
    from ldap3.utils.conv import escape_filter_chars

    from app.auth.ldap_client import LdapUnavailable

    try:
        conn = _connect(cfg)
    except Exception as e:  # noqa: BLE001
        raise LdapUnavailable(str(e)) from e
    out: dict[str, str] = {}
    try:
        attributes = _search_attributes(conn.server)
        for name in usernames:
            flt = cfg["user_filter"].replace("{username}", escape_filter_chars(name))
            conn.search(cfg["base_dn"], flt, search_scope=SUBTREE, attributes=attributes)
            code = (conn.result or {}).get("result", 0)
            if code not in (0,):
                # 32(noSuchObject)는 기준 DN 이 없음을 의미한다 — 전원을 "없음"으로 판정하지 않고 중단한다
                raise LdapUnavailable(f"search result {code} for {name}")
            if not conn.entries:
                out[name] = "missing"
                continue
            entry = conn.entries[0]
            try:
                attrs = {k.lower(): v for k, v in entry.entry_attributes_as_dict.items()}
            except Exception:  # noqa: BLE001
                attrs = {}
            out[name] = _entry_state(attrs)
    except LdapUnavailable:
        raise
    except Exception as e:  # noqa: BLE001
        raise LdapUnavailable(str(e)) from e
    finally:
        try:
            conn.unbind()
        except Exception:  # noqa: BLE001
            pass
    return out


async def lookup_states(cfg: dict, usernames: list[str]) -> dict[str, str]:
    """테스트에서 대체하는 지점 — 실제로는 executor 에서 _lookup_sync 를 실행한다."""
    loop = asyncio.get_event_loop()
    return await loop.run_in_executor(None, _lookup_sync, cfg, usernames)


def _cap(total: int) -> int:
    return max(MAX_ABS, int(total * MAX_FRACTION))


async def reconcile(db: AsyncSession, *, dry_run: bool = False, force: bool = False,
                    actor_id: str | None = None, ip: str | None = None) -> dict:
    """1회 대조한다. 반환: 요약 dict(정지·관리자 제외·중단 사유 등)."""
    from app.admin import audit
    from app.auth import ldap_client
    from app.auth.me_security import revoke_user_app_credentials
    from app.auth.oauth_store import revoke_user_refresh_tokens
    from app.push.router import drop_user_subscriptions

    cfg = await ldap_client.get_config(db, reveal=True)
    if not cfg["enabled"] or not cfg["host"] or not cfg["base_dn"]:
        return {"status": "skipped", "reason": "ldap_disabled"}
    users = (await db.execute(
        select(User).where(User.auth_source == "ldap", User.is_active == True)  # noqa: E712
    )).scalars().all()
    if not users:
        return {"status": "ok", "checked": 0, "suspended": [], "admin_skipped": []}
    try:
        states = await lookup_states(cfg, [u.username for u in users])
    except ldap_client.LdapUnavailable as e:
        logger.warning("[ldap-sync] 디렉터리 조회 실패 — 이번 주기는 정지하지 않음: %s", e)
        return {"status": "error", "reason": "directory_unavailable", "checked": 0, "suspended": []}

    gone = [(u, states.get(u.username)) for u in users if states.get(u.username) in ("missing", "disabled")]
    admin_skipped = [u.username for u, _ in gone if u.is_admin]
    targets = [(u, st) for u, st in gone if not u.is_admin]
    summary = {
        "status": "ok", "checked": len(users), "dry_run": dry_run,
        "suspended": [{"username": u.username, "reason": st} for u, st in targets],
        "admin_skipped": admin_skipped,
    }
    all_missing = all(states.get(u.username) == "missing" for u in users)
    abort_reason = None
    if not force:
        if all_missing:
            # 대조한 계정이 전부 디렉터리에 없음 — 기준 DN·필터 설정 오류로 판정한다(소규모 설치의 전원 정지 방지)
            abort_reason = "all_missing"
        elif len(targets) > _cap(len(users)):
            abort_reason = "too_many"
    if abort_reason:
        summary.update(status="aborted", reason=abort_reason, cap=_cap(len(users)))
        logger.warning("[ldap-sync] 정지 대상 %d명(대조 %d명) — 중단(%s)", len(targets), len(users), abort_reason)
        if not dry_run:
            await audit.log_action(db, actor_id, "auth.ldap.sync_aborted", "settings", "ldap",
                                   {"targets": len(targets), "checked": len(users), "cap": _cap(len(users)),
                                    "reason": abort_reason}, ip)
        return summary
    if dry_run or not targets:
        return summary

    now = datetime.now(timezone.utc)
    for u, st in targets:
        u.is_active = False
        u.suspended_at = now
        u.token_version = (u.token_version or 0) + 1
        await revoke_user_refresh_tokens(db, u.id)
        creds = await revoke_user_app_credentials(db, u.id)
        await drop_user_subscriptions(db, u.id)
        audit.stage_action(db, actor_id, "user.deactivate", "user", u.id,
                           {"username": u.username, "source": "ldap_sync", "reason": st, **creds}, ip)
    await db.commit()
    # 아래 격리 브라우저 회수는 실패 시 세션을 롤백하여 ORM 객체가 만료되므로 필요한 값을 먼저 확보한다
    gone_ids = [(u.id, u.username) for u, _ in targets]
    from app.auth import sessions as sess_mod

    for uid, uname in gone_ids:
        try:
            await sess_mod.revoke_user_sessions(uid)
        except Exception as e:  # noqa: BLE001
            logger.warning("[ldap-sync] 세션 폐기 실패(%s): %s", uname, e)
    logger.warning("[ldap-sync] %d명 정지: %s", len(gone_ids), ", ".join(n for _, n in gone_ids))
    # 열려 있는 격리 브라우저 세션도 종료한다(수동 비활성화와 동일한 규칙)
    try:
        from app.rbi.service import enforce_access_quietly

        for uid, _ in gone_ids:
            await enforce_access_quietly(db, user_id=uid, actor_id=actor_id, ip=ip)
    except Exception as e:  # noqa: BLE001
        logger.warning("[ldap-sync] 격리 브라우저 세션 회수 실패: %s", e)
    return summary


async def run_loop() -> None:
    """백그라운드 루프 — 1분마다 확인하여 주기가 도래했고 설정이 활성이면 한 워커만 대조한다."""
    from app.db.models import SystemSetting
    from app.db.session import async_session
    from app.jobs.lock import run_exclusive

    last = 0.0
    while True:
        try:
            # 활성 여부만 단일 조회로 확인한다(전체 설정·비밀번호 복호화는 대조 시에만 수행)
            async with async_session() as db:
                rows = dict((await db.execute(
                    select(SystemSetting.key, SystemSetting.value).where(
                        SystemSetting.key.in_(("auth.ldap.enabled", "auth.ldap.deprovision")))
                )).all())
            on = rows.get("auth.ldap.enabled") == "true" and rows.get("auth.ldap.deprovision") == "true"
            if on and time.time() - last >= INTERVAL_SECONDS:
                async def _job():
                    async with async_session() as db2:
                        await reconcile(db2)

                await run_exclusive("ldap-deprovision", INTERVAL_SECONDS - 5, _job)
                last = time.time()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001
            logger.exception("[ldap-sync] 대조 루프 오류 — 다음 주기에 재시도")
        await asyncio.sleep(60)
