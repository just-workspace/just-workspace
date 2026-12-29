"""메일 디렉터리의 관리 — 계정 파일에서 가져오기·내보내기, 서버 명령, 승인 처리, 설정 점검, 메일서버 설정과 조회 데몬."""

import asyncio
import importlib.util
import json
import re
from pathlib import Path
from types import SimpleNamespace

import pytest
from sqlalchemy import select

from app.admin import audit
from app.db.models import AuditLog, User
from app.mail import directory as d
from app.mail import directory_admin as a
from app.mail.directory_models import MailRoute
from tests.test_mail_directory import D, OK, db, login, seed, use_mode, user  # noqa: F401 — fixture 공용


@pytest.fixture()
def server(monkeypatch):
    """메일서버의 계정 파일(docker exec 의 대체)."""
    from app.mail import mailserver

    files: dict[str, str] = {"postfix-accounts.cf": "", "postfix-virtual.cf": ""}

    def fake(args, stdin_data=None, secrets=()):
        if args[:3] == ["setup", "email", "list"]:
            return 0, "\n".join(f"* {ln.split('|')[0]} ( 0 / ~ ) [0%]" for ln in files["postfix-accounts.cf"].splitlines())
        if args[:3] == ["setup", "email", "add"]:
            files["postfix-accounts.cf"] += f"{args[3]}|{{SHA512-CRYPT}}$6$x$y\n"
            return 0, ""
        if args[0] == "cat":
            return (0, files["mode"]) if "mode" in files else (1, "No such file")
        name = re.search(r"/tmp/docker-mailserver/([\w.-]+)", args[2]).group(1)
        if stdin_data is not None:
            files[name] = stdin_data
            return 0, ""
        return 0, files.get(name, "").strip()

    monkeypatch.setattr(mailserver, "_docker_exec", fake)
    return files


ACCOUNTS = f"""# 주석
noreply@{D}|{{SHA512-CRYPT}}$6$aa$bb
Alice@{D}|{{SHA512-CRYPT}}$6$cc$dd
ldapuser@{D}|{{SHA512-CRYPT}}$6$ee$ff
left@{D}|{{SHA512-CRYPT}}$6$gg$hh
shared@{D}|{{SHA512-CRYPT}}$6$ii$jj
idp@{D}|{{SHA512-CRYPT}}$6$kk$ll
trash@{D}|{{SHA512-CRYPT}}$6$mm$nn
"""
VIRTUAL = f"""sales@{D} alice@{D},shared@{D}
alice@{D} alice@{D},me@partner.org
shared@{D} alice@{D}
@old.example @{D}
"""


async def legacy_install(db, server):  # noqa: F811
    """1.1.0 에서 업데이트한 설치 — 사용자에 mail_address 가 없고 사서함은 계정 파일에만 있다."""
    server["postfix-accounts.cf"], server["postfix-virtual.cf"] = ACCOUNTS, VIRTUAL
    db.add_all([user("alice", box=False), user("ldapuser", box=False, source="ldap"), user("idp", box=False, source="oidc"),
                user("nomail", box=False), user("ext", box=False, source="ldap", email="ext@partner.org")])
    audit.stage_action(db, None, "user.delete", "user", "u-left", {"username": "left"})
    await db.commit()


async def routes_of(db):  # noqa: F811
    return {r.address: r for r in (await db.execute(select(MailRoute))).scalars()}


# ── 가져오기 ────────────────────────────────────────────────


