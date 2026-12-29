"""메일 디렉터리 — 조회 판정, 발신 주소의 소유, 주소의 취득(가입·LDAP·외부 IdP), 메일 로그인."""

import base64
import hashlib
import time
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest
from sqlalchemy import select
from starlette.requests import Request

import app.groups.models  # noqa: F401 — create_all 에 group_members 포함
from app.auth import internal_router, security_policy
from app.auth.password import hash_password
from app.db.models import SystemSetting, User
from app.mail import directory as d
from app.mail import directory_admin as a
from app.mail.directory_models import MailRoute
from app.rate_limit import limiter

D = "example.com"
PW = "Correct-Horse-9-Battery"
NOW = datetime.now(timezone.utc)


def mail_settings(mode="on"):
    return SimpleNamespace(
        domain=D, mail_directory_mode=mode, smtp_user=f"noreply@{D}", smtp_password="smtp-env-password", smtp_host="mailserver",
        smtp_port=587, smtp_from=f"noreply@{D}", feature_builtin_mailserver=True, internal_api_key="k")


@pytest.fixture()
def use_mode(monkeypatch):
    def apply(mode):
        s = mail_settings(mode)
        monkeypatch.setattr(d, "get_settings", lambda: s)
        monkeypatch.setattr("app.admin.settings.get_settings", lambda: s)
        for mod in ("app.auth.router", "app.auth.internal_router"):
            for k in ("domain", "internal_api_key", "smtp_user", "smtp_password"):
                monkeypatch.setattr(f"{mod}.settings.{k}", getattr(s, k), raising=False)

    apply("on")
    return apply


@pytest.fixture()
async def db(db_session, monkeypatch, use_mode):
    monkeypatch.setattr(limiter, "enabled", False)
    monkeypatch.delenv("MAIL_SYSTEM_LOGINS", raising=False)
    security_policy._cache["p"] = (time.monotonic(), dict(security_policy.DEFAULTS))
    yield db_session
    security_policy.invalidate_cache()


def user(name, *, box=True, active=True, suspended=False, logged_in=True, source="local", email=None, pw=None, **kw):
    return User(id=name, username=name, email=email or f"{name}@{D}", mail_address=f"{name}@{D}" if box else None, is_active=active,
                suspended_at=NOW if suspended else None, last_login_at=NOW if logged_in else None, auth_source=source,
                email_verified=True, password_hash=pw, **kw)


async def seed(db):
    from app.groups.models import Group, GroupMember

    db.add_all([
        user("alice"), user("bob"), user("sus", active=False, suspended=True), user("pend", active=False, logged_in=False),
        Group(id="g1", name="운영팀"),
        MailRoute(address=f"noreply@{D}", kind="mailbox"),
        MailRoute(address=f"scan@{D}", kind="mailbox", targets=[f"bob@{D}"]),
        MailRoute(address=f"gone@{D}", kind="retired"),
        MailRoute(address=f"team@{D}", kind="alias", targets=[f"alice@{D}", "ext@other.org", "user:bob"]),
        MailRoute(address=f"ops@{D}", kind="alias", targets=["group:g1"]),
        MailRoute(address=f"empty@{D}", kind="alias", targets=["user:missing"]),
        MailRoute(address="@old.example", kind="alias", targets=[f"@{D}"]),
        SystemSetting(key=d.READY_KEY, value="1"),
    ])
    await db.flush()
    db.add_all([GroupMember(group_id="g1", user_id=u) for u in ("alice", "sus", "pend")])
    await db.commit()


# ── 조회 ────────────────────────────────────────────────────


async def test_mailbox_lookup_follows_the_account_state(db):
    await seed(db)
    for name in ("alice", "ALICE", "alice+news", "sus", "noreply"):
        assert await d.lookup_mailbox(db, f"{name}@{D}"), name
    for name in ("pend", "pend+x", "gone", "nobody", "team", ""):
        assert await d.lookup_mailbox(db, f"{name}@{D}") is None, name
    assert await d.lookup_user(db, f"alice@{D}") == {
        "home": f"/var/mail/{D}/alice/home", "mail_path": f"/var/mail/{D}/alice", "login": True, "kind": "user"}
    assert (await d.lookup_user(db, f"sus@{D}"))["login"] is False        # 정지: 배달은 허용하고 로그인은 거부한다
    assert (await d.lookup_user(db, f"noreply@{D}"))["kind"] == "mailbox"
    assert await d.lookup_user(db, f"gone@{D}") is None


