"""메일 디렉터리의 관리 — 계정 파일에서 가져오기, 계정 파일로 내보내기(원복), 서비스 사서함·별칭·예약 주소.

`python -m app.cli mail-directory …` 가 사용한다. 전환과 원복 절차는 docs/operate.md "메일 디렉터리"에 기술한다.

메일서버의 계정 파일(ws-mailserver 의 /tmp/docker-mailserver)은 docker exec 로 읽고 쓴다. 비밀번호 해시는 출력하지 않는다.
"""

from __future__ import annotations

import asyncio
import json
import re
import secrets
from dataclasses import dataclass, field
from datetime import datetime, timezone

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.db.models import AuditLog, User
from app.mail import directory as d
from app.mail.directory_models import KIND_ALIAS, KIND_FORWARD, KIND_MAILBOX, KIND_RETIRED, MailRoute

CONFIG_DIR = "/tmp/docker-mailserver"
FILES = ("postfix-accounts.cf", "postfix-virtual.cf", "postfix-regexp.cf", "dovecot-quotas.cf")
# 메일서버가 실제로 적용한 방식(mailserver/config/user-patches.sh 가 기록)
MODE_MARKER = "/etc/ws-mail-directory-mode"
# 가져오기가 만든 경로의 표시. 다시 가져오면 이 표시가 있는 경로만 계정 파일에 맞춰 갱신·삭제한다
IMPORT_NOTE = "계정 파일에서 가져옴"
UNUSABLE = "로그인할 수 없는 값"


class DirectoryError(Exception):
    """요청을 처리할 수 없다. 메시지는 관리자에게 그대로 표시한다."""


# ── 메일서버의 계정 파일 ────────────────────────────────────


async def _exec(args: list[str], stdin: str | None = None) -> tuple[int, str]:
    from app.mail import mailserver

    return await asyncio.to_thread(mailserver._docker_exec, args, stdin)


async def read_files() -> dict[str, str]:
    out: dict[str, str] = {}
    for name in FILES:
        rc, text = await _exec(["sh", "-c", f"cat {CONFIG_DIR}/{name} 2>/dev/null || true"])
        if rc != 0:
            raise DirectoryError("메일서버 컨테이너(ws-mailserver)의 계정 파일을 읽을 수 없습니다. 컨테이너가 실행 중인지 확인하십시오")
        out[name] = text
    return out


async def server_mode() -> str | None:
    """메일서버가 적용 중인 방식(on | off). 확인할 수 없으면 None(컨테이너 중지, 이전 버전의 설정)."""
    rc, text = await _exec(["cat", MODE_MARKER])
    return text.strip() if rc == 0 and text.strip() in ("on", "off") else None


def _lines(text: str) -> list[str]:
    return [ln.strip() for ln in (text or "").splitlines() if ln.strip() and not ln.strip().startswith("#")]


def parse_accounts(text: str) -> dict[str, tuple[str, str]]:
    """{주소: (해시, 추가 속성)}. 같은 주소가 여러 번 있으면 첫 줄을 사용한다."""
    out: dict[str, tuple[str, str]] = {}
    for ln in _lines(text):
        addr, _, rest = ln.partition("|")
        password, _, extra = rest.partition("|")
        out.setdefault(d.norm(addr), (password.strip(), extra.strip()))
    return out


def parse_virtual(text: str) -> dict[str, list[str]]:
    out: dict[str, list[str]] = {}
    for ln in _lines(text):
        src, *rest = ln.split(None, 1)
        out.setdefault(d.norm(src), [d.norm(t) for t in re.split(r"[,\s]+", rest[0] if rest else "") if t])
    return out


# ── 가져오기 ────────────────────────────────────────────────


@dataclass
class ImportResult:
    items: list[tuple[str, str, str]] = field(default_factory=list)      # (주소, 처리, 설명)
    problems: list[str] = field(default_factory=list)                    # 확인하지 않으면 적용하지 않는 항목
    no_mailbox: list[str] = field(default_factory=list)                  # 사서함이 없는 사용자
    app_password: list[str] = field(default_factory=list)                # 전환 후 메일 앱에 앱 비밀번호가 필요한 사용자
    differences: list[str] = field(default_factory=list)                 # 전환하면 수신 판정이 달라지는 주소