async def test_import_classifies_every_account(db, use_mode, server):  # noqa: F811
    use_mode("off")
    await legacy_install(db, server)
    res = await a.import_accounts(db, await a.read_files(), retire={f"trash@{D}"})
    assert res.problems == []
    boxes = {u.username: u.mail_address for u in (await db.execute(select(User))).scalars()}
    assert boxes == {"alice": f"alice@{D}", "ldapuser": f"ldapuser@{D}", "idp": None, "nomail": None, "ext": None}
    routes = await routes_of(db)
    assert {k: r.kind for k, r in routes.items()} == {
        f"noreply@{D}": "mailbox", f"shared@{D}": "mailbox", f"idp@{D}": "mailbox", f"left@{D}": "retired", f"trash@{D}": "retired",
        f"sales@{D}": "alias", f"alice@{D}": "forward", "@old.example": "alias"}
    assert routes[f"noreply@{D}"].password_hash == "{SHA512-CRYPT}$6$aa$bb" and routes[f"left@{D}"].password_hash is None
    assert [x.split()[0] for x in res.app_password] == ["alice", "ldapuser"] and [x.split()[0] for x in res.no_mailbox] == ["nomail"]
    # 수신 판정이 달라지는 것은 폐기한 주소뿐이다
    assert sorted(x.split(":")[0] for x in res.differences) == [f"left@{D}", f"trash@{D}"]
    assert "$6$" not in json.dumps([res.items, res.problems, res.differences], ensure_ascii=False)
    use_mode("on")
    assert await d.lookup_alias(db, f"alice@{D}") == f"alice@{D},me@partner.org"
    assert await d.lookup_alias(db, f"shared@{D}") == f"alice@{D}" and await d.lookup_mailbox(db, f"shared@{D}")


async def test_import_is_repeatable_and_follows_the_files(db, use_mode, server):  # noqa: F811
    use_mode("off")
    await legacy_install(db, server)

    async def apply():
        await a.apply_import(db, await a.import_accounts(db, await a.read_files()))
        return await routes_of(db)

    def snapshot(routes):
        return {k: (r.kind, r.targets, r.password_hash) for k, r in routes.items()}

    first = snapshot(await apply())
    assert snapshot(await apply()) == first
    # 적용한 후 계정 파일을 변경하고 다시 실행한 경우
    server["postfix-accounts.cf"] = ACCOUNTS.replace("$aa$bb", "$zz$zz").replace(f"trash@{D}|", f"new@{D}|")
    server["postfix-virtual.cf"] = VIRTUAL.replace("sales@", "desk@")
    db.add_all([MailRoute(address=f"manual@{D}", kind="retired", note="삭제된 사용자 manual"), user("shared", box=False, source="ldap")])
    await db.commit()
    routes = await apply()
    assert routes[f"noreply@{D}"].password_hash.endswith("$zz$zz")
    assert f"trash@{D}" not in routes and f"sales@{D}" not in routes and {f"new@{D}", f"desk@{D}", f"manual@{D}"} <= set(routes)
    assert (await db.get(User, "shared")).mail_address == f"shared@{D}"         # 이후에 만들어진 계정의 사서함
    assert routes[f"shared@{D}"].kind == "forward"
    logged = (await db.execute(select(AuditLog.details).where(AuditLog.action == "mail.directory.import"))).scalars().all()
    assert len(logged) == 3 and not any("$6$" in x for x in logged)


async def test_import_reports_what_it_cannot_carry_over(db, use_mode, server):  # noqa: F811
    use_mode("off")
    server["postfix-accounts.cf"] = (f"noreply@{D}|{{PLAIN}}x\nq@{D}|{{SHA512-CRYPT}}$6$a$b|userdb_quota=1\na+b@{D}|x\n"
                                     f"dup@{D}|{{SHA512-CRYPT}}$6$a$b\n")
    server["postfix-virtual.cf"] = f"root admin@{D}\n@x.example @{D},@y.example\nok@{D} /etc/passwd\n"
    server["dovecot-quotas.cf"] = f"q@{D}:5G\n"
    db.add_all([user("u1", box=False, email=f"dup@{D}"), user("u2", box=False, email=f"DUP@{D}")])
    await db.commit()
    res = await a.import_accounts(db, await a.read_files())
    text = "\n".join(res.problems)
    for word in ("dovecot-quotas", "noreply@", "추가 속성", "a+b@", "둘 이상", "root:", "@x.example", "ok@"):
        assert word in text, word
    assert len(res.problems) == 8