@pytest.mark.parametrize("addr", [
    "../x@example.com", "a/b@example.com", "..@example.com", ".x@example.com", "a..b@example.com", "x@../../etc", "a b@example.com",
    "a\n@example.com", "a@b@example.com", "한글@example.com", "x@localhost", "@example.com", "x@",
])
def test_addresses_that_are_not_safe_path_parts_are_rejected(addr):
    assert d.split(addr) is None


async def test_alias_lookup(db):
    await seed(db)
    assert await d.lookup_alias(db, f"team@{D}") == f"alice@{D},ext@other.org,bob@{D}"
    assert await d.lookup_alias(db, f"team+x@{D}") == f"alice@{D},ext@other.org,bob@{D}"
    assert sorted((await d.lookup_alias(db, f"ops@{D}")).split(",")) == [f"alice@{D}", f"sus@{D}"]   # 승인 대기 구성원은 제외한다
    assert await d.lookup_alias(db, f"scan@{D}") == f"bob@{D}"                  # 전달하는 사서함
    for addr in (f"empty@{D}", f"alice@{D}", f"alice+x@{D}", f"noreply@{D}", f"gone@{D}"):
        assert await d.lookup_alias(db, addr) is None, addr


async def test_alias_domain_accepts_only_existing_recipients(db):
    """별칭 도메인이 없는 주소까지 수락하면 배달 단계의 반송 메일이 제3자에게 발송된다."""
    await seed(db)
    assert await d.lookup_alias(db, "alice@old.example") == f"alice@{D}"
    assert await d.lookup_alias(db, "alice+news@old.example") == f"alice+news@{D}"
    assert await d.lookup_alias(db, "team@old.example") == f"team@{D}"
    for addr in ("nobody@old.example", "gone@old.example", "pend@old.example", "@old.example"):
        assert await d.lookup_alias(db, addr) is None, addr
    assert await d.lookup_domain(db, "old.example") == await d.lookup_domain(db, D) == "OK"
    assert await d.lookup_domain(db, "other.org") is None


async def test_alias_domains_pointing_at_each_other_do_not_loop(db):
    db.add_all([MailRoute(address="@a.example", kind="alias", targets=["@b.example"]),
                MailRoute(address="@b.example", kind="alias", targets=["@a.example"])])
    await db.commit()
    for lookup in (d.lookup_alias, d.lookup_mailbox):
        assert await lookup(db, "x@a.example") is None


async def test_whole_domain_forward_does_not_swallow_mailboxes(db):
    await seed(db)
    db.add(MailRoute(address=f"@{D}", kind="alias", targets=[f"bob@{D}"]))
    await db.commit()
    assert await d.lookup_alias(db, f"@{D}") == f"bob@{D}"
    assert await d.lookup_alias(db, f"alice@{D}") == f"alice@{D}"
    assert await d.lookup_alias(db, f"nobody@{D}") is None                      # Postfix 가 이어서 @domain 을 조회한다
    assert await d.address_conflict(db, f"fresh@{D}") is None                   # 새 사용자의 가입을 막지 않는다


async def test_mailbox_on_another_domain_keeps_that_domain_receiving(db):
    db.add(User(id="x", username="x", email="x@second.example", mail_address="x@second.example", is_active=True))
    await db.commit()
    assert await d.lookup_domain(db, "second.example") == "OK"


# ── 발신 주소 ───────────────────────────────────────────────