async def _deleted_usernames(db: AsyncSession) -> set[str]:
    rows = (await db.execute(select(AuditLog.details).where(AuditLog.action == "user.delete"))).scalars().all()
    out = set()
    for raw in rows:
        try:
            out.add(d.norm(json.loads(raw or "{}").get("username")))
        except (ValueError, AttributeError):
            continue
    return out - {""}


async def import_accounts(db: AsyncSession, files: dict[str, str], *, retire: set[str] = frozenset(),
                          keep: set[str] = frozenset(), assign_missing: bool = False) -> ImportResult:
    """계정 파일의 내용을 디렉터리에 반영한다. 커밋은 호출자가 수행한다. 여러 번 실행해도 결과가 같다.

    - 이메일이 같은 로컬·LDAP 사용자의 계정 → 그 사용자의 사서함
    - 삭제된 사용자(감사 기록 기준)의 계정과 retire 로 지정한 주소 → 예약. keep 으로 지정하면 서비스 사서함으로 가져온다
    - 그 밖의 계정 → 서비스 사서함. 비밀번호 해시를 그대로 사용한다
    - 별칭 → 별칭. 대상 주소가 사용자의 사서함이면 전달, 서비스 사서함이면 그 사서함의 전달 대상으로 저장한다
    """
    res = ImportResult()
    accounts, virtual = parse_accounts(files.get(FILES[0], "")), parse_virtual(files.get(FILES[1], ""))
    if not accounts:
        raise DirectoryError("계정 파일에 계정이 없습니다. 내장 메일서버를 사용하는 설치인지 확인하십시오")
    if quotas := _lines(files.get(FILES[3], "")):
        res.problems.append(f"사서함별 용량 제한(dovecot-quotas.cf, {len(quotas)}건)은 가져오지 않습니다. 전환하면 적용되지 않습니다")
    if regexps := _lines(files.get(FILES[2], "")):
        res.items.append(("(정규식 별칭)", "유지", f"postfix-regexp.cf {len(regexps)}건은 전환 후에도 메일서버가 처리합니다"))

    users = (await db.execute(select(User).order_by(User.created_at))).scalars().all()
    by_box = {d.norm(u.mail_address): u for u in users if u.mail_address}
    routes = {r.address: r for r in (await db.execute(select(MailRoute))).scalars()}
    deleted, primary = await _deleted_usernames(db), d.primary_domain()
    imported: set[str] = set()

    async def drop(addr: str) -> None:
        await db.delete(routes.pop(addr))
        await db.flush()

    def put(addr: str, kind: str, **values) -> MailRoute:
        r = routes.get(addr)
        if r is None:
            r = routes[addr] = MailRoute(address=addr, note=IMPORT_NOTE)
            db.add(r)
        r.kind = kind
        for k, v in values.items():
            setattr(r, k, v)
        imported.add(addr)
        return r

    for addr, (password, extra) in accounts.items():
        parts = d.split(addr)
        if not parts or "+" in parts[0]:
            res.problems.append(f"{addr}: 지원하지 않는 형식의 주소이므로 가져오지 않습니다")
            continue
        if extra:
            res.problems.append(f"{addr}: 계정 파일의 추가 속성({extra})은 가져오지 않습니다")
        route = routes.get(addr)
        if route is not None and route.note != IMPORT_NOTE:
            res.items.append((addr, "유지", f"이미 등록된 주소({route.kind})"))
            continue
        same = [u for u in users if d.norm(u.email) == addr and not u.mail_address]
        owners = [by_box[addr]] if addr in by_box else [u for u in same if (u.auth_source or "local") in ("local", "ldap")]
        if len(owners) > 1:
            res.problems.append(f"{addr}: 이메일이 같은 계정이 둘 이상입니다({', '.join(u.username for u in owners)}). "
                                "하나만 남기거나 사용자의 이메일을 변경한 후 다시 실행하십시오")
            continue
        if owners:
            u = owners[0]
            if route is not None:
                await drop(addr)
            u.mail_address, by_box[addr] = addr, u
            res.items.append((addr, "사용자", f"{u.username}{'' if u.is_active else ' (비활성)'}"))
            if not u.password_hash:
                res.app_password.append(f"{u.username} <{addr}>")
        elif addr in retire or (addr not in keep and parts[1] == primary and parts[0] in deleted):
            put(addr, KIND_RETIRED, password_hash=None, targets=None)
            res.items.append((addr, "예약", "삭제된 사용자의 주소 — 수신과 로그인을 거부합니다" if addr not in retire else "지정에 따라 폐기"))
        else:
            put(addr, KIND_MAILBOX, password_hash=password or None, targets=None)
            res.items.append((addr, "서비스 사서함", f"외부 IdP 계정 {same[0].username} 의 이메일과 같음" if same else ""))
            if not d.can_verify(password):
                res.problems.append(f"{addr}: 비밀번호 해시의 형식을 지원하지 않아 로그인할 수 없습니다. 전환 후 set-mailbox 로 비밀번호를 다시 지정하십시오")
    await db.flush()

    for src, targets in virtual.items():
        whole = src.startswith("@")
        bad = [t for t in targets if not (d.split(t) or (t.startswith("@") and d.split("x" + t)))]
        if not targets or bad or not d.split("x" + src if whole else src) or (len(targets) > 1 and any(t.startswith("@") for t in targets)):
            res.problems.append(f"{src}: 지원하지 않는 형식의 별칭이므로 가져오지 않습니다")
            continue
        route = routes.get(src)
        if route is not None and route.note != IMPORT_NOTE:
            res.items.append((src, "유지", f"이미 등록된 주소({route.kind})"))
            continue
        text = ", ".join(targets)
        if src in by_box:
            put(src, KIND_FORWARD, targets=targets)
            res.items.append((src, "전달", text))
        elif src in accounts and route is not None and route.kind == KIND_MAILBOX:
            route.targets = targets
            res.items.append((src, "서비스 사서함의 전달", text))
        else:
            put(src, KIND_ALIAS, targets=targets, password_hash=None)
            res.items.append((src, "별칭", text))
    await db.flush()

    for addr in [a for a, r in routes.items() if r.note == IMPORT_NOTE and a not in imported]:
        await drop(addr)
        res.items.append((addr, "삭제", "계정 파일에 없음"))

    for u in users:
        if u.mail_address or (u.auth_source or "local") not in ("local", "ldap") or d.norm(u.email).rpartition("@")[2] != primary:
            continue
        if assign_missing and u.is_active and await d.assign_mailbox(db, u, allow_system=True, legacy=False):
            res.items.append((d.norm(u.mail_address), "사용자", f"{u.username} — 계정 파일에 없어 새로 부여"))
        elif u.is_active or u.last_login_at is not None:
            res.no_mailbox.append(f"{u.username} <{u.email}>")
    await db.flush()
    res.differences = await differences(db, files)
    return res