async def test_import_refuses_an_unreadable_or_empty_account_file(db, server, monkeypatch):  # noqa: F811
    with pytest.raises(a.DirectoryError):
        await a.import_accounts(db, await a.read_files())
    from app.mail import mailserver

    monkeypatch.setattr(mailserver, "_docker_exec", lambda *_a, **_k: (1, "No such container"))
    with pytest.raises(a.DirectoryError):
        await a.read_files()


async def test_assign_missing(db, use_mode, server):  # noqa: F811
    use_mode("off")
    await legacy_install(db, server)
    db.add(user("off1", box=False, active=False))
    await db.commit()
    await a.import_accounts(db, await a.read_files(), assign_missing=True)
    assert (await db.get(User, "nomail")).mail_address == f"nomail@{D}"
    assert (await db.get(User, "ext")).mail_address is None and (await db.get(User, "off1")).mail_address is None


async def test_export_restores_a_working_account_file(db, use_mode, server):  # noqa: F811
    use_mode("off")
    await legacy_install(db, server)
    await a.apply_import(db, await a.import_accounts(db, await a.read_files()))
    use_mode("on")
    db.add(user("newbie"))
    await db.commit()
    await a.set_alias(db, f"all@{D}", [f"newbie@{D}", f"alice@{D}"])
    server["postfix-virtual.cf"] += "root alice\n"
    res = await a.export_accounts(db, await a.read_files())
    assert res.added == [f"newbie@{D}"] and res.removed == [f"left@{D}"]
    await a.apply_export(db, res)
    got, before = a.parse_accounts(server["postfix-accounts.cf"]), a.parse_accounts(ACCOUNTS)
    assert got[f"noreply@{D}"] == before[f"noreply@{D}"] and got[f"ldapuser@{D}"] == before[f"ldapuser@{D}"]
    # 전환한 동안 변경된 비밀번호의 이전 값이 다시 유효해지지 않는다
    assert got[f"alice@{D}"][0] != before[f"alice@{D}"][0] and got[f"alice@{D}"][0].startswith("{SHA512-CRYPT}$6$")
    virtual = a.parse_virtual(server["postfix-virtual.cf"])
    assert virtual[f"all@{D}"] == [f"newbie@{D}", f"alice@{D}"] and virtual["root"] == ["alice"] and virtual["@old.example"] == [f"@{D}"]
    use_mode("off")
    assert await a.missing_accounts(db, await a.read_files()) == [f"nomail@{D}"]


# ── 서버 명령 ───────────────────────────────────────────────


async def test_service_addresses_are_managed_only_with_the_directory(db, use_mode):  # noqa: F811
    use_mode("off")
    for call in (a.set_mailbox(db, f"x@{D}", "long-enough-pw"), a.set_alias(db, f"x@{D}", [f"y@{D}"])):
        with pytest.raises(a.DirectoryError, match="setup email"):
            await call


async def test_managing_service_mailboxes_and_aliases(db):  # noqa: F811
    await seed(db)
    assert await a.set_mailbox(db, f"Printer@{D}", "printer-password") == "created"
    assert await login(db, f"printer@{D}", "printer-password") == OK
    assert await a.set_mailbox(db, f"printer@{D}", "printer-password-2") == "updated"
    assert (await login(db, f"printer@{D}", "printer-password"))[0] == 403
    assert await a.set_alias(db, f"postmaster@{D}", [f"alice@{D}"]) == "alias"       # 관리용 주소는 관리자가 등록할 수 있다
    assert await a.set_alias(db, f"crew@{D}", ["group:운영팀"]) == "alias"
    assert sorted((await d.lookup_alias(db, f"crew@{D}")).split(",")) == [f"alice@{D}", f"sus@{D}"]
    assert await a.set_alias(db, f"alice@{D}", [f"alice@{D}", "me@partner.org"]) == "forward"
    assert await a.set_alias(db, f"printer@{D}", [f"alice@{D}"]) == "mailbox"
    assert await login(db, f"printer@{D}", "printer-password-2") == OK
    for call in (a.set_mailbox(db, f"alice@{D}", "long-enough-pw"), a.set_mailbox(db, f"gone@{D}", "long-enough-pw"),
                 a.set_mailbox(db, f"s@{D}", "short"), a.set_mailbox(db, "x@gmail.com", "long-enough-pw"),
                 a.set_alias(db, f"gone@{D}", [f"alice@{D}"]), a.set_alias(db, f"s@{D}", [f"s@{D}"]),
                 a.set_alias(db, f"s@{D}", ["group:없음"]), a.set_alias(db, f"s@{D}", ["|/bin/sh"]),
                 a.set_alias(db, "@old.example", ["@old.example"]), a.remove_route(db, f"none@{D}")):
        with pytest.raises(a.DirectoryError):
            await call
        await db.rollback()
    actions = (await db.execute(select(AuditLog.details).where(AuditLog.action.like("mail.route.%")))).scalars().all()
    assert len(actions) == 6 and not any("password" in x for x in actions)