async def test_sender_ownership(db):
    await seed(db)

    async def owners(addr):
        return set((await d.lookup_sender(db, addr) or "").split(",")) - {""}

    system = f"noreply@{D}"
    assert await owners(f"alice@{D}") == await owners(f"Alice+news@{D}") == {f"alice@{D}"}   # 시스템 발신 계정도 사용할 수 없다
    assert await owners("alice@old.example") == {f"alice@{D}"}
    assert await owners(f"scan@{D}") == {f"scan@{D}", f"bob@{D}", system}
    assert await owners(f"team@{D}") == {f"alice@{D}", f"bob@{D}", "ext@other.org", system}
    assert await owners(f"notice@{D}") == {system}                               # 등록되지 않은 주소
    for addr in (f"gone@{D}", f"gone+x@{D}", "ceo@gmail.com", f"@{D}", ""):
        assert await owners(addr) == set(), addr


async def test_system_sender_must_be_on_this_mail_server(db, monkeypatch):
    await seed(db)
    db.add_all([SystemSetting(key="smtp.user", value=f"alice@{D}"), SystemSetting(key="smtp.host", value="smtp.provider.example")])
    await db.commit()
    assert await d.lookup_sender(db, f"notice@{D}") is None                      # 외부 발송 서버의 계정에는 권한을 부여하지 않는다
    monkeypatch.setenv("MAIL_SYSTEM_LOGINS", f"it@{D}, bad")
    assert await d.lookup_sender(db, f"notice@{D}") == f"it@{D}"


# ── 주소의 취득 ─────────────────────────────────────────────


async def test_address_conflicts(db):
    await seed(db)
    db.add(User(id="robert", username="robert", email="contact@partner.org", is_active=True))
    await db.commit()
    want = {f"alice@{D}": "user", f"pend@{D}": "user", f"robert@{D}": "user", f"noreply@{D}": "mailbox", f"team@{D}": "alias",
            f"gone@{D}": "retired", f"postmaster@{D}": "system", f"abuse@{D}": "system", f"admin@{D}": "system",
            "x@old.example": "alias", f"fresh@{D}": None, "someone@gmail.com": None}
    assert {k: await d.address_conflict(db, k) for k in want} == want


async def test_automatic_assignment_never_takes_another_address(db):
    await seed(db)
    cases = {
        "gone": f"gone@{D}", "noreply": f"noreply@{D}", "team": f"team@{D}", "postmaster": f"postmaster@{D}",
        "mallory": f"alice@{D}", "mallory2": f"ceo@{D}", "mallory3": "ext@other.org", "mallory4": f"mallory4+x@{D}",
        "x": "x@old.example",
    }
    for name, email in cases.items():
        u = user(name, box=False, email=email)
        db.add(u)
        await db.flush()
        assert await d.assign_mailbox(db, u) is False and u.mail_address is None, name
    u = user("carol", box=False)
    db.add(u)
    await db.flush()
    assert await d.assign_mailbox(db, u) is True and u.mail_address == f"carol@{D}"


async def test_same_address_cannot_be_assigned_twice(db, monkeypatch):
    """충돌 검사를 동시에 통과한 경우 — 고유 색인이 거부하며, 세션은 계속 사용할 수 있다."""
    await seed(db)
    db.add(user("dave", box=False))
    await db.commit()
    u = await db.get(User, "dave")

    async def passed(*_a, **_k):
        return None

    monkeypatch.setattr(d, "address_conflict", passed)
    assert await d.assign_mailbox(db, u, address=f"alice@{D}") is False
    assert u.mail_address is None
    assert (await db.execute(select(User.id).where(User.mail_address == f"alice@{D}"))).scalars().all() == ["alice"]


async def test_deleted_user_address_is_reserved(db):
    from app.auth.router import _username_blocked

    await seed(db)
    alice = await db.get(User, "alice")
    assert await d.retire_user_mailbox(db, alice) == f"alice@{D}"
    await db.delete(alice)
    await db.commit()
    assert await d.lookup_mailbox(db, f"alice@{D}") is None and await d.lookup_sender(db, f"alice@{D}") is None
    assert await d.address_conflict(db, f"alice@{D}") == "retired"
    assert await _username_blocked(db, "alice", f"alice@{D}")
    await a.remove_route(db, f"alice@{D}")
    assert await _username_blocked(db, "alice", f"alice@{D}") is None


