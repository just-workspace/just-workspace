"""설정 점검 — 업데이트로 동작이 변경되어 관리자의 조치가 필요한 구성을 찾는다.

호출 위치:
- 업데이트의 사전 점검·확인 단계(설치 관리자가 `python -m app.cli check-config --json` 을 실행하여 작업 화면에 주의로 표시한다)
- 새 버전의 첫 기동(버전마다 한 번, 해당 항목이 있으면 관리자에게 알린다 — 설치 관리자를 사용하지 않는 서버 포함)
- 터미널: `python -m app.cli check-config`

아무 것도 변경하지 않는다. 확인할 수 없는 항목은 보고하지 않는다.
"""
from __future__ import annotations

import logging
import os
from email.utils import parseaddr

from sqlalchemy.ext.asyncio import AsyncSession

from app.mail import directory, directory_admin

logger = logging.getLogger(__name__)

NOTIFIED_KEY = "advisories.notified_version"


def _logins(raw: str) -> set[str]:
    return {p.strip().lower() for p in raw.split(",") if p.strip()}


def _without_tag(address: str) -> str:
    local, _, domain = address.lower().rpartition("@")
    return f"{local.split('+', 1)[0]}@{domain}" if domain else address.lower()


def mail_sender_problem(*, host: str, user: str, from_addr: str, smtp_user: str, domain: str, builtin: bool,
                        env: dict[str, str]) -> dict | None:
    """시스템 메일이 내장 메일 서버의 발신 주소 검사(mailserver/config/user-patches.sh)에서 거부되는 구성인지 판정한다.

    검사는 로그인 본인의 주소와 MAIL_SYSTEM_LOGINS(기본값 SMTP_USER)에 있는 로그인만 허용한다. 관리 화면에서 발송 계정을 다른 내장
    사서함으로 변경하고 보낸이 주소를 그대로 두면 초대·비밀번호 재설정 메일이 거부된다. 별칭으로 등록된 보낸이 주소는 허용되지만
    별칭 목록은 메일 컨테이너에 있어 여기서는 확인할 수 없다.
    """
    if not builtin or env.get("MAIL_SENDER_LOGIN_CHECK", "on").strip().lower() == "off":
        return None
    if host.strip().lower() not in {"mailserver", "ws-mailserver", f"mail.{domain}".lower()} or "@" not in user:
        return None
    allowed = _logins(env.get("MAIL_SYSTEM_LOGINS", "")) or _logins(smtp_user)
    sender = parseaddr(from_addr)[1] or from_addr
    if user.strip().lower() in allowed or _without_tag(sender) == user.strip().lower():
        return None
    return {"key": "mail_sender_login", "vars": {"login": user.strip(), "from": sender, "logins": ",".join(
        dict.fromkeys(x for x in (smtp_user.strip(), user.strip()) if x))}}


async def _directory_sender_problem(db: AsyncSession, cfg, env: dict[str, str]) -> dict | None:
    """메일 디렉터리 방식에서 시스템 메일의 보낸이 주소를 발송 계정이 사용할 수 있는지 판정한다."""
    sender = parseaddr(cfg.from_addr)[1] or cfg.from_addr
    if (env.get("MAIL_SENDER_LOGIN_CHECK", "on").strip().lower() == "off" or not directory.is_builtin_host(cfg.host)
            or "@" not in cfg.user or not await directory.ready(db)):
        return None
    if directory.norm(cfg.user) in (await directory.lookup_sender(db, sender) or "").split(","):
        return None
    return {"key": "mail_sender_directory", "vars": {"login": cfg.user.strip(), "from": sender}}


async def _mail_directory_problems(db: AsyncSession) -> list[dict]:
    """메일 디렉터리의 전환·원복이 완료되지 않은 상태와, 계정 파일 방식에서 계정이 없는 사용자와 삭제된 사용자의 계정."""
    mode, server = directory.mode(), await directory_admin.server_mode()
    if server and server != mode:
        return [{"key": "mail_directory_mismatch", "vars": {"backend": mode, "mailserver": server}}]
    if mode == "on":
        return [] if await directory.ready(db) else [{"key": "mail_directory_not_ready", "vars": {}}]
    try:
        files = await directory_admin.read_files()
    except directory_admin.DirectoryError:
        return []
    out = []
    for key, found in (("mail_accounts_missing", await directory_admin.missing_accounts(db, files)),
                       ("mail_accounts_deleted", await directory_admin.deleted_accounts(db, files))):
        if found:
            shown = ", ".join(found[:10]) + (" …" if len(found) > 10 else "")
            out.append({"key": key, "vars": {"count": len(found), "addresses": shown}})
    return out


async def collect(db: AsyncSession, env: dict[str, str] | None = None) -> list[dict]:
    """[{"key", "vars"}]. 항목 하나의 점검이 실패해도 나머지는 수행한다."""
    from app.admin.settings import builtin_mailserver_enabled, get_smtp_config
    from app.config import get_settings

    env = dict(os.environ if env is None else env)
    s = get_settings()
    out: list[dict] = []
    try:
        cfg = await get_smtp_config(db)
        builtin = await builtin_mailserver_enabled(db)
        if directory.directory_on():
            found = await _directory_sender_problem(db, cfg, env) if builtin else None
        else:
            found = mail_sender_problem(host=cfg.host, user=cfg.user, from_addr=cfg.from_addr, smtp_user=s.smtp_user,
                                        domain=s.domain, builtin=builtin, env=env)
        if found:
            out.append(found)
        if builtin:
            out += await _mail_directory_problems(db)
    except Exception as e:  # noqa: BLE001
        logger.warning("[advisories] 메일 발송 설정을 확인하지 못했습니다(%s)", type(e).__name__)
    try:
        from app.git import gitea
        from app.zones import zone_installed

        if s.gitea_token and zone_installed("git"):
            missing = await gitea.missing_admin_scopes(force=True)      # None = Git 서버에 연결하지 못함
            if missing:
                out.append({"key": "gitea_token_scopes", "vars": {"scopes": ", ".join(missing)}})
    except Exception as e:  # noqa: BLE001
        logger.warning("[advisories] Git 관리 토큰을 확인하지 못했습니다(%s)", type(e).__name__)
    return out


