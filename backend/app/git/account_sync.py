"""워크스페이스 정지·삭제·재활성화 → Gitea 계정 반영.

워크스페이스에서 사용자를 정지하거나 지워도 Gitea 계정은 그대로라서, 발급해 둔 액세스 토큰(HTTP 기본 인증)·
등록한 SSH 키·열린 Gitea 웹 세션으로 저장소에 계속 접근할 수 있다. 이 모듈이 그 상태를 Gitea 에 반영한다.

  * 정지·삭제 — 연결된 Gitea 계정(app/git/identity.py 와 같은 연결 규칙)을 로그인 금지(prohibit_login)로
    바꾸고 SSH 공개키를 지운다. Gitea 는 로그인 금지를 웹 세션·API 토큰·HTTP 기본 인증·SSH 모두에서 매 요청
    검사하므로 이미 발급된 토큰과 열린 세션도 함께 막힌다. 액세스 토큰 자체는 Gitea 관리자 API 로 지울 수 없다
    (그 사용자 본인의 기본 인증이 필요) — 로그인 금지가 그 역할을 대신한다. Gitea 계정은 지우지 않는다
    (저장소·이슈 기록 보존, 이름 재사용 방지).
  * 재활성화 — 같은 계정의 로그인 금지를 푼다(정지→활성 전환일 때만. 주기 대조는 풀지 않는다). 이 모듈이
    막은 계정(system_settings 의 gitacct.blocked:<login> 표식)만 푼다 — Gitea 관리자가 직접 로그인 금지로 둔
    계정이나 승인 대기 사용자의 승인처럼 이 모듈과 무관한 금지는 건드리지 않는다.

반영 경로
  * 사용자 행 변경 이벤트(SQLAlchemy 세션 훅) — 관리 화면 비활성화·일괄 정지·삭제·승인 등 어느 경로든 is_active
    가 바뀌거나 행이 지워지면 커밋 뒤에 반영을 시도한다.
  * 실패하면 Redis 대기열(git:acct:pending)에 남기고 감사 로그(git.account_sync_failed)를 쓴다. 주기 루프가
    지수 간격(1분에서 시작, 최대 1시간)으로 다시 시도하고, MAX_ATTEMPTS 회를 넘기면 포기 목록
    (git:acct:failed)으로 옮기고 감사 로그(git.account_sync_gave_up)를 쓴다. 막기(정지·삭제)는 주기 대조가
    안전망이다.
  * 명시 연결(gitea_login)이 있는 사용자를 지우면 같은 트랜잭션에 감사 행(git.link_deleted_user)을 남긴다.
    훅과 대기열이 모두 실패해도 주기 대조가 이 행으로 그 Gitea 계정을 찾아 막는다(OIDC 계정이 아니면 Gitea
    쪽 정보만으로는 워크스페이스 사용자와 이을 수 없기 때문이다).
  * 15분 주기 대조 — Gitea 사용자 전체를 훑어, 연결된 워크스페이스 사용자가 비활성이거나 없어진(삭제된) 계정을
    로그인 금지로 맞춘다. text() 로 직접 바꾼 행, 이벤트 누락, 이 기능 도입 전에 생긴 고아 계정이 여기서 정리된다.
    삭제된 사용자의 OIDC 계정은 워크스페이스 인증 원본에 속한 것만 대상으로 한다(workspace_source_ids).

관리자 토큰의 주인 계정은 어떤 경우에도 로그인 금지로 바꾸지 않는다(바꾸면 백엔드의 Gitea 연동 전체가 멈춘다).
관리 설정 git.account_sync = "off" 이면 이 모듈은 아무것도 하지 않는다(기본 켜짐).
관리 토큰에 read:admin·write:admin·read:user 범위가 없으면 반영이 불가능하므로, 주기 루프는 시작할 때와
그 뒤 주기적으로 범위를 점검해 경고 로그를 남기고 그동안 대기열 처리·대조를 쉰다(헛된 재시도를 막는다).
"""
from __future__ import annotations

import asyncio
import json
import logging
import time

from sqlalchemy import event, inspect, select
from sqlalchemy.orm import Session

from app.config import get_settings
from app.db.models import AuditLog, SystemSetting, User
from app.git import gitea
from app.git import identity

logger = logging.getLogger(__name__)