async def differences(db: AsyncSession, files: dict[str, str]) -> list[str]:
    """계정 파일의 모든 주소에 대해 두 방식의 수신 판정을 비교하여 달라지는 것만 반환한다."""
    accounts, virtual = parse_accounts(files.get(FILES[0], "")), parse_virtual(files.get(FILES[1], ""))
    out = []
    for addr in dict.fromkeys((*accounts, *(a for a in virtual if not a.startswith("@")))):
        # 계정 파일 방식에서는 도메인 전체 전달(@domain)이 사서함보다 우선한다
        whole = virtual.get(addr[addr.rfind("@"):])
        if whole and whole[0].startswith("@"):
            whole = [addr.rpartition("@")[0] + whole[0]]
        old = virtual.get(addr) or whole or [addr]
        alias = await d.lookup_alias(db, addr)
        new = alias.split(",") if alias else ([addr] if await d.lookup_mailbox(db, addr) else [])
        if set(old) != set(new):
            out.append(f"{addr}: {', '.join(old)} → {', '.join(new) or '수신 거부'}")
    for src, targets in virtual.items():
        if src.startswith("@") and await d.lookup_domain(db, src) is None:
            out.append(f"{src}: {', '.join(targets)} → 수신 거부")
    return out


async def apply_import(db: AsyncSession, res: ImportResult) -> None:
    from app.setup import config_store

    await config_store.set(db, d.READY_KEY, "1")
    kinds = {}
    for _, kind, _ in res.items:
        kinds[kind] = kinds.get(kind, 0) + 1
    audit.stage_action(db, None, "mail.directory.import", "mail", None, {"counts": kinds, "problems": len(res.problems)})
    await db.commit()


# ── 새 메일 서버의 초기 등록 ────────────────────────────────


@dataclass
class InitResult:
    added: list[tuple[str, str, str]] = field(default_factory=list)      # (주소, 구분, 설명)
    skipped: list[str] = field(default_factory=list)                     # 주소를 부여하지 못한 사용자
    ready: bool = False                                                  # 이번 실행에서 조회를 시작했는지 여부