def describe(item: dict) -> tuple[str, str]:
    """(제목, 조치 방법) — 터미널·작업 기록·알림용. 화면의 문구는 프런트 사전(admin.update.warning.*)에 있다."""
    v = item.get("vars") or {}
    if item["key"] == "mail_sender_login":
        return ("시스템 메일이 거부될 수 있습니다",
                f"발송 계정({v['login']})이 보낸이 주소({v['from']})로 발송할 수 없어 초대·비밀번호 재설정 메일이 거부됩니다. "
                f"관리 › 인프라 › 메일 발송에서 보낸이 주소를 발송 계정과 같게 변경하거나, .env 에 MAIL_SYSTEM_LOGINS={v['logins']} 를 "
                "추가하고 메일 서버 컨테이너를 재생성하십시오. 보낸이 주소가 발송 계정의 별칭이면 조치하지 않아도 됩니다.")
    if item["key"] == "mail_sender_directory":
        return ("시스템 메일이 거부될 수 있습니다",
                f"발송 계정({v['login']})이 보낸이 주소({v['from']})로 발송할 수 없어 초대·비밀번호 재설정 메일이 거부됩니다. "
                "관리 › 인프라 › 메일 발송에서 보낸이를 발송 계정의 주소나 개인 사서함이 아닌 이 서버 도메인의 주소로 변경하십시오.")
    if item["key"] == "mail_directory_mismatch":
        return ("메일 디렉터리 방식이 일치하지 않습니다",
                f"backend 는 {v['backend']}, 메일 서버는 {v['mailserver']} 방식으로 동작하고 있어 새 사용자의 메일이 거부될 수 있습니다. "
                ".env 의 MAIL_DIRECTORY_MODE 를 확인하고 backend 와 메일 서버 컨테이너를 함께 재생성하십시오.")
    if item["key"] == "mail_directory_not_ready":
        return ("메일 계정을 가져오지 않았습니다",
                "메일 디렉터리 방식으로 변경했으나 계정 파일을 가져오지 않아 수신 메일이 보류되고 메일에 로그인할 수 없습니다. "
                "docker exec ws-backend python -m app.cli mail-directory import 로 내용을 확인하고 --apply 로 적용하십시오.")
    if item["key"] == "mail_accounts_missing":
        return (f"메일 서버에 계정이 없는 사용자가 {v['count']}명 있습니다",
                f"다음 주소로 오는 메일이 거부됩니다: {v['addresses']}. docker exec -it ws-mailserver setup email add <주소> 로 "
                "등록하십시오. 비밀번호는 사용하지 않으므로 임의의 값을 입력합니다.")
    if item["key"] == "mail_accounts_deleted":
        return (f"삭제된 사용자의 메일 계정이 {v['count']}개 남아 있습니다",
                f"이전 비밀번호로 메일에 로그인하고 발송할 수 있습니다: {v['addresses']}. docker exec ws-backend python -m app.cli "
                "mail-directory reserve <주소> 로 로그인을 차단하십시오(수신과 저장된 메일은 유지됩니다). 공용 사서함으로 사용하고 있으면 조치하지 않아도 됩니다.")
    if item["key"] == "gitea_token_scopes":
        return ("Git 관리 토큰의 범위가 부족합니다",
                f"GITEA_TOKEN 에 {v['scopes']} 범위가 없어 모든 사용자의 Git 화면이 공개 저장소 읽기 전용이 됩니다. Gitea 사이트 관리자 "
                "계정으로 read:user, read:admin, write:admin, write:repository, write:issue 범위의 토큰을 다시 발급하여 교체하십시오.")
    return item["key"], ""


async def notify_once(db: AsyncSession, version: str) -> int:
    """버전마다 한 번 — 해당 항목을 관리자에게 알린다. 반환값: 알린 항목 수."""
    from sqlalchemy import select

    from app.admin.settings import get_setting, set_setting
    from app.db.models import User
    from app.notifications.service import create_notification

    if await get_setting(db, NOTIFIED_KEY) == version:
        return 0
    items = await collect(db)
    if items:
        admins = (await db.execute(
            select(User.id).where(User.is_admin == True, User.is_active == True)  # noqa: E712
        )).scalars().all()
        links = {"mail_sender_login": "/admin/mail", "mail_sender_directory": "/admin/mail", "mail_directory_mismatch": "/admin/mail",
                 "mail_directory_not_ready": "/admin/mail", "mail_accounts_missing": "/admin/users",
                 "mail_accounts_deleted": "/admin/users", "gitea_token_scopes": "/admin/users"}
        for item in items:
            title, body = describe(item)
            logger.warning("[advisories] %s — %s", title, body)
            for user_id in admins:
                await create_notification(db, user_id, "system", title, body=body, link=links.get(item["key"], "/admin"))
    await set_setting(db, NOTIFIED_KEY, version)
    return len(items)
