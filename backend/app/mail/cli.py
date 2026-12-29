"""메일 디렉터리의 서버 명령 — python -m app.cli mail-directory …

전환과 원복 절차는 docs/operate.md "메일 디렉터리"에 기술한다.
"""

from __future__ import annotations

import argparse
import asyncio
import getpass
import sys


def _csv(raw: str) -> set[str]:
    return {x.strip().lower() for x in (raw or "").split(",") if x.strip()}


def _print_rows(rows: list[tuple[str, str, str]]) -> None:
    width = max([len(r[0]) for r in rows] + [10])
    for address, kind, info in rows:
        print(f"  {address:<{width}}  {kind}{'  ' + info if info else ''}")


async def _status(db, args) -> int:
    from app.mail import directory as d
    from app.mail import directory_admin as a

    server = await a.server_mode()
    print(f"방식(backend):     {d.mode()}")
    print(f"방식(메일서버):    {server or '확인할 수 없음'}")
    print(f"계정 등록:         {'완료' if await d.ready(db) else '하지 않음'}")
    print(f"수신 도메인:       {', '.join(sorted(await d.mail_domains(db)))}")
    print(f"등록된 주소:       {len(await a.listing(db))}건")
    if server and server != d.mode():
        print("[주의] 두 컨테이너의 방식이 다릅니다. .env 를 확인하고 docker compose up -d backend mailserver 를 실행하십시오")
        return 1
    return 0


async def _import(db, args) -> int:
    from app.mail import directory as d
    from app.mail import directory_admin as a

    if d.directory_on() and await d.ready(db) and not args.force:
        raise a.DirectoryError("이미 디렉터리 방식으로 동작하고 있어 계정 파일이 최신이 아닐 수 있습니다. 계정 파일의 내용으로 덮어쓰려면 --force 를 지정하십시오")
    res = await a.import_accounts(db, await a.read_files(), retire=_csv(args.retire), keep=_csv(args.keep),
                                  assign_missing=args.assign_missing)
    print("가져올 내용")
    _print_rows(res.items)
    for title, rows in (
        ("전환하면 수신 판정이 달라지는 주소", res.differences),
        ("전환하면 메일 앱에 앱 비밀번호가 필요한 사용자(LDAP — 웹메일은 그대로 사용할 수 있음)", res.app_password),
        ("사서함이 없는 사용자(--assign-missing 으로 부여할 수 있음)", res.no_mailbox),
        ("확인이 필요한 항목", res.problems),
    ):
        if rows:
            print(title)
            for r in rows:
                print(f"  {r}")
    if not args.apply:
        await db.rollback()
        print("변경하지 않았습니다. 적용하려면 --apply 를 추가하십시오")
        return 0
    if res.problems and not args.accept:
        await db.rollback()
        print("ERROR: 확인이 필요한 항목이 있어 적용하지 않았습니다. 확인한 후 --accept 를 추가하십시오", file=sys.stderr)
        return 1
    await a.apply_import(db, res)
    print("적용했습니다. 메일서버의 동작은 MAIL_DIRECTORY_MODE 를 변경할 때까지 바뀌지 않습니다")
    return 0


async def _init(db, args) -> int:
    from app.mail import directory_admin as a

    res = await a.initialize(db)
    if res.added:
        print("등록한 주소")
        _print_rows(res.added)
    if res.skipped:
        print(f"사서함을 부여하지 못한 사용자(같은 주소가 이미 사용 중): {', '.join(res.skipped)}")
    print("메일 디렉터리의 사용을 시작했습니다" if res.ready else "메일 디렉터리를 이미 사용하고 있습니다")
    return 0


async def _check(db, args) -> int:
    from app.mail import directory_admin as a

    rows = await a.differences(db, await a.read_files())
    for r in rows:
        print(r)
    print(f"계정 파일과 판정이 다른 주소: {len(rows)}건")
    return 1 if rows else 0


async def _export(db, args) -> int:
    from app.mail import directory_admin as a

    res = await a.export_accounts(db, await a.read_files())
    for title, rows in (("추가", res.added), ("제외(예약된 주소 등)", res.removed)):
        for r in rows:
            print(f"  {title}: {r}")
    print(f"계정 {len(a.parse_accounts(res.accounts))}건, 별칭 {len(a.parse_virtual(res.virtual))}건")
    if not args.apply:
        print("변경하지 않았습니다. 적용하려면 --apply 를 추가하십시오")
        return 0
    stamp = await a.apply_export(db, res)
    print(f"메일서버의 계정 파일을 갱신했습니다(이전 파일: *.{stamp}). MAIL_DIRECTORY_MODE=off 로 변경하고 컨테이너를 재생성하십시오")
    return 0


async def _list(db, args) -> int:
    from app.mail import directory_admin as a

    _print_rows(await a.listing(db))
    return 0


async def _assign(db, args) -> int:
    from app.mail import directory_admin as a

    print(f"{args.username}: {await a.assign(db, args.username, args.address, replace=args.replace)}")
    return 0