SETTING_KEY = "git.account_sync"
PENDING_KEY = "git:acct:pending"
FAILED_KEY = "git:acct:failed"
RETRY_INTERVAL = 60
BACKOFF_MAX = 3600
MAX_ATTEMPTS = 60
#: 이 모듈이 로그인 금지로 바꾼 계정의 표식(system_settings 키 접두어, 뒤에 소문자 login)
MARK_PREFIX = "gitacct.blocked:"
#: 명시 연결이 있던 사용자를 지울 때 남기는 감사 행(주기 대조의 근거)
TOMBSTONE_ACTION = "git.link_deleted_user"
SWEEP_INTERVAL = 15 * 60
_FLAG = "gitea_acct_changes"
_installed = False
_pending_tasks: set[asyncio.Task] = set()


# ── 판정 ──


def gitea_configured() -> bool:
    return bool(get_settings().gitea_token)


async def sync_enabled(db) -> bool:
    try:
        raw = await db.scalar(select(SystemSetting.value).where(SystemSetting.key == SETTING_KEY))
    except Exception:  # noqa: BLE001
        return True
    return (raw or "").strip().lower() not in ("off", "false", "0")


async def _linked_accounts(user_id: str, explicit_login: str | None) -> list[dict]:
    """이 워크스페이스 사용자에 연결된 Gitea 계정(관리자 시야 정보) 목록."""
    out: dict[str, dict] = {}
    if explicit_login:
        info = await gitea.admin_get_user(explicit_login)
        if info:
            out[str(info.get("login") or explicit_login).lower()] = info
    for info in await gitea.admin_find_by_login_name(str(user_id)):
        if identity.is_oidc_account_of(info, user_id):
            out[str(info.get("login") or "").lower()] = info
    return [v for k, v in out.items() if k]


def _mark_key(login: str) -> str:
    return MARK_PREFIX + login.lower()


async def _set_mark(login: str, user_id: str | None) -> None:
    """이 모듈이 막았다는 표식. 실패해도 막기는 유지된다(풀 때 표식이 없으면 풀지 않을 뿐 — 보수적)."""
    from app.db.session import async_session

    try:
        async with async_session() as db:
            key = _mark_key(login)
            val = json.dumps({"user_id": user_id, "at": time.time()})
            row = await db.get(SystemSetting, key)
            if row:
                row.value = val
            else:
                db.add(SystemSetting(key=key, value=val))
            await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("[git-acct] 막기 표식 기록 실패(%s): %s", login, e)


async def _has_mark(login: str) -> bool:
    from app.db.session import async_session

    async with async_session() as db:
        return (await db.get(SystemSetting, _mark_key(login))) is not None


async def _clear_mark(login: str) -> None:
    from sqlalchemy import delete

    from app.db.session import async_session

    try:
        async with async_session() as db:
            await db.execute(delete(SystemSetting).where(SystemSetting.key == _mark_key(login)))
            await db.commit()
    except Exception as e:  # noqa: BLE001
        logger.warning("[git-acct] 막기 표식 삭제 실패(%s): %s", login, e)


async def _block(info: dict, owner: str | None, user_id: str | None = None) -> dict:
    login = str(info.get("login") or "")
    if owner and login.lower() == owner.lower():
        logger.warning("[git-acct] 관리자 토큰 주인 계정(%s)은 로그인 금지로 바꾸지 않음", login)
        return {"login": login, "skipped": "token_owner"}
    changed = False
    if not info.get("prohibit_login"):
        await gitea.admin_set_prohibit_login(info, True)
        changed = True
        # 이미 막혀 있던 계정(Gitea 관리자가 직접 막은 경우 등)에는 표식을 남기지 않는다 — 재활성화 때 풀지 않게
        await _set_mark(login, user_id)
    keys = await gitea.admin_delete_ssh_keys(login)
    return {"login": login, "prohibited": changed, "ssh_keys_deleted": keys}


async def _unblock(info: dict) -> dict:
    login = str(info.get("login") or "")
    if not info.get("prohibit_login"):
        if login:
            await _clear_mark(login)
        return {"login": login, "restored": False}
    if not await _has_mark(login):
        # 이 모듈이 막은 계정이 아니다(Gitea 에서 직접 금지, 승인 대기 사용자의 첫 활성화 등) — 그대로 둔다
        return {"login": login, "restored": False, "kept": "not_blocked_by_sync"}
    await gitea.admin_set_prohibit_login(info, False)
    await _clear_mark(login)
    return {"login": login, "restored": True}


