"""Duo Admin API 연동 — 등록 상태, 잠금 해제, 등록 메일, 계정 정지·삭제의 반영, 인증 로그 수집.

2단계 인증(app/auth/duo.py)과 별개의 선택 기능이며 자격도 별도이다(Duo 관리 콘솔 Applications › Admin API, 권한:
Grant read log·Grant resource - Read·Grant resource - Write). 설정하지 않아도 로그인에는 영향이 없다.

설정(SystemSetting auth.duo_admin.*):
  ikey · skey(암호화) · api_host(비우면 2단계 인증과 같은 호스트)
  collect_enabled     인증 로그의 주기 수집(기본 false)
  interval_minutes    수집 주기(분, 2~60, 기본 5). Duo 인증 로그 API 는 분당 2회로 제한되고 기록이 약 2분 늦게 나타난다
  deprovision_action  off(기본) | disable | delete — 계정 정지·삭제를 Duo 사용자에 반영하는 방법
  log_cursor          다음 수집의 시작 시각(ms, 내부용)

계정 정지·삭제의 반영은 SCIM 내보내기(app/scim_push/hooks.py)와 같은 방식으로 SQLAlchemy 세션 이벤트에서 변경을 감지한다.
삭제된 계정은 DB 에 남지 않으므로 감지 시점의 이름을 Redis 대기열에 보관하고 주기 작업이 처리한다. 정지는 delete 로 설정해도 항상
Duo 사용자의 비활성화로 반영한다(삭제하면 등록된 기기가 사라져 재활성화 후 다시 등록해야 한다).

거부·부정 신고·오류로 끝난 인증은 감사 기록(duo.auth.*)에 남기고, 부정 신고는 관리자에게 알린다. Trust Monitor 는 수집하지 않는다
(Duo 가 해당 API 의 지원 종료를 예고하였다).
"""

from __future__ import annotations

import asyncio
import json
import logging
import time
from datetime import datetime

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.db.models import AuditLog, User
from app.mail.crypto import decrypt_password, encrypt_password

logger = logging.getLogger(__name__)

PREFIX = "auth.duo_admin."
STATUS_KEY = "duo:collector:status"
DEPROV_KEY = "duo:deprov"
DEPROV_KEEP = 500
SEEN_PREFIX = "duo:seen:"
LOG_DELAY_MS = 120_000
MAX_BACKFILL_MS = 6 * 3600_000        # 최초 수집과 장기 중단 후에는 최근 6시간만 수집한다
LOG_PAGE = 1000
ALERT_RESULTS = ("denied", "fraud", "error", "failure")
ACTIONS = ("off", "disable", "delete")


class DuoAdminError(Exception):
    """Admin API 의 오류 응답·연결 실패. 메시지는 관리자에게 표시할 수 있다."""


# ── 설정 ───────────────────────────────────────────────


async def get_config(db, *, reveal: bool = False) -> dict:
    from app.admin.settings import get_settings_by_prefix
    from app.auth import duo

    raw = {k[len(PREFIX):]: v or "" for k, v in (await get_settings_by_prefix(db, PREFIX)).items()}

    def num(key: str, default: int) -> int:
        try:
            return int(raw.get(key) or default)
        except ValueError:
            return default

    override = raw.get("api_host", "").strip().lower()
    cfg = {
        "ikey": raw.get("ikey", ""),
        "api_host": override or (await duo.get_config(db))["api_host"],
        "api_host_override": override,
        "collect_enabled": raw.get("collect_enabled") == "true",
        "interval_minutes": min(60, max(2, num("interval_minutes", 5))),
        "deprovision_action": raw["deprovision_action"] if raw.get("deprovision_action") in ACTIONS else "off",
        "has_skey": bool(raw.get("skey")),
        "log_cursor": num("log_cursor", 0),
    }
    if reveal:
        try:
            cfg["skey"] = decrypt_password(raw["skey"]) if raw.get("skey") else ""
        except Exception:  # noqa: BLE001 — SECRET_KEY 가 변경되었다
            cfg["skey"] = ""
    return cfg