async def test_signup_is_not_affected_without_the_builtin_mail_server(db, monkeypatch):
    """메일을 사용하지 않거나 외부 메일만 사용하는 설치 — 삭제한 사용자명으로 다시 가입할 수 있다(이전과 같음)."""
    from app.auth.router import _username_blocked

    await seed(db)
    db.add(SystemSetting(key="feature.builtin_mailserver", value="0"))
    await db.commit()
    assert await _username_blocked(db, "gone", f"gone@{D}") is None


async def test_deleting_a_user_without_a_mailbox_reserves_nothing(db, use_mode):
    await seed(db)
    use_mode("off")
    for u in (user("ld", box=False, source="ldap", email="ld@ldap.local"), user("idp", box=False, source="oidc", email=f"noreply@{D}"),
              user("dup", box=False, email=f"noreply@{D}")):
        db.add(u)
        await db.flush()
        assert await d.retire_user_mailbox(db, u) is None
    assert (await db.execute(select(MailRoute.kind).where(MailRoute.address == f"noreply@{D}"))).scalar_one() == "mailbox"


def test_builtin_mailbox_is_never_opened_by_an_idp_email(use_mode):
    oidc, local = user("x", box=False, source="oidc", email=f"noreply@{D}"), user("y", box=False)
    use_mode("off")
    assert d.builtin_address(oidc) is None
    assert d.builtin_address(local) == f"y@{D}"           # 기존 설치의 계정
    assert d.builtin_address(user("z", email="z@corp.org")) == f"z@{D}"
    use_mode("on")
    assert d.builtin_address(local) is None


async def test_first_admin_with_a_reserved_name_gets_a_mailbox(db):
    u = user("admin", box=False)
    db.add(u)
    await db.flush()
    assert await d.assign_mailbox(db, u) is False
    assert await d.assign_mailbox(db, u, allow_system=True) is True


async def test_ldap_accounts(db, use_mode, monkeypatch):
    from app.auth import ldap_client
    from app.auth import router as auth_router

    await seed(db)
    db.add(MailRoute(address=f"pre@{D}", kind="mailbox"))
    await db.commit()
    attrs = {}

    async def yes(_db):
        return True

    async def authenticate(_db, name, _pw):
        return {"dn": f"uid={name},dc=example", "email": attrs[name], "name": name}

    monkeypatch.setattr(ldap_client, "is_enabled", yes)
    monkeypatch.setattr(ldap_client, "auto_provision", yes)
    monkeypatch.setattr(ldap_client, "authenticate", authenticate)
    attrs.update(kim=f"kim@{D}", eve=f"ceo@{D}", mal=f"alice@{D}", gone=f"gone@{D}", pre=f"pre@{D}")

    async def login(name):
        return await auth_router._try_ldap_login(db, name, "x")

    assert (await login("kim")).mail_address == f"kim@{D}"
    assert (await login("eve")).mail_address is None                       # 디렉터리의 메일 속성을 변경하여 주소를 먼저 취득할 수 없다
    for name in ("mal", "gone", "pre"):
        u = await login(name)
        assert u.mail_address is None and u.email == f"{name}@ldap.local", name
    # 디렉터리의 이메일이 바뀌어도 사서함은 바뀌지 않는다
    attrs["kim"] = "kim@partner.org"
    u = await login("kim")
    assert (u.email, u.mail_address) == ("kim@partner.org", f"kim@{D}")
    use_mode("off")
    attrs["lee"] = f"lee@{D}"
    assert (await login("lee")).mail_address is None                       # 계정 파일 방식은 관리자가 등록하는 절차를 유지한다


# ── 외부 IdP ────────────────────────────────────────────────


def _idp(**kw):
    return {"id": "corp", "jit": True, "jit_mailbox": True, "link_by_email": False, "trust_email": False, "allowed_domains": [],
            "group_map": {}, **kw}


def _signin(name, email=None, ok=True):
    return {"sub": f"s-{name}", "email": email or f"{name}@{D}", "email_ok": ok, "name": name, "username": name, "groups": [], "amr": [],
            "acr": ""}