async def initialize(db: AsyncSession) -> InitResult:
    """메일 디렉터리 방식으로 새로 설치한 메일 서버의 계정을 등록하고 조회를 시작한다. 여러 번 실행해도 결과가 같다.

    설치 관리자가 첫 관리자를 생성한 직후와, 설치 후 메일 구역을 켤 때 실행한다. 계정 파일을 사용하던 메일 서버에는 import 를
    사용한다 — 아직 가져오지 않았고 계정 파일에 여기서 등록하지 않는 계정이 있으면 적용하지 않는다.

    - 시스템 메일의 발신 계정(SMTP_USER) → 서비스 사서함
    - 사서함이 없는 로컬 사용자 → <사용자명>@<DOMAIN>. 메일 구역이 없던 동안의 계정은 이메일의 도메인이 접속 주소일 수 있으므로
      이메일과 비교하지 않는다. LDAP 계정은 로그인할 때와 같은 기준으로 부여하고, 승인 대기 중인 계정은 제외한다(승인할 때 부여한다)
    """
    from app.admin.settings import builtin_mailserver_enabled
    from app.setup import config_store

    _require_on()
    if not await builtin_mailserver_enabled(db):
        raise DirectoryError("내장 메일서버를 사용하지 않는 설치입니다")
    s, res, primary = d.get_settings(), InitResult(), d.primary_domain()
    if d.is_builtin_host(s.smtp_host) and (parts := d.split(s.smtp_user)) and parts[1] == primary and s.smtp_password:
        a = d.norm(s.smtp_user)
        taken = (await db.execute(select(MailRoute.id).where(MailRoute.address == a))).first() or await d._user_by_mailbox(db, a)
        if not taken:
            db.add(MailRoute(address=a, kind=KIND_MAILBOX, note="시스템 메일의 발신 계정",
                             password_hash=await asyncio.to_thread(d.hash_mailbox_password, s.smtp_password)))
            await db.flush()
            res.added.append((a, "서비스 사서함", "시스템 메일의 발신 계정"))
    for u in (await db.execute(select(User).where(User.mail_address.is_(None)).order_by(User.created_at))).scalars().all():
        source = u.auth_source or "local"
        if source not in ("local", "ldap") or not (u.is_active or u.suspended_at is not None or u.last_login_at is not None):
            continue
        address = f"{d.norm(u.username)}@{primary}" if source == "local" else None
        if await d.assign_mailbox(db, u, address=address, allow_system=bool(u.is_admin), legacy=False):
            res.added.append((d.norm(u.mail_address), "사용자", u.username))
        elif source == "local":
            res.skipped.append(u.username)
    await db.flush()
    if not await d.ready(db):
        extra = [x for x in parse_accounts((await read_files())[FILES[0]]) if await d.lookup_mailbox(db, x) is None]
        if extra:
            raise DirectoryError(f"메일서버의 계정 파일에 등록되지 않은 계정이 있습니다: {', '.join(extra[:10])}. 사용하던 메일 서버이면 "
                                 "mail-directory import 로 계정을 가져오십시오")
        await config_store.set(db, d.READY_KEY, "1")
        res.ready = True
    if res.added or res.ready:
        audit.stage_action(db, None, "mail.directory.init", "mail", None, {"added": len(res.added), "ready": res.ready})
    await db.commit()
    return res


# ── 내보내기(원복) ──────────────────────────────────────────


@dataclass
class ExportResult:
    accounts: str
    virtual: str
    added: list[str]
    removed: list[str]


