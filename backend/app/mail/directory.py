"""메일 디렉터리 — 내장 메일서버의 사용자와 주소를 판정한다.

MAIL_DIRECTORY_MODE=on 이면 메일서버(Postfix·Dovecot)는 계정 파일 대신 내부 API(/api/internal/mail-directory/lookup)로
이 모듈에 조회한다. off(기본값)이면 계정 파일을 사용하며, 이 모듈은 사서함 주소의 충돌 검사와 예약에만 사용된다.
전환과 원복 절차는 docs/operate.md "메일 디렉터리"에 기술한다.

사서함의 소유는 users.mail_address 로만 판정한다. 외부 IdP·LDAP·가입 양식이 전달한 이메일 문자열은 assign_mailbox 의
충돌 검사를 통과한 뒤에만 사서함 주소가 된다.

  사용자 활성           수신 O  로그인 O
  사용자 정지           수신 O  로그인 X    (정지는 해제할 수 있으므로 메일을 보존한다)
  승인 대기             수신 X  로그인 X    (사서함은 승인 시 부여한다)
  삭제된 사용자(retired) 수신 X  로그인 X    (주소를 예약한다)
  서비스 사서함(mailbox) 수신 O  비밀번호 해시가 있을 때만 로그인
  별칭·전달             대상으로 전달
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import logging
import os
import re

from sqlalchemy import func, or_, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.config import get_settings
from app.db.models import User
from app.mail.directory_models import KIND_ALIAS, KIND_FORWARD, KIND_MAILBOX, KIND_RETIRED, MailRoute

logger = logging.getLogger(__name__)

MAIL_ROOT = "/var/mail"
# 계정 파일을 디렉터리로 가져왔는지 여부(system_settings). 가져오기 전에는 조회에 응답하지 않는다(ready)
READY_KEY = "mail.directory_ready"
# 사서함 주소는 파일 경로의 일부가 되므로 사용할 수 있는 문자를 제한한다
_LOCAL_RE = re.compile(r"[a-z0-9._+-]{1,64}")
_DOMAIN_RE = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")


def mode() -> str:
    value = (get_settings().mail_directory_mode or "").strip().lower()
    return "on" if value == "on" else "off"


def directory_on() -> bool:
    return mode() == "on"


def norm(addr: str | None) -> str:
    return (addr or "").strip().lower()


def split(addr: str) -> tuple[str, str] | None:
    """("local", "domain"). 사서함 주소로 사용할 수 없는 형식이면 None."""
    local, at, domain = norm(addr).partition("@")
    if not at or not _LOCAL_RE.fullmatch(local) or local.startswith(".") or ".." in local or not _DOMAIN_RE.fullmatch(domain):
        return None
    return local, domain


def primary_domain() -> str:
    return norm(get_settings().domain)


async def mail_domains(db: AsyncSession) -> set[str]:
    """수신 도메인 = DOMAIN + 경로 표의 도메인 + 사용자 사서함의 도메인."""
    primary = primary_domain()
    out = {primary} if primary else set()
    routes = (await db.execute(select(MailRoute.address).where(MailRoute.enabled.is_(True)))).scalars().all()
    boxes = (await db.execute(
        select(User.mail_address).where(User.mail_address.is_not(None), User.mail_address.notlike(f"%@{primary}"))
    )).scalars().all()
    return out | {norm(a).rpartition("@")[2] for a in (*routes, *boxes)} - {""}


async def ready(db: AsyncSession) -> bool:
    """메일서버의 조회에 응답할 수 있는지 여부.

    계정 파일을 가져오지 않은 채 방식을 전환하면 모든 주소가 없는 주소로 판정되어 수신 메일이 영구 거부(550)된다.
    가져오기(app.cli mail-directory import --apply)를 마치기 전에는 일시 오류로 응답하여 발신 서버가 다시 보내게 한다.
    """
    from app.setup import config_store

    return await config_store.get_bool(db, READY_KEY)


def _eligible(u: User) -> bool:
    """수신 대상 사용자 — 활성 또는 정지. 승인 대기는 제외한다(admin/router.user_status 와 같은 기준)."""
    return bool(u.mail_address) and (u.is_active or u.suspended_at is not None or u.last_login_at is not None)


def _paths(addr: str) -> dict:
    local, domain = addr.split("@")
    base = f"{MAIL_ROOT}/{domain}/{local}"
    return {"home": f"{base}/home", "mail_path": base}


async def _user_by_mailbox(db: AsyncSession, addr: str) -> User | None:
    return (await db.execute(select(User).where(func.lower(User.mail_address) == addr))).scalars().first()


async def _route(db: AsyncSession, addr: str, *kinds: str) -> MailRoute | None:
    q = select(MailRoute).where(MailRoute.address == addr, MailRoute.enabled.is_(True))
    if kinds:
        q = q.where(MailRoute.kind.in_(kinds))
    return (await db.execute(q)).scalars().first()


# ── 조회(메일서버용) ────────────────────────────────────────


def _base(addr: str) -> str | None:
    """local+태그@domain → local@domain. 태그가 없으면 None.

    Postfix 는 socketmap 표에 대해 recipient_delimiter 를 제거한 주소로 다시 조회하지 않으므로 여기서 처리한다. LMTP 에는
    태그가 포함된 주소가 전달되고 Dovecot 이 태그를 제거한다.
    """
    local, _, domain = addr.rpartition("@")
    base = local.split("+", 1)[0]
    return f"{base}@{domain}" if base and base != local else None


async def lookup_domain(db: AsyncSession, key: str) -> str | None:
    d = norm(key).lstrip("@")
    return "OK" if d and d in await mail_domains(db) else None


async def lookup_mailbox(db: AsyncSession, key: str) -> str | None:
    """virtual_mailbox_maps. 배달은 LMTP 로 하므로 Postfix 는 값의 존재 여부만 사용한다."""
    a = norm(key)
    for c in (a, _base(a)):
        if c and (v := await _mailbox_exact(db, c)):
            return v
    return None


async def _mailbox_exact(db: AsyncSession, a: str) -> str | None:
    if not (parts := split(a)):
        return None                 # "@domain" 등 — 도메인 전체를 받는 사서함은 지원하지 않는다
    u = await _user_by_mailbox(db, a)
    found = _eligible(u) if u is not None else await _route(db, a, KIND_MAILBOX) is not None
    return f"{parts[1]}/{parts[0]}/" if found else None


async def _expand(db: AsyncSession, targets: list | None) -> list[str]:
    out: list[str] = []
    for t in targets or []:
        t = str(t).strip()
        if t.startswith("user:"):
            users = [await db.get(User, t[5:])]
        elif t.startswith("group:"):
            from app.groups.models import GroupMember

            users = (await db.execute(
                select(User).join(GroupMember, GroupMember.user_id == User.id).where(GroupMember.group_id == t[6:])
            )).scalars().all()
        else:
            out.append(norm(t))
            continue
        out.extend(norm(u.mail_address) for u in users if u is not None and _eligible(u))
    return list(dict.fromkeys(x for x in out if x))


def is_domain_rewrite(r: MailRoute) -> bool:
    """별칭 도메인(@old.example → @example.com)인지 여부. 대상이 주소이면 도메인 전체를 그 주소로 전달하는 경로이다."""
    t = r.targets or []
    return r.address.startswith("@") and len(t) == 1 and str(t[0]).startswith("@")


async def lookup_alias(db: AsyncSession, key: str) -> str | None:
    """virtual_alias_maps — 쉼표로 구분한 대상. 대상이 하나도 없으면 없는 주소로 판정한다(수신 거부)."""
    a = norm(key)
    v = await _alias_exact(db, a)
    if v is None and (b := _base(a)) and await _mailbox_exact(db, b) is None:
        v = await _alias_exact(db, b)
    return v


async def _alias_exact(db: AsyncSession, a: str) -> str | None:
    if not a:
        return None
    r = await _route(db, a, KIND_ALIAS, KIND_FORWARD, KIND_MAILBOX)
    if a.startswith("@"):
        # 별칭 도메인은 주소마다 대상의 존재를 확인하여 응답한다(_alias_domain_resolve). 여기서 "@domain" 을 반환하면
        # 존재하지 않는 주소까지 수락한 뒤 배달 단계에서 반송하게 된다(백스캐터)
        return None if r is None or is_domain_rewrite(r) else await _targets(db, r)
    if r is None:
        if (v := await _alias_domain_resolve(db, a)) is not None:
            return v
        # 도메인 전체 전달이 있으면 Postfix 는 이어서 "@domain" 을 조회한다. 사서함이 있는 주소는 자기 자신으로 응답하여
        # 그 사서함이 받게 한다
        domain_route = await _route(db, a[a.rfind("@"):], KIND_ALIAS)
        return a if domain_route is not None and await lookup_mailbox(db, a) else None
    if r.kind == KIND_FORWARD:
        owner = await _user_by_mailbox(db, a)
        if owner is None or not _eligible(owner):
            return None
    return await _targets(db, r)


async def _targets(db: AsyncSession, r: MailRoute) -> str | None:
    return ",".join(await _expand(db, r.targets)) or None


async def _alias_domain_resolve(db: AsyncSession, a: str) -> str | None:
    """local@별칭도메인 → local@대상도메인. 대상 주소가 실제로 수신할 수 있을 때만 반환한다."""
    local, _, domain = a.rpartition("@")
    r = await _route(db, f"@{domain}", KIND_ALIAS) if local else None
    if r is None or not is_domain_rewrite(r):
        return None
    target = f"{local}{norm(str(r.targets[0]))}"
    if target == a:
        return None
    if await lookup_mailbox(db, target) is not None:
        return target
    # 대상 도메인의 별칭은 한 단계만 확인한다(별칭 도메인끼리 순환하는 경우를 배제한다)
    for c in (target, _base(target)):
        if c and (t := await _route(db, c, KIND_ALIAS, KIND_FORWARD)) is not None:
            return target if await _targets(db, t) else None
    return None


async def lookup_user(db: AsyncSession, key: str) -> dict | None:
    """Dovecot userdb. login 이 False 이면 배달은 허용하고 로그인(IMAP·웹메일)은 거부한다."""
    a = norm(key)
    if not split(a):
        return None
    u = await _user_by_mailbox(db, a)
    if u is not None:
        return {**_paths(a), "login": bool(u.is_active), "kind": "user"} if _eligible(u) else None
    if await _route(db, a, KIND_MAILBOX) is not None:
        return {**_paths(a), "login": True, "kind": "mailbox"}
    return None


def is_builtin_host(host: str | None) -> bool:
    """메일 발송 설정의 호스트가 내장 메일서버인지 여부."""
    return norm(host) in {"mailserver", "ws-mailserver", f"mail.{primary_domain()}"}


async def system_logins(db: AsyncSession) -> list[str]:
    """시스템 메일(초대·비밀번호 재설정·알림)을 발송하는 로그인. 여러 발신 주소를 사용할 수 있다.

    관리 › 인프라 › 메일 발송의 계정(내장 메일서버를 사용하는 경우)과 MAIL_SYSTEM_LOGINS 이다.
    """
    from app.admin.settings import get_smtp_config

    cfg = await get_smtp_config(db)
    out = [norm(cfg.user)] if is_builtin_host(cfg.host) else []
    out += [norm(x) for x in os.environ.get("MAIL_SYSTEM_LOGINS", "").split(",")]
    return list(dict.fromkeys(x for x in out if split(x)))


async def lookup_sender(db: AsyncSession, key: str) -> str | None:
    """smtpd_sender_login_maps — 이 발신 주소(MAIL FROM)를 사용할 수 있는 로그인. 쉼표로 구분한다.

    제출(587/465)의 reject_authenticated_sender_login_mismatch 가 사용한다. 로그인 이름은 사서함 주소이며, 웹메일의 마스터
    로그인도 Postfix 에는 대상 사서함 주소로 전달된다.

      사용자 사서함(태그 주소 포함)  그 사용자. 시스템 로그인도 개인 주소로는 발송할 수 없다
      서비스 사서함                  그 사서함, 전달 대상, 시스템 로그인
      별칭                           대상 사서함, 시스템 로그인
      별칭 도메인의 주소             대상 주소의 소유자
      예약된 주소                    없음
      그 밖의 수신 도메인 주소       시스템 로그인
      외부 도메인                    없음
    """
    a = norm(key)
    if not (parts := split(a)) or parts[1] not in await mail_domains(db):
        return None
    system = await system_logins(db)
    # 주소 자체의 판정을 우선하고, 없으면 별칭 도메인이 가리키는 주소로 판정한다
    for addr in (a, await _alias_domain_resolve(db, a)):
        for c in dict.fromkeys(x for x in (addr, addr and _base(addr)) if x):
            if (u := await _user_by_mailbox(db, c)) is not None:
                return norm(u.mail_address)
            if (r := await _route(db, c)) is not None:
                if r.kind == KIND_RETIRED:
                    return None
                owners = ([c] if r.kind == KIND_MAILBOX else []) + [t for t in await _expand(db, r.targets) if split(t)]
                return ",".join(dict.fromkeys(owners + system)) or None
    return ",".join(system) or None


# ── 서비스 사서함의 로그인 ──────────────────────────────────


async def service_mailbox(db: AsyncSession, key: str) -> MailRoute | None:
    return await _route(db, norm(key), KIND_MAILBOX) if norm(key) else None


async def is_retired(db: AsyncSession, key: str) -> bool:
    return await _route(db, norm(key), KIND_RETIRED) is not None


_CRYPT_SCHEMES = ("SHA512-CRYPT", "SHA256-CRYPT", "BLF-CRYPT", "ARGON2ID", "ARGON2I", "CRYPT")
_SALTED = {"SSHA512": "sha512", "SSHA256": "sha256", "SSHA": "sha1"}


def can_verify(password_hash: str | None) -> bool:
    """검증할 수 있는 해시 형식인지 여부(dovecot 의 {형식} 접두어 기준). 평문은 지원하지 않는다."""
    h = (password_hash or "").strip()
    return h.startswith("$") or h[1:h.find("}")].upper() in (*_CRYPT_SCHEMES, *_SALTED) if h else False


def verify_mailbox_password(password_hash: str | None, password: str) -> bool:
    """서비스 사서함의 비밀번호 검증 — 메일서버 계정 파일에서 가져온 dovecot 형식의 해시를 사용한다(블로킹)."""
    h = (password_hash or "").strip()
    if not password or not can_verify(h):
        return False
    scheme = ""
    if h.startswith("{"):
        scheme, _, h = h[1:].partition("}")
    if algo := _SALTED.get(scheme.upper()):
        try:
            raw = base64.b64decode(h, validate=True)
        except (binascii.Error, ValueError):
            return False
        size = hashlib.new(algo).digest_size
        return len(raw) > size and hmac.compare_digest(hashlib.new(algo, password.encode() + raw[size:]).digest(), raw[:size])
    try:
        from passlib.context import CryptContext

        return bool(CryptContext(schemes=["sha512_crypt", "sha256_crypt", "bcrypt", "argon2"]).verify(password, h))
    except Exception:  # noqa: BLE001 — 해석할 수 없는 해시는 실패로 처리한다
        return False


def hash_mailbox_password(password: str) -> str:
    from passlib.hash import sha512_crypt

    return "{SHA512-CRYPT}" + sha512_crypt.using(rounds=100_000).hash(password)


# ── 부여와 예약 ─────────────────────────────────────────────


async def address_conflict(db: AsyncSession, addr: str, *, exclude_user_id: str | None = None) -> str | None:
    """이 주소를 사용자나 서비스 사서함에 부여할 수 없는 사유. 부여할 수 있으면 None.

    수신 도메인의 주소만 판정한다. 반환값: user(다른 사용자의 사서함·이메일·사용자명) | mailbox | alias | forward | retired
    | system(관리용 주소와 시스템 메일의 주소).
    """
    from app.auth.router import RESERVED_USERNAMES

    a = norm(addr)
    local, _, domain = a.rpartition("@")
    if not local or domain not in await mail_domains(db):
        return None
    same = [func.lower(User.mail_address) == a, func.lower(User.email) == a]
    if domain == primary_domain():
        same.append(func.lower(User.username) == local)      # <사용자명>@<DOMAIN> 은 그 사용자의 주소이다
    q = select(User.id).where(or_(*same))
    if exclude_user_id:
        q = q.where(User.id != exclude_user_id)
    if (await db.execute(q)).first() is not None:
        return "user"
    r = (await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().first()
    if r is not None:
        return r.kind
    if local in RESERVED_USERNAMES or a in await system_logins(db):
        return "system"
    # 별칭 도메인의 주소는 대상 도메인의 주소로 전달되므로 별도의 사서함을 만들 수 없다
    whole = (await db.execute(select(MailRoute).where(MailRoute.address == f"@{domain}"))).scalars().first()
    return "alias" if whole is not None and is_domain_rewrite(whole) else None


async def assign_mailbox(db: AsyncSession, user: User, *, address: str | None = None, allow_system: bool = False,
                         legacy: bool = True) -> bool:
    """사용자에게 사서함 주소를 부여한다. 이미 있으면 유지한다. 반환값: 사서함 주소의 보유 여부.

    자동 부여는 <사용자명>@<DOMAIN> 이 계정의 이메일과 같을 때만 한다. 외부 디렉터리가 전달한 다른 이름의 주소를 부여하면,
    본인이 디렉터리의 메일 속성을 변경하여 다른 사람의 주소를 먼저 취득할 수 있다. 다른 주소는 관리자가 address 로 지정한다.
    allow_system 은 설치 시의 첫 관리자와 관리자의 명시적 지정에만 사용한다(admin@ 등).

    메일서버가 계정 파일을 사용하는 방식(off)이고 legacy 이면 계정 파일에도 등록하며, 등록하지 못하면 부여하지 않는다.
    커밋은 호출자가 수행한다.
    """
    if user.mail_address:
        return True
    a = norm(address or user.email)
    parts = split(a)
    if not parts or "+" in parts[0]:
        return False
    if address is None and (parts[1] != primary_domain() or parts[0] != norm(user.username)):
        return False
    conflict = await address_conflict(db, a, exclude_user_id=user.id)
    if conflict is not None and not (conflict == "system" and allow_system):
        logger.warning("[mail] 사서함을 부여하지 않음(%s): user=%s", conflict, user.id)
        return False
    if legacy and not directory_on():
        import secrets

        from app.mail import mailserver

        # 로그인은 워크스페이스 비밀번호로 검증하므로 계정 파일에는 아무도 알 수 없는 값을 기록한다
        if not await mailserver.account_exists(a) and not await mailserver.create_account(a, secrets.token_urlsafe(24)):
            return False
    try:
        async with db.begin_nested():
            user.mail_address = a
            await db.flush()
    except IntegrityError:           # 같은 주소를 동시에 부여한 경우(ix_users_mail_address)
        await db.refresh(user)
        logger.warning("[mail] 같은 주소가 먼저 부여되어 사서함을 부여하지 않음: user=%s", user.id)
        return False
    return True


async def retire_user_mailbox(db: AsyncSession, user: User) -> str | None:
    """사용자를 삭제하기 전에 사서함 주소를 예약한다. 메일 데이터는 남으므로 다른 사람에게 부여하면 이전 메일이 노출된다.

    반환값: 예약한 주소. 커밋은 호출자가 수행한다.
    """
    a = builtin_address(user) or ""
    parts = split(a)
    if not parts or parts[1] not in await mail_domains(db):
        return None
    r = (await db.execute(select(MailRoute).where(MailRoute.address == a))).scalars().first()
    if r is not None and r.kind != KIND_FORWARD:
        return None                  # 사용자의 사서함이 아닌 주소(계정 파일 방식에서 이메일만 같은 경우)
    if r is None:
        r = MailRoute(address=a)
        db.add(r)
    r.kind, r.targets, r.enabled, r.note = KIND_RETIRED, None, True, f"삭제된 사용자 {user.username}"
    user.mail_address = None
    await db.flush()
    return a


def builtin_address(user: User) -> str | None:
    """내장 사서함의 주소. 웹메일은 이 주소의 사서함을 마스터 인증으로 연다.

    계정 파일 방식(off)에서는 mail_address 가 없는 기존 로컬·LDAP 계정에 한해 이메일을 사용한다. 외부 IdP 가 만든 계정은
    제외한다 — IdP 가 전달한 이메일로 다른 사서함을 여는 것을 막는다.
    """
    if user.mail_address:
        return norm(user.mail_address)
    if directory_on() or (user.auth_source or "local") not in ("local", "ldap"):
        return None
    return norm(user.email) or None