async def test_taking_over_a_mailbox_must_be_explicit(db):  # noqa: F811
    await seed(db)
    db.add(user("heir", box=False))
    await db.commit()
    for addr in (f"gone@{D}", f"noreply@{D}", f"alice@{D}", f"team@{D}"):
        with pytest.raises(a.DirectoryError):
            await a.assign(db, "heir", addr)
        await db.rollback()
    for addr in (f"alice@{D}", f"team@{D}"):
        with pytest.raises(a.DirectoryError):
            await a.reserve(db, addr)
        await db.rollback()
    with pytest.raises(a.DirectoryError):
        await a.assign(db, "heir", f"alice@{D}", replace=True)
    await db.rollback()
    assert await a.assign(db, "heir", f"gone@{D}", replace=True) == f"gone@{D}"
    assert (await d.lookup_user(db, f"gone@{D}"))["kind"] == "user"
    with pytest.raises(a.DirectoryError, match="이미 사서함"):
        await a.assign(db, "heir", f"other@{D}")


def test_cli_accepts_the_documented_commands():
    from app.cli import build_parser

    text = (Path(__file__).resolve().parents[2] / "docs" / "operate.md").read_text(encoding="utf-8")
    used = set(re.findall(r"app\.cli (mail-directory [a-z-]+(?: --[a-z-]+)*)", text))
    assert len(used) >= 6
    extra = {"set-mailbox": ["x@y"], "assign": ["kim"], "remove": ["x@y"], "set-alias": ["x@y", "z@y"]}
    for cmd in used:
        parts = cmd.split()
        assert build_parser().parse_args([*parts, *extra.get(parts[1], [])]).func


# ── 승인과 설정 점검 ────────────────────────────────────────


async def test_approval_in_each_mode(db, use_mode, server, monkeypatch):  # noqa: F811
    from app.admin.router import activate_user

    async def none(*_a, **_k):
        return []

    for name in ("app.calendar.service.get_calendars", "app.calendar.service.create_calendar",
                 "app.contacts.service.get_address_books", "app.contacts.service.create_address_book"):
        monkeypatch.setattr(name, none)
    server["postfix-accounts.cf"] = f"jimin@{D}|x\n"
    use_mode("off")
    db.add_all([user("min", box=False, active=False), user("kim", box=False, active=False)])
    await db.commit()
    # 다른 주소의 일부와 일치하는 이름(min 과 jimin)도 계정 파일에 등록된다
    assert await activate_user(db, await db.get(User, "min"), send_welcome=False) is True
    assert f"\nmin@{D}|" in server["postfix-accounts.cf"]
    assert (await db.get(User, "min")).mail_address == f"min@{D}"
    use_mode("on")
    before = server["postfix-accounts.cf"]
    assert await activate_user(db, await db.get(User, "kim"), send_welcome=False) is True
    assert server["postfix-accounts.cf"] == before and (await db.get(User, "kim")).mail_address == f"kim@{D}"