async def _audit(action: str, user_id: str, details: dict) -> None:
    try:
        from app.admin import audit
        from app.db.session import async_session

        async with async_session() as db:
            await audit.log_action(db, None, action, "user", user_id, details)
    except Exception as e:  # noqa: BLE001
        logger.warning("[git-acct] 감사 기록 실패(%s): %s", action, e)


async def apply_user(user_id: str, *, explicit_login: str | None = None, restore: bool = False) -> list[dict]:
    """한 사용자의 현재 상태를 Gitea 에 반영한다. 실패하면 예외(호출자가 대기열에 남긴다).

    explicit_login: 지워진 사용자처럼 행이 없을 때 쓰는 명시 연결 값.
    restore: 활성 사용자일 때 로그인 금지를 풀지 여부(정지→활성 전환에서만 True)."""
    from app.db.session import async_session

    async with async_session() as db:
        if not await sync_enabled(db):
            return []
        user = await db.get(User, user_id)
        blocked = user is None or not user.is_active
        login_hint = (getattr(user, "gitea_login", None) if user is not None else explicit_login) or None
    if not blocked and not restore:
        return []
    accounts = await _linked_accounts(user_id, login_hint)
    if not accounts:
        return []
    results: list[dict] = []
    owner = await gitea.admin_token_owner() if blocked else None
    for info in accounts:
        results.append(await _block(info, owner, user_id) if blocked else await _unblock(info))
    identity.invalidate(user_id)
    acted = [r for r in results if r.get("prohibited") or r.get("ssh_keys_deleted") or r.get("restored")]
    if acted:
        await _audit("git.account_block" if blocked else "git.account_restore", user_id,
                     {"accounts": acted, "deleted": user is None})
    return results


# ── 대기열 ──


async def _redis():
    from app.chat.redis_client import get_redis
    return await get_redis()


async def enqueue(user_id: str, *, explicit_login: str | None = None, restore: bool = False) -> None:
    r = await _redis()
    prev = await r.hget(PENDING_KEY, user_id)
    item = {"explicit_login": explicit_login, "restore": restore, "attempts": 0, "since": time.time()}
    if prev:
        try:
            old = json.loads(prev)
            item["attempts"] = int(old.get("attempts") or 0)
            item["since"] = old.get("since") or item["since"]
            item["explicit_login"] = explicit_login or old.get("explicit_login")
        except (TypeError, ValueError):
            pass
    # 새 변경이 들어오면 대기 간격 없이 바로 다시 시도한다(item 에 next_at 을 싣지 않는다)
    await r.hset(PENDING_KEY, user_id, json.dumps(item))


def backoff_seconds(attempts: int) -> float:
    """attempts 회 실패한 뒤 다음 시도까지의 간격 — 1분에서 두 배씩, 최대 1시간."""
    return float(min(RETRY_INTERVAL * (2 ** max(0, attempts - 1)), BACKOFF_MAX))


async def process_one(user_id: str, item: dict) -> bool:
    """한 건 처리. 성공하면 대기열에서 빼고 True."""
    try:
        await apply_user(user_id, explicit_login=item.get("explicit_login"), restore=bool(item.get("restore")))
    except Exception as e:  # noqa: BLE001
        attempts = int(item.get("attempts") or 0) + 1
        item["attempts"] = attempts
        item["error"] = f"{type(e).__name__}: {e}"[:300]
        item["next_at"] = time.time() + backoff_seconds(attempts)
        gave_up = attempts >= MAX_ATTEMPTS
        try:
            r = await _redis()
            if gave_up:
                await r.hset(FAILED_KEY, user_id, json.dumps(item))
                await r.hdel(PENDING_KEY, user_id)
            else:
                await r.hset(PENDING_KEY, user_id, json.dumps(item))
        except Exception:  # noqa: BLE001
            pass
        if attempts == 1:
            await _audit("git.account_sync_failed", user_id, {"error": item["error"], "restore": bool(item.get("restore"))})
        if gave_up:
            await _audit("git.account_sync_gave_up", user_id,
                         {"error": item["error"], "attempts": attempts, "restore": bool(item.get("restore"))})
        logger.warning("[git-acct] 반영 실패(%s, %d회%s): %s", user_id, attempts,
                       ", 포기" if gave_up else "", item["error"])
        return False
    try:
        await (await _redis()).hdel(PENDING_KEY, user_id)
    except Exception:  # noqa: BLE001
        pass
    return True