def public_config(cfg: dict) -> dict:
    out = {k: v for k, v in cfg.items() if k not in ("skey", "log_cursor")}
    out["skey"] = "***" if cfg["has_skey"] else ""
    return out


def configured(cfg: dict) -> bool:
    return bool(cfg["ikey"] and cfg["has_skey"] and cfg["api_host"])


async def set_config(db, body: dict) -> list[str]:
    from app.auth import duo
    from app.setup import config_store

    changed: list[str] = []

    async def put(key: str, value: str) -> None:
        await config_store.set(db, PREFIX + key, value)
        changed.append(key)

    if body.get("ikey") is not None:
        await put("ikey", str(body["ikey"]).strip())
    skey = str(body.get("skey") or "").strip()
    if skey and skey != "***":
        await put("skey", encrypt_password(skey))
    if body.get("api_host") is not None:
        host = str(body["api_host"]).strip()
        await put("api_host", duo.validate_host(host) if host else "")
    if body.get("collect_enabled") is not None:
        await put("collect_enabled", "true" if body["collect_enabled"] else "false")
    if body.get("interval_minutes") is not None:
        n = int(body["interval_minutes"])
        if not 2 <= n <= 60:
            raise ValueError("수집 주기는 2~60분입니다")
        await put("interval_minutes", str(n))
    if body.get("deprovision_action") is not None:
        if body["deprovision_action"] not in ACTIONS:
            raise ValueError("deprovision_action 은 off·disable·delete 중 하나입니다")
        await put("deprovision_action", body["deprovision_action"])
    return changed


# ── SDK 래퍼(시험에서는 _admin_factory 를 교체한다) ──────────


def _default_admin_factory(cfg: dict):
    import duo_client

    return duo_client.Admin(ikey=cfg["ikey"], skey=cfg["skey"], host=cfg["api_host"], timeout=20)


_admin_factory = _default_admin_factory


async def _call(cfg: dict, method: str, *args, **kwargs):
    """Admin API 호출. 목록을 생성기로 반환하는 메서드는 추가 쪽의 요청까지 스레드 안에서 수행한다."""
    from app.auth.duo import _bounded

    if not configured(cfg) or not cfg.get("skey"):
        raise DuoAdminError("관리 API 자격이 설정되지 않았습니다")

    def run():
        res = getattr(_admin_factory(cfg), method)(*args, **kwargs)
        return res if res is None or isinstance(res, (dict, list, str)) else list(res)

    try:
        return await _bounded(run, timeout=30)
    except Exception as e:  # noqa: BLE001 — SDK 는 RuntimeError(status 속성)를 사용한다
        logger.warning("[duo-admin] %s 실패: %s", method, type(e).__name__)
        text = "응답 시간 초과" if isinstance(e, TimeoutError) else (str(e)[:200] or type(e).__name__)
        raise DuoAdminError(text) from e


async def test(cfg: dict) -> tuple[bool, str]:
    try:
        info = await _call(cfg, "get_info_summary")
        return True, f"연결했습니다(사용자 {(info or {}).get('user_count', '?')}명)"
    except DuoAdminError as e:
        return False, f"관리 API 연결 실패: {e}"


# ── 등록 상태·잠금 해제·등록 메일 ─────────────────────────


def _duo_view(du: dict | None) -> dict:
    if not du:
        return {"in_duo": False}
    return {
        "in_duo": True,
        "duo_user_id": du.get("user_id"),
        "status": du.get("status"),                 # active | bypass | disabled | locked out | pending deletion
        "is_enrolled": bool(du.get("is_enrolled")),
        "last_login": du.get("last_login"),
        "devices": sum(len(du.get(k) or []) for k in ("phones", "tokens", "webauthncredentials")),
    }