async def test_advisories(db, use_mode, server):  # noqa: F811
    from app import advisories as adv

    async def keys():
        return [i["key"] for i in await adv._mail_directory_problems(db)]

    use_mode("off")
    await legacy_install(db, server)
    assert await keys() == ["mail_accounts_missing", "mail_accounts_deleted"]
    server["postfix-accounts.cf"] += f"nomail@{D}|x\n"
    assert await adv._mail_directory_problems(db) == [
        {"key": "mail_accounts_deleted", "vars": {"count": 1, "addresses": f"left@{D}"}}]
    await a.reserve(db, f"left@{D}")
    assert await login(db, f"left@{D}", "Left-Pass", on=False) == (403, "DENY")
    assert await keys() == []
    server["mode"] = "on\n"
    assert await keys() == ["mail_directory_mismatch"]
    use_mode("on")
    assert await keys() == ["mail_directory_not_ready"]
    await a.apply_import(db, await a.import_accounts(db, await a.read_files()))
    assert await keys() == []
    cfg = SimpleNamespace(host="mailserver", user=f"noreply@{D}", from_addr=f"공지 <notice@{D}>")
    assert await adv._directory_sender_problem(db, cfg, {}) is None
    for sender in (f"alice@{D}", "x@gmail.com", f"left@{D}"):
        cfg.from_addr = sender
        assert (await adv._directory_sender_problem(db, cfg, {}))["key"] == "mail_sender_directory", sender
        assert await adv._directory_sender_problem(db, cfg, {"MAIL_SENDER_LOGIN_CHECK": "off"}) is None
    values = {"backend": "on", "mailserver": "off", "count": 1, "addresses": "x", "login": "l", "from": "f"}
    for key in ("mail_accounts_deleted", "mail_directory_mismatch", "mail_directory_not_ready", "mail_accounts_missing", "mail_sender_directory"):
        title, body = adv.describe({"key": key, "vars": values})
        assert title != key and body


# ── 메일서버 설정과 조회 데몬 ───────────────────────────────

ROOT = Path(__file__).resolve().parents[2]
CONFIG = ROOT / "mailserver" / "config"


@pytest.fixture()
def daemon(monkeypatch):
    spec = importlib.util.spec_from_file_location("jw_mail_directory", CONFIG / "mail-directory.py")
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    m.clock, m.down, m.data = 1000.0, False, {}

    def fetch(name, key):
        if m.down:
            raise OSError("down")
        return m.data.get((name, key))

    monkeypatch.setattr(m, "fetch", fetch)
    monkeypatch.setattr(m, "time", SimpleNamespace(monotonic=lambda: m.clock))
    return m


async def test_daemon_never_turns_an_outage_into_a_permanent_rejection(daemon):
    m = daemon
    m.data[("mailbox", "kim@x")] = "x/kim/"
    assert await m.lookup("mailbox", "Kim@x") == ("OK", "x/kim/")
    assert await m.lookup("mailbox", "new@x") == ("NOTFOUND", "")
    for key in ("kim@x", "new@x", "@x"):
        assert await m.lookup("alias", key) == ("NOTFOUND", "")
    m.down, m.clock = True, m.clock + 120
    # Postfix 는 별칭 표를 먼저 조회한다. 기존 사서함은 계속 수신한다
    assert await m.lookup("alias", "kim@x") == await m.lookup("alias", "@x") == ("NOTFOUND", "")
    assert await m.lookup("mailbox", "kim@x") == ("OK", "x/kim/")
    # 직전에 없었던 주소라도 그 사이에 등록되었을 수 있으므로 없는 주소로 단정하지 않는다
    assert (await m.lookup("mailbox", "new@x"))[0] == "TEMP"
    assert (await m.lookup("mailbox", "first@x"))[0] == (await m.lookup("alias", "first@x"))[0] == "TEMP"
    m.clock += m.STALE_MAX
    assert (await m.lookup("mailbox", "kim@x"))[0] == "TEMP"
    m.down = False
    m.data.clear()
    assert await m.lookup("mailbox", "kim@x") == ("NOTFOUND", "")
    assert (await m.lookup("nope", "x"))[0] == "PERM"