async def process_pending() -> int:
    if not gitea_configured():
        return 0
    r = await _redis()
    rows = await r.hgetall(PENDING_KEY)
    done = 0
    now = time.time()
    for k, v in (rows or {}).items():
        uid = k.decode() if isinstance(k, bytes) else str(k)
        try:
            item = json.loads(v)
        except (TypeError, ValueError):
            item = {}
        try:
            if float(item.get("next_at") or 0) > now:
                continue  # 지수 간격 대기 중
        except (TypeError, ValueError):
            pass
        if await process_one(uid, item):
            done += 1
    return done


async def _handle_change(user_id: str, explicit_login: str | None, restore: bool) -> None:
    if not gitea_configured():
        return
    try:
        await enqueue(user_id, explicit_login=explicit_login, restore=restore)
    except Exception as e:  # noqa: BLE001 — Redis 가 없어도 바로 한 번은 시도한다(주기 대조가 안전망)
        logger.warning("[git-acct] 대기열 기록 실패(%s): %s", user_id, e)
    await process_one(user_id, {"explicit_login": explicit_login, "restore": restore, "attempts": 0})


# ── 주기 대조 ──


def workspace_source_ids(accounts: list[dict], known_user_ids) -> set[int]:
    """워크스페이스 OIDC 를 가리키는 Gitea 인증 원본 id.

    인증 원본 목록을 조회하는 Gitea API 가 없으므로, 워크스페이스 사용자 id 와 일치하는 login_name 을 가진 계정이
    하나라도 속한 원본을 워크스페이스 원본으로 판정한다. 다른 OIDC 제공자(sub 가 UUID 인 제품이 많다)를 함께
    등록한 Gitea 에서 그 제공자의 계정을 "삭제된 워크스페이스 사용자"로 오인하지 않기 위한 조건이다."""
    return {int(a.get("source_id") or 0) for a in accounts
            if int(a.get("source_id") or 0) > 0 and str(a.get("login_name") or "") in known_user_ids}


async def sweep_once() -> dict:
    """Gitea 사용자 전체를 확인하여 비활성·삭제된 워크스페이스 사용자에 연결된 계정을 로그인 금지로 맞춘다."""
    from app.db.session import async_session

    stats = {"checked": 0, "blocked": 0, "skipped": 0}
    if not gitea_configured():
        return stats
    async with async_session() as db:
        if not await sync_enabled(db):
            return stats
        rows = (await db.execute(select(User.id, User.is_active, User.gitea_login))).all()
        tombs = (await db.execute(
            select(AuditLog.resource_id, AuditLog.details).where(AuditLog.action == TOMBSTONE_ACTION)
        )).all()
    active_by_id = {str(uid): bool(act) for uid, act, _ in rows}
    by_explicit = {str(gl).lower(): (str(uid), bool(act)) for uid, act, gl in rows if gl}
    # 삭제된 사용자의 명시 연결 — 현재 다른 사용자가 같은 계정을 연결하고 있으면 그 연결이 우선한다
    for rid, details in tombs:
        try:
            gl = str((json.loads(details or "{}") or {}).get("gitea_login") or "").lower()
        except (TypeError, ValueError):
            continue
        if gl and rid and gl not in by_explicit and str(rid) not in active_by_id:
            by_explicit[gl] = (str(rid), False)
    owner = await gitea.admin_token_owner()
    accounts: list[dict] = []
    for page in range(1, 201):
        users = await gitea.admin_list_users(page)
        accounts.extend(users)
        if len(users) < 50:
            break
    sources = workspace_source_ids(accounts, active_by_id)
    for info in accounts:
        stats["checked"] += 1
        login = str(info.get("login") or "")
        if not login:
            continue
        uid: str | None = None
        blocked = False
        ln = str(info.get("login_name") or "")
        if login.lower() in by_explicit:
            uid, act = by_explicit[login.lower()]
            blocked = not act
        elif int(info.get("source_id") or 0) in sources and identity.UUID_RE.match(ln):
            uid = ln
            blocked = not active_by_id.get(ln, False)
        if not uid or not blocked or info.get("prohibit_login"):
            continue  # 이미 로그인 금지인 계정은 금지 시점에 SSH 키도 삭제되었다
        try:
            res = await _block(info, owner, uid)
        except gitea.GiteaPermissionError:
            raise  # 범위 부족은 계정마다 반복하지 않고 대조 전체를 중단한다
        except Exception as e:  # noqa: BLE001
            logger.warning("[git-acct] 대조 중 로그인 금지 실패(%s): %s", login, e)
            continue
        if res.get("skipped"):
            stats["skipped"] += 1
            continue
        stats["blocked"] += 1
        identity.invalidate(uid)
        await _audit("git.account_block", uid, {"accounts": [res], "deleted": uid not in active_by_id, "by": "sweep"})
    return stats