async def users_status(db) -> dict:
    """활성 사용자의 Duo 등록 상태와 워크스페이스 2단계 잠금. 관리 API 를 조회하지 못하면 error 를 채운다."""
    from app.auth import duo, security_policy

    cfg = await get_config(db, reveal=True)
    wcfg = await duo.get_config(db)
    users = (await db.execute(
        select(User).where(User.is_active.is_(True)).order_by(User.username)
    )).scalars().all()
    scoped = await duo.scoped_user_ids(db, [u.id for u in users], wcfg)
    found: dict[str, dict] = {}
    error = None
    if configured(cfg):
        try:
            names = [duo.duo_username(wcfg, u) for u in users]
            for i in range(0, len(names), 100):
                for du in await _call(cfg, "get_users_by_names", names[i:i + 100]) or []:
                    found[str(du.get("username") or "").lower()] = du
        except DuoAdminError as e:
            error = str(e)
    rows = []
    for u in users:
        dname = duo.duo_username(wcfg, u)
        rows.append({
            "user_id": u.id, "username": u.username, "display_name": u.display_name or u.username,
            "duo_username": dname, "totp": bool(u.totp_secret), "mfa_method": u.mfa_method,
            "workspace_locked_seconds": await security_policy.check_2fa_lock(u.id),
            "in_scope": u.id in scoped and not duo.is_break_glass(wcfg, u),
            **_duo_view(found.get(dname.lower())),
        })
    return {"configured": configured(cfg), "error": error, "users": rows}


async def activate(db, user) -> None:
    """Duo 사용자의 상태를 active 로 변경한다(잠금 해제·우회 해제·다시 사용)."""
    from app.auth import duo

    cfg = await get_config(db, reveal=True)
    found = await _call(cfg, "get_users_by_name", duo.duo_username(await duo.get_config(db), user))
    if not found:
        raise DuoAdminError("Duo 에 해당 사용자가 없습니다")
    await _call(cfg, "update_user", found[0]["user_id"], status="active")


async def enroll(db, user, valid_days: int = 7) -> str:
    """Duo 등록 메일을 요청하고 받는 주소를 반환한다. 메일은 Duo 가 발송한다."""
    from app.auth import duo

    to = user.email or user.recovery_email
    if not to:
        raise DuoAdminError("메일 주소가 없는 계정입니다")
    await _call(await get_config(db, reveal=True), "enroll_user",
                duo.duo_username(await duo.get_config(db), user), to, valid_secs=valid_days * 86400)
    return to


# ── 계정 정지·삭제의 반영 ─────────────────────────────────

_FLAG = "duo_deprov"
_installed = False
_pending: set[asyncio.Task] = set()


def _before_flush(session: Session, _ctx, _instances) -> None:
    def note(u: User, why: str) -> None:
        session.info.setdefault(_FLAG, []).append(
            {"user_id": u.id, "username": u.username, "email": u.email, "why": why})

    for obj in session.deleted:
        # 가입 신청의 거절도 행 삭제이다. 로그인한 적 없는 신청자의 이름으로 기존 Duo 사용자를 삭제하지 않도록 제외한다
        if isinstance(obj, User) and (obj.is_active or obj.last_login_at):
            note(obj, "deleted")
    for obj in session.dirty:
        if isinstance(obj, User):
            hist = inspect(obj).attrs.is_active.history
            if hist.has_changes() and hist.deleted:
                note(obj, "reactivated" if obj.is_active else "deactivated")


def _after_commit(session: Session) -> None:
    items = session.info.pop(_FLAG, None)
    if not items:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    t = loop.create_task(enqueue(items))
    _pending.add(t)
    t.add_done_callback(_pending.discard)


def _after_rollback(session: Session) -> None:
    session.info.pop(_FLAG, None)


_EVENTS = (("before_flush", _before_flush), ("after_commit", _after_commit), ("after_rollback", _after_rollback))


def install() -> None:
    """주기 작업(run_loop)이 기동 시 한 번 호출한다."""
    global _installed
    if not _installed:
        for name, fn in _EVENTS:
            event.listen(Session, name, fn)
        _installed = True


def uninstall() -> None:
    global _installed
    if _installed:
        for name, fn in _EVENTS:
            event.remove(Session, name, fn)
        _installed = False


async def _redis():
    from app.chat.redis_client import get_redis

    return await get_redis()