async def export_accounts(db: AsyncSession, files: dict[str, str]) -> ExportResult:
    """디렉터리의 내용으로 계정 파일을 다시 만든다. 계정 파일 방식으로 되돌리기 전에 실행한다.

    전환한 동안 변경된 비밀번호는 계정 파일에 반영되지 않으므로, 로컬 계정의 이전 해시를 남기면 변경 전 비밀번호로 메일에
    로그인할 수 있게 된다. 따라서 로그인할 수 없는 값으로 교체한다(로그인은 워크스페이스 비밀번호로 검증한다). LDAP 계정은
    관리자가 메일서버에 지정한 비밀번호가 유일한 값이므로 유지한다. 예약된 주소는 계정 파일에서 제외한다.
    """
    current = parse_accounts(files.get(FILES[0], ""))
    unusable = await asyncio.to_thread(d.hash_mailbox_password, secrets.token_urlsafe(32))
    want: dict[str, str] = {}
    for u in (await db.execute(select(User).where(User.mail_address.is_not(None)).order_by(User.username))).scalars():
        if d._eligible(u):
            addr = d.norm(u.mail_address)
            kept = current.get(addr, ("", ""))[0] if u.auth_source == "ldap" else ""
            want[addr] = kept or unusable
    virtual: dict[str, str] = {}
    for r in (await db.execute(select(MailRoute).where(MailRoute.enabled.is_(True)).order_by(MailRoute.address))).scalars():
        if r.kind == KIND_MAILBOX:
            want[r.address] = r.password_hash or unusable
        if r.kind != KIND_RETIRED and (targets := await d._expand(db, r.targets)):
            virtual[r.address] = ",".join(targets)
    lines = [f"{a}|{h}" + (f"|{current[a][1]}" if a in current and current[a][1] else "") for a, h in want.items()]
    # 가져올 수 없었던 형식의 별칭(도메인이 없는 이름 등)은 원래의 줄을 유지한다
    for src, targets in parse_virtual(files.get(FILES[1], "")).items():
        if not d.split("x" + src if src.startswith("@") else src):
            virtual[src] = ",".join(targets)
    return ExportResult("\n".join(lines) + "\n", "".join(f"{a} {t}\n" for a, t in virtual.items()),
                        sorted(set(want) - set(current)), sorted(set(current) - set(want)))


async def apply_export(db: AsyncSession, res: ExportResult) -> str:
    """계정 파일을 교체한다. 이전 파일은 같은 폴더에 보관한다. 반환값: 보관 파일의 확장자."""
    stamp = "bak-" + datetime.now(timezone.utc).strftime("%Y%m%d%H%M%S")
    for name, text in ((FILES[0], res.accounts), (FILES[1], res.virtual)):
        path = f"{CONFIG_DIR}/{name}"
        # 권한과 소유자를 유지하기 위해 기존 파일에 덮어쓴다. 먼저 임시 파일에 모두 받은 후 교체한다
        script = (f"set -e; umask 077; [ -f {path} ] && cp -p {path} {path}.{stamp}; cat > {path}.new; "
                  f"cat {path}.new > {path}; rm -f {path}.new")
        rc, out = await _exec(["sh", "-c", script], text)
        if rc != 0:
            raise DirectoryError(f"메일서버의 {name} 을 쓸 수 없습니다: {out[:200]}")
    audit.stage_action(db, None, "mail.directory.export", "mail", None, {"added": len(res.added), "removed": len(res.removed)})
    await db.commit()
    return stamp


# ── 서비스 사서함·별칭·예약 주소 ────────────────────────────


def _require_on() -> None:
    if not d.directory_on():
        raise DirectoryError("계정 파일 방식(MAIL_DIRECTORY_MODE=off)에서는 docker exec ws-mailserver setup email|alias 명령을 사용하십시오")


async def _address(db: AsyncSession, addr: str, *, whole: bool = False, new_domain: bool = False) -> str:
    a = d.norm(addr)
    parts = d.split("x" + a if whole and a.startswith("@") else a)
    if not parts or "+" in parts[0]:
        raise DirectoryError(f"사용할 수 없는 형식의 주소입니다: {addr}")
    if parts[1] not in await d.mail_domains(db) and not new_domain:
        raise DirectoryError(f"{parts[1]} 은(는) 이 서버의 수신 도메인이 아닙니다. 수신 도메인으로 추가하면 이 도메인으로 보내는 메일을 외부로 "
                             "전달하지 않습니다. 추가하려면 --new-domain 을 지정하십시오")
    return a