async def run_loop() -> None:
    """사용자 행 훅 설치(모든 워커) + 백그라운드 루프(한 워커만, Redis 락). 대기열 재시도 1분, 전체 대조 15분."""
    from app.jobs.lock import try_acquire

    install()
    await asyncio.sleep(30)
    last_sweep = 0.0
    last_scope_warn = 0.0
    first = True
    while True:
        try:
            if gitea_configured() and await try_acquire("git:acct:sync", ttl=RETRY_INTERVAL - 5):
                missing = await gitea.missing_admin_scopes()
                if missing:
                    if first or time.monotonic() - last_scope_warn >= 3600:
                        last_scope_warn = time.monotonic()
                        logger.warning("[git-acct] %s", gitea.scope_warning(missing))
                    first = False
                    await asyncio.sleep(RETRY_INTERVAL)
                    continue
                first = False
                await process_pending()
                if time.monotonic() - last_sweep >= SWEEP_INTERVAL:
                    last_sweep = time.monotonic()
                    st = await sweep_once()
                    if st["blocked"]:
                        logger.info("[git-acct] 대조: %s", st)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[git-acct] 주기 작업 실패: %s", e)
        await asyncio.sleep(RETRY_INTERVAL)


# ── 사용자 행 변경 훅 ──


def _before_flush(session: Session, _ctx, _instances) -> None:
    changes: dict = session.info.setdefault(_FLAG, {})
    for obj in session.deleted:
        if isinstance(obj, User) and obj.id:
            changes[str(obj.id)] = {"explicit_login": obj.gitea_login, "restore": False}
            if obj.gitea_login:
                # 삭제와 같은 트랜잭션에 명시 연결을 남긴다 — 훅·대기열이 실패해도 주기 대조가 이 계정을 막는다
                session.add(AuditLog(actor_id=None, action=TOMBSTONE_ACTION, resource_type="user",
                                     resource_id=str(obj.id),
                                     details=json.dumps({"gitea_login": obj.gitea_login, "username": obj.username},
                                                        ensure_ascii=False)))
    for obj in session.dirty:
        if not isinstance(obj, User):
            continue
        try:
            hist = inspect(obj).attrs["is_active"].history
        except Exception:  # noqa: BLE001
            continue
        if not hist.has_changes():
            continue
        was = bool(hist.deleted[0]) if hist.deleted else None
        now = bool(obj.is_active)
        if was is now:
            continue
        # 이전 값을 모르면(속성이 만료된 채 바뀜) 활성화는 복구 시도로 본다 — 실제로 푸는 것은 이 모듈이 막은
        # 계정(표식이 있는 계정)뿐이라 안전하다
        changes[str(obj.id)] = {"explicit_login": obj.gitea_login, "restore": now and was is not True}
    if not changes:
        session.info.pop(_FLAG, None)


def _after_commit(session: Session) -> None:
    changes = session.info.pop(_FLAG, None)
    if not changes:
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    for uid, c in changes.items():
        task = loop.create_task(_handle_change(uid, c.get("explicit_login"), bool(c.get("restore"))))
        _pending_tasks.add(task)
        task.add_done_callback(_pending_tasks.discard)


def _after_rollback(session: Session) -> None:
    session.info.pop(_FLAG, None)


def install() -> None:
    """run_loop 가 기동 시 한 번 호출한다. 시험은 필요할 때만 설치한다."""
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _before_flush)
    event.listen(Session, "after_commit", _after_commit)
    event.listen(Session, "after_rollback", _after_rollback)
    _installed = True


def uninstall() -> None:
    global _installed
    if not _installed:
        return
    event.remove(Session, "before_flush", _before_flush)
    event.remove(Session, "after_commit", _after_commit)
    event.remove(Session, "after_rollback", _after_rollback)
    _installed = False