async def enqueue(items: list[dict]) -> None:
    """대기열에 추가한다. 반영을 설정하지 않은 서버에서는 계정 이름을 저장하지 않는다."""
    try:
        from app.db.session import async_session

        async with async_session() as db:
            cfg = await get_config(db)
        if cfg["deprovision_action"] == "off" or not configured(cfg):
            return
        r = await _redis()
        await r.rpush(DEPROV_KEY, *[json.dumps(i) for i in items])
        await r.ltrim(DEPROV_KEY, -DEPROV_KEEP, -1)
        await r.expire(DEPROV_KEY, 86400 * 7)
    except Exception as e:  # noqa: BLE001
        logger.warning("[duo-admin] 계정 반영 대기열 기록 실패: %s", e)


async def _disabled_by_us(db, user_id: str) -> bool:
    """이 사용자를 마지막으로 비활성화한 주체가 이 서버인지 감사 기록으로 확인한다."""
    last = (await db.execute(
        select(AuditLog.action).where(AuditLog.resource_type == "user", AuditLog.resource_id == user_id,
                                      AuditLog.action.in_(("duo.user.disable", "duo.user.enable")))
        .order_by(AuditLog.created_at.desc()).limit(1)
    )).scalar_one_or_none()
    return last == "duo.user.disable"


async def _apply_one(db, cfg: dict, wcfg: dict, it: dict) -> str | None:
    """대기열 항목 하나를 반영한다. 반환값: 감사 기록에 남긴 동작(반영할 내용이 없으면 None)."""
    from app.admin import audit

    if it["why"] == "reactivated" and not await _disabled_by_us(db, it["user_id"]):
        return None                       # 관리자가 Duo 에서 직접 비활성화한 사용자는 되돌리지 않는다
    dname = it["email"] if wcfg["username_attr"] == "email" and it.get("email") else it["username"]
    found = await _call(cfg, "get_users_by_name", dname)
    if not found:
        return None
    uid, status = found[0]["user_id"], found[0].get("status")
    if it["why"] == "reactivated":
        if status != "disabled":
            return None
        action = "duo.user.enable"
        await _call(cfg, "update_user", uid, status="active")
    elif it["why"] == "deleted" and cfg["deprovision_action"] == "delete":
        action = "duo.user.delete"
        await _call(cfg, "delete_user", uid)
    elif status == "disabled":
        return None
    else:
        action = "duo.user.disable"
        await _call(cfg, "update_user", uid, status="disabled")
    await audit.log_action(db, None, action, "user", it["user_id"], {"username": dname, "duo_user_id": uid, "why": it["why"]})
    return action


async def process_deprovision(db) -> dict:
    """대기열을 처리한다. 실패한 항목은 대기열 끝에 다시 추가하여 다음 주기에 시도한다."""
    from app.auth import duo

    done = {"processed": 0, "failed": 0}
    cfg = await get_config(db, reveal=True)
    if cfg["deprovision_action"] == "off" or not configured(cfg):
        return done
    r = await _redis()
    wcfg = await duo.get_config(db)
    for _ in range(int(await r.llen(DEPROV_KEY) or 0)):
        raw = await r.lpop(DEPROV_KEY)
        if not raw:
            break
        try:
            if await _apply_one(db, cfg, wcfg, json.loads(raw)):
                done["processed"] += 1
        except DuoAdminError:
            done["failed"] += 1
            await r.rpush(DEPROV_KEY, raw)
    return done


# ── 인증 로그 수집 ───────────────────────────────────────


def _log_ms(lg: dict) -> int:
    """인증 기록의 시각(ms). timestamp 는 초 단위이므로 isotimestamp 를 우선한다."""
    try:
        return int(datetime.fromisoformat(str(lg["isotimestamp"])).timestamp() * 1000)
    except (KeyError, ValueError):
        return int(float(lg.get("timestamp") or 0) * 1000)


async def _first_seen(key: str) -> bool:
    """처음 확인한 기록이면 True(2일 보관). 경계 시각에서 같은 기록을 다시 받을 수 있다. Redis 장애 시에는 중복을 허용한다."""
    try:
        return bool(await (await _redis()).set(SEEN_PREFIX + key[:200], "1", nx=True, ex=2 * 86400))
    except Exception:  # noqa: BLE001
        return True