async def test_idp_mailbox_is_opt_in(db):
    from app.auth import external_idp as idp

    await seed(db)
    u, how = await idp.resolve_user(db, _idp(jit_mailbox=False), _signin("carol"))
    assert how == "jit" and u.mail_address is None
    # 나중에 켜면 다음 로그인에서 부여한다. 시험 로그인은 변경하지 않는다
    await idp.resolve_user(db, _idp(), _signin("carol"), dry_run=True)
    assert u.mail_address is None
    again, how = await idp.resolve_user(db, _idp(), _signin("carol"))
    assert how == "linked" and again.mail_address == f"carol@{D}"


@pytest.mark.parametrize("name,email,ok", [
    ("frank", f"ceo@{D}", True),                    # 다른 이름의 주소
    ("grace", f"grace@{D}", False),                 # IdP 가 확인하지 않은 이메일
    ("heidi", "heidi@partner.org", True),
])
async def test_idp_accounts_do_not_get_other_addresses(db, name, email, ok):
    from app.auth import external_idp as idp

    await seed(db)
    u, how = await idp.resolve_user(db, _idp(), _signin(name, email, ok))
    assert how == "jit" and u.mail_address is None


@pytest.mark.parametrize("name", ["noreply", "alice", "team", "gone", "postmaster"])
async def test_idp_names_that_are_taken_get_no_mailbox(db, name):
    from app.auth import external_idp as idp

    await seed(db)
    try:
        u, _ = await idp.resolve_user(db, _idp(), _signin(name))
    except idp.Refused:
        return
    assert u.username != name and u.mail_address is None and u.email != f"{name}@{D}"


async def test_idp_does_not_give_mailboxes_to_accounts_it_did_not_create(db):
    from app.auth import external_idp as idp

    await seed(db)
    u = user("ivan", box=False)
    db.add(u)
    await db.commit()
    await idp._ensure_mailbox(db, _idp(), u)
    assert u.mail_address is None


# ── 메일 로그인 ─────────────────────────────────────────────

OK, NO, DENY = (200, "OK"), (403, "NO"), (403, "DENY")


async def login(db, email, password, *, on=True, ip="203.0.113.7"):
    headers = [(b"x-auth-client-ip", ip.encode()), (b"x-auth-login", email.encode()), (b"x-mail-directory", b"on" if on else b"off")]
    req = Request({"type": "http", "method": "POST", "path": "/api/internal/mail-auth", "query_string": b"", "headers": headers,
                   "client": ("172.28.0.30", 1), "server": ("backend", 8000), "scheme": "http"})
    r = await internal_router.mail_auth(req, email=email, password=password, x_internal_key="k", db=db)
    return r.status_code, r.body.decode()


async def test_mail_login_with_the_directory(db):
    await seed(db)
    h = hash_password(PW)
    for name in ("alice", "sus", "pend"):
        (await db.get(User, name)).password_hash = h
    db.add_all([user("ldapuser", source="ldap"), user("nobox", box=False, pw=h), user("moved", email="moved@partner.org", pw=h)])
    route = (await db.execute(select(MailRoute).where(MailRoute.address == f"noreply@{D}"))).scalar_one()
    route.password_hash = d.hash_mailbox_password("service-password")
    await db.commit()
    assert await login(db, f"alice@{D}", PW) == OK
    assert await login(db, f"moved@{D}", PW) == OK
    assert await login(db, f"noreply@{D}", "service-password") == OK
    assert await login(db, f"noreply@{D}", "smtp-env-password") == OK          # .env 의 값을 교체한 경우
    # 계정 파일이 없으므로 판단을 미루지 않는다. 사서함이 없는 계정과 이메일만 같은 계정은 로그인할 수 없다
    for addr, pw in ((f"sus@{D}", PW), (f"pend@{D}", PW), (f"ldapuser@{D}", PW), (f"nobox@{D}", PW), ("moved@partner.org", PW),
                     (f"noreply@{D}", "wrong"), (f"scan@{D}", "x"), (f"gone@{D}", PW), (f"team@{D}", PW), (f"nobody@{D}", PW)):
        assert await login(db, addr, pw) == DENY, addr


async def test_mail_login_before_the_import_is_a_temporary_error(db):
    db.add(user("alice", box=False, pw=hash_password(PW)))
    await db.commit()
    assert (await login(db, f"alice@{D}", PW))[0] == 429