async def test_daemon_cache_keeps_known_addresses_under_a_dictionary_attack(daemon, monkeypatch):
    m = daemon
    monkeypatch.setattr(m, "CACHE_MAX", 100)
    m.data[("mailbox", "kim@x")] = "x/kim/"
    await m.lookup("mailbox", "kim@x")
    for i in range(300):
        m.clock += 0.001
        await m.lookup("mailbox", f"r{i}@x")
    assert len(m._cache) <= 101 and ("mailbox", "kim@x") in m._cache


async def test_daemon_speaks_the_socketmap_protocol(daemon):
    m = daemon
    m.data[("alias", "팀@x")] = "a@x,b@x"
    srv = await asyncio.start_server(m.handle, "127.0.0.1", 0)
    r, w = await asyncio.open_connection(*srv.sockets[0].getsockname())
    w.write(m.netstring("alias 팀@x") + m.netstring("alias none@x"))
    assert await m.read_netstring(r) == "OK a@x,b@x" and await m.read_netstring(r) == "NOTFOUND "
    w.write(b"99999999999:")
    assert await r.read() == b""
    w.close()
    srv.close()


def test_mail_server_scripts():
    sh = (CONFIG / "user-patches.sh").read_text(encoding="utf-8")
    # 주석 처리만 하면 DMS 의 변경 감지기가 주석을 해제하여 계정 파일의 비밀번호가 다시 유효해진다 — 줄을 삭제해야 한다
    assert "sed -i '/!include auth-passwdfile\\.inc/d'" in sh
    assert "MAIL_DIRECTORY_MODE:-off" in sh and a.MODE_MARKER in sh and a.CONFIG_DIR in sh
    for name in ("domain", "mailbox", "alias", "sender"):
        assert f"$MD_MAP:{name}" in sh
    assert "MAIL_DIRECTORY_MODE: ${MAIL_DIRECTORY_MODE:-off}" in (ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    from app.config import Settings

    assert Settings.model_fields["mail_directory_mode"].default == "off"


def test_installer_password_hash_is_supported():
    """설치 관리자가 계정 파일에 기록하는 발신 계정의 해시({SSHA512})를 가져온 후에도 로그인할 수 있어야 한다."""
    source = (ROOT / "installer" / "app" / "render.py").read_text(encoding="utf-8")
    scope: dict = {}
    exec("import base64, hashlib\n" + re.search(r"def ssha512\(.*?\n\n\n", source, re.S).group(0), scope)      # noqa: S102
    stored = scope["ssha512"]("generated-password", "seed")
    assert d.verify_mailbox_password(stored, "generated-password") and not d.verify_mailbox_password(stored, "other")


async def test_welcome_mail_waits_for_a_new_mailbox(db, use_mode, server, monkeypatch):  # noqa: F811
    """계정 파일에 추가한 사서함은 메일서버가 다시 읽은 후에 환영 메일을 보낸다 — 바로 보내면 반송된다. 승인 요청은 대기하지 않는다."""
    import asyncio

    from app.admin import router as ar
    from app.mail import mailserver as ms

    async def none(*_a, **_k):
        return []

    for name in ("app.calendar.service.get_calendars", "app.calendar.service.create_calendar",
                 "app.contacts.service.get_address_books", "app.contacts.service.create_address_book"):
        monkeypatch.setattr(name, none)
    order: list[str] = []
    ready = asyncio.Event()

    async def wait(email, **_k):
        await ready.wait()
        order.append(f"ready {email}")
        return True

    async def welcome(email, _username):
        order.append(f"welcome {email}")

    monkeypatch.setattr(ms, "wait_mailbox_ready", wait)
    monkeypatch.setattr(ar, "_send_welcome_email", welcome)
    use_mode("off")
    db.add_all([user("newbie", box=False, active=False), user("other", box=False, active=False)])
    await db.commit()
    assert await ar.activate_user(db, await db.get(User, "newbie")) is True
    assert order == []
    ready.set()
    await asyncio.gather(*ar._welcome_tasks)
    assert order == [f"ready newbie@{D}", f"welcome newbie@{D}"]
    # 메일 디렉터리 방식에서는 승인과 동시에 수신할 수 있으므로 대기하지 않는다
    use_mode("on")
    order.clear()
    await ar.activate_user(db, await db.get(User, "other"))
    assert order == [f"welcome other@{D}"]


async def test_wait_mailbox_ready_polls_dovecot(monkeypatch):
    from app.mail import mailserver as ms

    calls: list[list[str]] = []

    def run(cmd, *_a):
        calls.append(cmd)
        return (0 if len(calls) == 3 else 67), ""
    monkeypatch.setattr(ms, "_docker_exec", run)
    assert await ms.wait_mailbox_ready("a@example.com", interval=0) is True
    assert calls == [["doveadm", "user", "a@example.com"]] * 3
    assert await ms.wait_mailbox_ready("a@example.com", timeout=0, interval=0) is False
    assert await ms.wait_mailbox_ready("--help") is False


# ── 새로 설치한 메일 서버의 초기 등록 ───────────────────────


FRESH = f"noreply@{D}|{{SSHA512}}aa\nadmin@{D}|{{SSHA512}}bb\n"      # 설치 관리자가 작성하는 계정 파일(installer/app/render.py)


async def test_initialize_registers_the_accounts_of_a_new_install(db, server):  # noqa: F811
    server["postfix-accounts.cf"] = FRESH
    db.add(user("admin", box=False, is_admin=True, logged_in=False))
    await db.commit()
    assert await d.lookup_mailbox(db, f"noreply@{D}") is None and not await d.ready(db)

    res = await a.initialize(db)
    assert res.ready and [r[0] for r in res.added] == [f"noreply@{D}", f"admin@{D}"] and not res.skipped
    assert await d.ready(db) and await a.differences(db, server) == []
    assert (await d.lookup_user(db, f"admin@{D}"))["login"] is True
    r = await login(db, f"noreply@{D}", "smtp-env-password")
    assert r == OK
    # 다시 실행해도 변경하지 않는다
    again = await a.initialize(db)
    assert not again.ready and not again.added


async def test_initialize_assigns_mailboxes_to_accounts_created_before_the_mail_zone(db, server):  # noqa: F811
    """메일 구역을 나중에 켠 설치 — 기존 계정의 이메일은 접속 주소의 도메인이다."""
    server["postfix-accounts.cf"] = FRESH
    db.add_all([user("admin", box=False, is_admin=True, email="admin@ws.example.net"), user("kim", box=False, email="kim@ws.example.net"),
                user("wait", box=False, active=False, logged_in=False, email="wait@ws.example.net"),
                user("sus", box=False, active=False, suspended=True, email="sus@ws.example.net"),
                user("dir", box=False, source="ldap", email=f"dir@{D}"), user("dir2", box=False, source="ldap", email=f"boss@{D}"),
                user("sso", box=False, source="oidc", email=f"sso@{D}")])
    await db.commit()
    res = await a.initialize(db)
    assert {r[0] for r in res.added} == {f"{x}@{D}" for x in ("noreply", "admin", "kim", "sus", "dir")}
    assert {u.username for u in (await db.execute(select(User).where(User.mail_address.is_(None)))).scalars()} == {"wait", "dir2", "sso"}


async def test_initialize_refuses_a_mail_server_with_other_accounts(db, server):  # noqa: F811
    """사용하던 메일 서버에서 가져오기 대신 실행하면 나머지 주소가 없는 주소가 되므로 거부한다."""
    server["postfix-accounts.cf"] = FRESH + f"shared@{D}|{{SHA512-CRYPT}}$6$ii$jj\n"
    db.add(user("admin", box=False, is_admin=True))
    await db.commit()
    with pytest.raises(a.DirectoryError, match=f"shared@{D}"):
        await a.initialize(db)
    await db.rollback()
    assert not await d.ready(db)


async def test_initialize_requires_directory_mode(db, server, use_mode):  # noqa: F811
    use_mode("off")
    server["postfix-accounts.cf"] = FRESH
    with pytest.raises(a.DirectoryError, match="off"):
        await a.initialize(db)
    assert not await d.ready(db)