async def _set_mailbox(db, args) -> int:
    from app.mail import directory_admin as a

    if sys.stdin.isatty():
        password = getpass.getpass("비밀번호: ")
        if password != getpass.getpass("비밀번호 확인: "):
            raise a.DirectoryError("두 비밀번호가 다릅니다")
    else:
        password = sys.stdin.readline().rstrip("\r\n")
    how = await a.set_mailbox(db, args.address, password, replace=args.replace, new_domain=args.new_domain)
    print(f"{args.address}: {'사서함을 등록했습니다' if how == 'created' else '비밀번호를 변경했습니다'}")
    return 0


async def _set_alias(db, args) -> int:
    from app.mail import directory_admin as a

    kind = await a.set_alias(db, args.address, args.targets, replace=args.replace, new_domain=args.new_domain)
    print(f"{args.address} → {', '.join(args.targets)} ({kind})")
    return 0


async def _reserve(db, args) -> int:
    from app.mail import directory_admin as a

    await a.reserve(db, args.address)
    print(f"{args.address}: 예약했습니다")
    return 0


async def _remove(db, args) -> int:
    from app.mail import directory_admin as a

    from app.mail import directory as d

    print(f"{args.address}: 삭제했습니다({await a.remove_route(db, args.address)}). 사서함에 남은 메일은 삭제하지 않습니다")
    if not d.directory_on():
        print("메일서버의 계정 파일에 계정이 남아 있으면 이전 비밀번호로 로그인할 수 있습니다. setup email del 로 계정을 삭제하십시오")
    return 0


def _run(fn):
    def cmd(args) -> int:
        async def go() -> int:
            from app.db.session import async_session
            from app.mail.directory_admin import DirectoryError

            async with async_session() as db:
                try:
                    return await fn(db, args)
                except DirectoryError as e:
                    await db.rollback()
                    print(f"ERROR: {e}", file=sys.stderr)
                    return 1

        return asyncio.run(go())

    return cmd


def add_parsers(sub) -> None:
    root = sub.add_parser("mail-directory", help="내장 메일서버의 사용자·주소 관리와 방식 전환(docs/operate.md)")
    cmds = root.add_subparsers(dest="mail_command", required=True)

    def add(name: str, fn, help_: str) -> argparse.ArgumentParser:
        p = cmds.add_parser(name, help=help_)
        p.set_defaults(func=_run(fn))
        return p

    add("status", _status, "현재 방식과 가져오기 여부를 표시한다")
    add("init", _init, "새로 설치한 메일 서버의 계정을 등록하고 사용을 시작한다(설치 관리자가 실행한다)")
    p = add("import", _import, "계정 파일의 계정·별칭을 가져온다(--apply 가 없으면 결과만 표시)")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--accept", action="store_true", help="확인이 필요한 항목이 있어도 적용한다")
    p.add_argument("--retire", default="", help="폐기할 주소(쉼표 구분) — 수신과 로그인을 거부하고 예약한다")
    p.add_argument("--keep", default="", help="삭제된 사용자의 주소 가운데 서비스 사서함으로 유지할 주소(쉼표 구분)")
    p.add_argument("--assign-missing", action="store_true", help="사서함이 없는 활성 사용자에게 <아이디>@<DOMAIN> 을 부여한다")
    p.add_argument("--force", action="store_true", help="디렉터리 방식으로 동작 중이어도 계정 파일의 내용으로 덮어쓴다")
    add("check", _check, "계정 파일과 디렉터리의 수신 판정을 비교한다(다르면 종료 코드 1)")
    p = add("export", _export, "디렉터리의 내용으로 계정 파일을 다시 만든다 — 계정 파일 방식으로 되돌리기 전에 실행한다")
    p.add_argument("--apply", action="store_true")
    add("list", _list, "사서함·별칭·예약 주소를 표시한다")
    p = add("assign", _assign, "사용자에게 사서함을 부여한다")
    p.add_argument("username")
    p.add_argument("--address", help="기본값은 <아이디>@<DOMAIN>")
    p.add_argument("--replace", action="store_true", help="기존 서비스 사서함·예약 주소를 남아 있는 메일과 함께 인계한다")
    p = add("set-mailbox", _set_mailbox, "서비스 사서함을 등록하거나 비밀번호를 변경한다(비밀번호는 표준 입력)")
    p.add_argument("address")
    p.add_argument("--replace", action="store_true", help="별칭·예약 주소를 사서함으로 변경한다")
    p.add_argument("--new-domain", action="store_true", help="새 수신 도메인을 추가한다")
    p = add("set-alias", _set_alias, "별칭·전달·배포 목록을 등록한다")
    p.add_argument("address", help="별칭 주소. @old.example 은 도메인 전체")
    p.add_argument("targets", nargs="+", help="대상 주소, group:<그룹 이름>, 별칭 도메인이면 @<도메인>")
    p.add_argument("--replace", action="store_true", help="예약 주소를 별칭으로 변경한다")
    p.add_argument("--new-domain", action="store_true", help="새 수신 도메인을 추가한다")
    p = add("reserve", _reserve, "주소를 예약한다 — 메일 로그인을 거부하고 다른 사람에게 부여하지 않는다")
    p.add_argument("address")
    p = add("remove", _remove, "서비스 사서함·별칭·전달·예약을 삭제한다(메일은 유지)")
    p.add_argument("address")