async def test_service_mailbox_failures_are_counted(db, monkeypatch):
    seen = []

    async def record(_pol, ip, kind="mail"):
        seen.append(ip)

    monkeypatch.setattr(internal_router.protocol_guard, "record_ip_failure", record)
    await seed(db)
    await login(db, f"noreply@{D}", "wrong")
    await login(db, f"nobody@{D}", "wrong")
    await login(db, f"noreply@{D}", "wrong", ip="172.28.0.10")                 # 내부 주소(시스템 메일)는 집계하지 않는다
    assert seen == ["203.0.113.7", "203.0.113.7"]


async def test_mail_login_with_account_files_is_unchanged(db, use_mode):
    """업데이트만 한 설치 — 메일서버의 계정 파일로 넘기는 경우가 이전과 같다."""
    use_mode("off")
    db.add_all([user("alice", box=False, pw=hash_password(PW)), user("ld", box=False, source="ldap"),
                MailRoute(address=f"noreply@{D}", kind="mailbox", password_hash=d.hash_mailbox_password("service-password")),
                MailRoute(address=f"gone@{D}", kind="retired")])
    await db.commit()
    assert await login(db, f"alice@{D}", PW, on=False) == OK
    assert await login(db, f"alice@{D}", "wrong", on=False) == NO
    assert await login(db, f"ld@{D}", "x", on=False) == NO
    assert await login(db, f"noreply@{D}", "service-password", on=False) == NO
    assert await login(db, f"nobody@{D}", "x", on=False) == NO
    # 삭제된 사용자의 비밀번호가 계정 파일에 남아 있어도 로그인할 수 없다
    assert await login(db, f"gone@{D}", "x", on=False) == DENY


def _salted(algo, scheme, password, salt=b"12345678"):
    return "{%s}" % scheme + base64.b64encode(hashlib.new(algo, password.encode() + salt).digest() + salt).decode()


def test_password_hashes_from_the_account_file():
    from passlib.hash import sha512_crypt

    crypt = sha512_crypt.using(rounds=1000).hash("pw-1")
    good = [_salted("sha512", "SSHA512", "pw-1"), _salted("sha256", "SSHA256", "pw-1"), "{SHA512-CRYPT}" + crypt, "{CRYPT}" + crypt, crypt]
    for h in good:
        assert d.can_verify(h) and d.verify_mailbox_password(h, "pw-1") and not d.verify_mailbox_password(h, "pw-2"), h[:16]
        assert not d.verify_mailbox_password(h, "")
    for h in ("{PLAIN}pw-1", "{CRYPT}*", "{SSHA512}AAAA", "{SSHA512}!!", "pw-1", "", None):
        assert not d.verify_mailbox_password(h, "pw-1"), h
    assert not d.can_verify("{PLAIN}pw-1") and not d.can_verify("") and not d.can_verify("pw-1")


async def test_lookup_endpoint(client, monkeypatch, use_mode):
    from app.db.session import async_session

    url, key = "/api/internal/mail-directory/lookup", {"X-Internal-Key": "k"}

    async def ready(value):
        async with async_session() as s:
            row = await s.get(SystemSetting, d.READY_KEY)
            if row is not None:
                await s.delete(row)
                await s.commit()
            if value:
                s.add(SystemSetting(key=d.READY_KEY, value="1"))
                await s.commit()

    async def get(name, addr, headers=key):
        return await client.get(url, params={"map": name, "key": addr}, headers=headers)

    await ready(False)
    assert (await get("mailbox", "a@b", {})).status_code == 401
    assert (await get("nope", "x")).status_code == 400
    # 계정을 가져오기 전에는 "없음"이 아니라 오류로 응답하여 수신 메일이 영구 거부되지 않게 한다
    assert (await get("mailbox", f"nobody@{D}")).status_code == 503
    await ready(True)
    try:
        assert (await get("mailbox", f"nobody@{D}")).json() == {"found": False, "value": None}
        assert (await get("domain", D)).json() == {"found": True, "value": "OK"}
    finally:
        await ready(False)