async def collect_once(db) -> dict:
    """인증 로그를 한 번 수집하고 결과 요약을 저장한다."""
    from app.admin import audit
    from app.auth import mfa
    from app.setup import config_store

    cfg = await get_config(db, reveal=True)
    status = {"last_run": int(time.time()), "ok": True, "error": None, "auth_total": 0, "denied": 0, "fraud": 0}
    maxtime = int(time.time() * 1000) - LOG_DELAY_MS
    mintime = max(cfg["log_cursor"], maxtime - MAX_BACKFILL_MS)
    try:
        if mintime < maxtime:
            # limit 은 문자열로 전달한다 — duo_client 5.7 은 정수 매개변수를 처리하지 못한다(mintime·maxtime 은 SDK 가 변환)
            resp = await _call(cfg, "get_authentication_log", api_version=2, mintime=mintime, maxtime=maxtime,
                               limit=str(LOG_PAGE), sort="ts:asc") or {}
            logs = resp.get("authlogs") or []
            status["auth_total"] = len(logs)
            last = mintime
            for lg in logs:
                result = str(lg.get("result") or "").lower()
                ts = _log_ms(lg)
                last = max(last, ts)
                name = (lg.get("user") or {}).get("name")
                if result not in ALERT_RESULTS or not await _first_seen(str(lg.get("txid") or f"{ts}:{name}:{result}")):
                    continue
                status["fraud" if result == "fraud" else "denied"] += 1
                ip = (lg.get("access_device") or {}).get("ip")
                await audit.log_action(db, None, f"duo.auth.{result}", "duo_user", name, {
                    "user": name, "factor": lg.get("factor"), "reason": lg.get("reason"), "ip": ip,
                    "application": (lg.get("application") or {}).get("name"), "txid": lg.get("txid"),
                    "ts": lg.get("isotimestamp"),
                }, ip)
                if result == "fraud":
                    mfa.notify_admins("Duo 부정 인증 신고",
                                      f"{name} 이(가) 본인이 요청하지 않은 Duo 인증을 신고했습니다(IP: {ip or '-'}). "
                                      "비밀번호가 유출되었을 수 있으므로 본인에게 확인하고 비밀번호를 변경하도록 안내하십시오.")
            # 한 쪽을 가득 채운 경우에는 남은 기록이 있을 수 있으므로 마지막 기록의 시각부터 이어서 수집한다
            await config_store.set(db, PREFIX + "log_cursor", str(last + 1 if len(logs) >= LOG_PAGE else maxtime))
            await db.commit()
    except DuoAdminError as e:
        status.update(ok=False, error=str(e))
    try:
        await (await _redis()).set(STATUS_KEY, json.dumps(status), ex=86400)
    except Exception:  # noqa: BLE001
        pass
    return status


async def read_status() -> dict | None:
    try:
        raw = await (await _redis()).get(STATUS_KEY)
        return json.loads(raw) if raw else None
    except Exception:  # noqa: BLE001
        return None


async def run_loop() -> None:
    """1분마다 설정을 확인하고, 켜져 있으면 한 워커만 수집과 계정 반영을 수행한다."""
    from app.db.session import async_session
    from app.jobs.lock import run_exclusive

    install()

    async def collect() -> None:
        async with async_session() as db:
            await collect_once(db)

    async def deprovision() -> None:
        async with async_session() as db:
            await process_deprovision(db)

    while True:
        await asyncio.sleep(60)
        try:
            async with async_session() as db:
                cfg = await get_config(db)
            if not configured(cfg):
                continue
            if cfg["deprovision_action"] != "off":
                await run_exclusive("duo-deprovision", 55, deprovision)
            if cfg["collect_enabled"]:
                await run_exclusive("duo-collector", cfg["interval_minutes"] * 60 - 5, collect)
        except Exception:  # noqa: BLE001 — 한 번의 오류로 루프를 종료하지 않는다
            logger.exception("[duo-admin] 주기 작업 오류")