async def _free(db: AsyncSession, a: str, *, replace: bool) -> MailRoute | None:
    """서비스 사서함·별칭으로 사용할 수 있는지 확인하고 기존 경로를 반환한다."""
    conflict = await d.address_conflict(db, a) if not a.startswith("@") else None
    if conflict == "user":
        raise DirectoryError(f"{a} 은(는) 사용자의 주소입니다")
    r = (await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().first()
    if r is not None and r.kind == KIND_RETIRED and not replace:
        raise DirectoryError(f"{a} 은(는) 삭제된 사용자의 주소로 예약되어 있습니다. 사서함에 남은 메일이 새 사용자에게 표시됩니다. "
                             "계속하려면 --replace 를 지정하십시오")
    return r


async def set_mailbox(db: AsyncSession, address: str, password: str, *, replace: bool = False, new_domain: bool = False) -> str:
    """서비스 사서함을 만들거나 비밀번호를 변경한다."""
    _require_on()
    a = await _address(db, address, new_domain=new_domain)
    if len(password) < 12:
        raise DirectoryError("비밀번호는 12자 이상이어야 합니다")
    r = await _free(db, a, replace=replace)
    if r is not None and r.kind == KIND_ALIAS and not replace:
        raise DirectoryError(f"{a} 은(는) 별칭입니다. 사서함으로 변경하려면 --replace 를 지정하십시오")
    created = r is None or r.kind != KIND_MAILBOX
    if r is None:
        r = MailRoute(address=a)
        db.add(r)
    if created:
        r.targets = None
    r.kind, r.enabled, r.note = KIND_MAILBOX, True, "관리자가 등록"
    r.password_hash = await asyncio.to_thread(d.hash_mailbox_password, password)
    audit.stage_action(db, None, "mail.route.set", "mail", a[:36], {"address": a, "kind": KIND_MAILBOX, "created": created})
    await db.commit()
    return "created" if created else "updated"


async def set_alias(db: AsyncSession, address: str, targets: list[str], *, replace: bool = False, new_domain: bool = False) -> str:
    """별칭·전달을 등록한다. 사용자의 사서함 주소이면 그 사용자의 전달로, 서비스 사서함이면 그 사서함의 전달로 저장한다."""
    _require_on()
    a = await _address(db, address, whole=True, new_domain=new_domain)
    goals: list[str] = []
    for t in targets:
        t = t.strip()
        if t.lower().startswith("group:"):
            from app.groups.models import Group

            g = (await db.execute(select(Group).where(Group.name == t[6:]))).scalars().first()
            if g is None:
                raise DirectoryError(f"그룹을 찾을 수 없습니다: {t[6:]}")
            goals.append(f"group:{g.id}")
        elif d.split(t) or (a.startswith("@") and t.startswith("@") and d.split("x" + t) and len(targets) == 1 and d.norm(t) != a):
            goals.append(d.norm(t))
        else:
            raise DirectoryError(f"사용할 수 없는 대상입니다: {t}")
    if goals == [a]:
        raise DirectoryError("대상이 별칭 자신입니다")
    owner = await d._user_by_mailbox(db, a)
    if owner is None:
        r = await _free(db, a, replace=replace)
        kind = r.kind if r is not None and r.kind == KIND_MAILBOX else KIND_ALIAS
    else:
        r = (await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().first()
        kind = KIND_FORWARD
    if r is None:
        r = MailRoute(address=a)
        db.add(r)
    r.kind, r.targets, r.enabled, r.note = kind, goals, True, "관리자가 등록"
    audit.stage_action(db, None, "mail.route.set", "mail", a[:36], {"address": a, "kind": kind, "targets": goals})
    await db.commit()
    return kind


async def remove_route(db: AsyncSession, address: str) -> str:
    """서비스 사서함·별칭·전달·예약을 삭제한다. 사서함의 메일은 삭제하지 않는다. 예약을 삭제하면 같은 이름으로 다시 가입할 수 있다."""
    a = d.norm(address)
    r = (await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().first()
    if r is None:
        raise DirectoryError(f"등록된 주소가 없습니다: {a}")
    if r.kind != KIND_RETIRED:
        _require_on()
    kind = r.kind
    await db.delete(r)
    audit.stage_action(db, None, "mail.route.remove", "mail", a[:36], {"address": a, "kind": kind})
    await db.commit()
    return kind


async def reserve(db: AsyncSession, address: str) -> None:
    """주소를 예약한다 — 메일 로그인을 거부하고 다른 사람에게 부여하지 않는다. 디렉터리 방식에서는 수신도 거부한다."""
    a = await _address(db, address)
    r = await _free(db, a, replace=True)
    if r is not None and r.kind != KIND_RETIRED:
        raise DirectoryError(f"{a} 은(는) 등록된 주소입니다({r.kind}). 먼저 remove 로 삭제하십시오")
    if r is None:
        db.add(MailRoute(address=a, kind=KIND_RETIRED, note="관리자가 예약"))
        audit.stage_action(db, None, "mail.route.set", "mail", a[:36], {"address": a, "kind": KIND_RETIRED})
        await db.commit()


async def assign(db: AsyncSession, username: str, address: str | None = None, *, replace: bool = False) -> str:
    """사용자에게 사서함을 부여한다. 이미 있는 서비스 사서함·예약 주소는 replace 로 인계한다(남아 있는 메일도 함께 인계된다)."""
    from app.admin.settings import builtin_mailserver_enabled

    if not await builtin_mailserver_enabled(db):
        raise DirectoryError("내장 메일서버를 사용하지 않는 설치입니다")
    user = (await db.execute(select(User).where(func.lower(User.username) == d.norm(username)))).scalars().first()
    if user is None:
        raise DirectoryError(f"사용자를 찾을 수 없습니다: {username}")
    a = await _address(db, address or f"{d.norm(user.username)}@{d.primary_domain()}")
    if user.mail_address:
        if d.norm(user.mail_address) == a:
            return a
        raise DirectoryError(f"이미 사서함이 있습니다: {user.mail_address}. 다른 주소는 별칭으로 추가하십시오")
    conflict = await d.address_conflict(db, a, exclude_user_id=user.id)
    if conflict in (KIND_MAILBOX, KIND_RETIRED) and replace:
        await db.delete((await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().one())
        await db.flush()
    elif conflict in (KIND_MAILBOX, KIND_RETIRED):
        raise DirectoryError(f"{a} 은(는) 이미 있는 사서함 또는 삭제된 사용자의 주소입니다. 남아 있는 메일을 이 사용자에게 인계하려면 --replace 를 지정하십시오")
    elif conflict not in (None, "system"):
        raise DirectoryError(f"{a} 은(는) 이미 사용 중인 주소입니다({conflict})")
    if not d.directory_on() and not replace:
        from app.mail.mailserver import account_exists

        if await account_exists(a) and d.norm(user.email) != a:
            raise DirectoryError(f"메일서버에 {a} 계정이 이미 있습니다. 남아 있는 메일을 이 사용자에게 인계하려면 --replace 를 지정하십시오")
    if not await d.assign_mailbox(db, user, address=a, allow_system=True):
        raise DirectoryError("사서함을 부여하지 못했습니다. backend 로그를 확인하십시오")
    audit.stage_action(db, None, "mail.mailbox.assign", "user", user.id, {"username": user.username, "address": a, "replace": replace})
    await db.commit()
    return a


async def listing(db: AsyncSession) -> list[tuple[str, str, str]]:
    out = [(d.norm(u.mail_address), "사용자", f"{u.username}{'' if u.is_active else ' (비활성)'}") for u in
           (await db.execute(select(User).where(User.mail_address.is_not(None)))).scalars()]
    labels = {KIND_MAILBOX: "서비스 사서함", KIND_ALIAS: "별칭", KIND_FORWARD: "전달", KIND_RETIRED: "예약"}
    for r in (await db.execute(select(MailRoute))).scalars():
        info = ", ".join(str(t) for t in r.targets or []) or (r.note or "")
        out.append((r.address, labels.get(r.kind, r.kind), info + ("" if r.enabled else " (사용 안 함)")))
    return sorted(out)


async def deleted_accounts(db: AsyncSession, files: dict[str, str]) -> list[str]:
    """이전 버전에서 삭제한 사용자의 계정 가운데 계정 파일에 남아 있어 메일에 로그인할 수 있는 주소."""
    names = await _deleted_usernames(db)
    names -= {d.norm(u) for u in (await db.execute(select(User.username))).scalars()}
    known = set((await db.execute(select(MailRoute.address))).scalars())
    return sorted(x for x in parse_accounts(files.get(FILES[0], ""))
                  if x not in known and x.rpartition("@")[2] == d.primary_domain() and x.rpartition("@")[0] in names)


async def missing_accounts(db: AsyncSession, files: dict[str, str]) -> list[str]:
    """계정 파일 방식에서 계정 파일에 없는 사서함의 주소. 해당 주소로 오는 메일은 거부된다."""
    have = parse_accounts(files.get(FILES[0], ""))
    rows = (await db.execute(select(User).where(User.is_active.is_(True)))).scalars().all()
    want = {d.norm(u.mail_address) for u in rows if u.mail_address}
    want |= {d.norm(u.email) for u in rows if not u.mail_address and (u.auth_source or "local") == "local"
             and d.norm(u.email).rpartition("@")[2] == d.primary_domain()}
    return sorted(want - set(have) - {""})
