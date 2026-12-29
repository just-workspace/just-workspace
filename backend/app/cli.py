"""CLI utilities for just-workspace.

Usage:
    python -m app.cli gen-secrets                       # 비밀값 전부를 KEY=value 로 출력
    python -m app.cli gen-secrets --format json
    python -m app.cli gen-secrets --only SECRET_KEY DB_PASSWORD
    python -m app.cli gen-secrets --merge .env          # .env 의 빈 비밀값만 채운 내용을 출력
    python -m app.cli gen-secrets --merge .env --in-place   # 파일에 직접 기록
    python -m app.cli check-secrets                     # 기동 검사와 동일한 판정(문제 발견 시 종료 코드 1)
    python -m app.cli seed-admin --username admin       # 관리자 계정 생성(비밀번호는 프롬프트로 입력)
    python -m app.cli reset-admin admin [--disable-2fa] # 관리자 임시 비밀번호 발급(1회만 출력)
    python -m app.cli auth-rescue                       # 로그인 보안 설정 표시. --local-login-on(비밀번호 로그인 차단 해제)·--idp-off·--duo-off·--stepup-off·--require-2fa-off·--unlock <아이디>
    python -m app.cli link-ldap kim --dn "CN=..."       # 기존 계정에 LDAP 항목(DN) 지정(로컬 계정 전환·DN 변경)
    python -m app.cli gitea-links                       # 사용자별 Git(Gitea) 계정 연결 상태(연결되지 않은 같은 이름의 계정 표시)
    python -m app.cli link-gitea kim --login kim-dev    # 기존 계정에 Gitea 계정 지정(--unlink: 해제)
    python -m app.cli oauth-clients [--delete <ID>]     # 동적 등록(DCR)된 OAuth 클라이언트 목록·삭제
    python -m app.cli revoke-oidc-keys --yes            # OIDC 서명 키 즉시 폐기(유출 대응) 후 새 키 생성
    python -m app.cli check-config                      # 업데이트 후 조치가 필요한 구성(메일 발신 계정·Git 토큰 범위) 확인
    python -m app.cli mail-directory status|import|…    # 내장 메일서버의 사용자·주소와 방식 전환(app/mail/cli.py)
    python -m app.cli setup-token                       # 최초 관리자 생성용 설정 토큰 재발급(관리자가 없는 경우에만)
    python -m app.cli configure < settings.json         # DB 에 저장되는 설정 입력(설치 관리자용, 표준 입력 JSON)
    python -m app.cli migrate                           # DB 스키마 변경 단계 적용(실패 시 종료 코드 1)
    python -m app.cli migrate --check                   # 적용 대상이 있으면 종료 코드 1 과 목록 출력
    python -m app.cli migrate --status [--json]         # 현재 버전·대기 단계·기록
    python -m app.cli schema-version                    # 이 코드가 요구하는 스키마 버전(숫자만)
    python -m app.cli backup create|list|inspect|verify …  # 백업(app/backup/cli.py)
    python -m app.cli restore <백업>                    # 복원 — backend 외부에서 실행(scripts/restore.sh)

gen-secrets · check-secrets · schema-version 은 DB 없이 동작한다(설치 관리자가 컨테이너 기동 전에 호출한다).
스키마 버전과 변경 단계는 docs/data-safety.md 참고.
"""

import argparse
import asyncio
import json
import os
import re
import secrets
import sys
from datetime import datetime, timezone


def _log(message: str) -> None:
    print(message, flush=True)


async def seed_admin(
    username: str,
    password: str,
    display_name: str | None = None,
    *,
    only_if_empty: bool = False,
    promote: bool = False,
) -> str:
    """관리자 계정을 생성한다. 반환값: created | exists | skipped | conflict | promoted.

    - only_if_empty(기동 시 자동 시드): 사용자가 1명이라도 있으면 no-op.
      기동마다 계정을 변경하지 않으며, 이후 동일 이름으로 가입한 일반 계정이 관리자가 되는 일도 없다.
    - 동일 이름의 계정이 이미 있으면 **승격하지 않는다** — 경고만 기록한다. 운영자가 서버에서
      `seed-admin --promote` 로 명시한 경우에만 승격한다(비밀번호는 변경하지 않는다).
    """
    from sqlalchemy import func, select

    from app.admin import audit
    from app.auth import security_policy
    from app.auth.password import hash_password
    from app.db.models import Base, User
    from app.db.session import async_session, engine

    # Ensure tables exist
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    domain = os.environ.get("DOMAIN", "localhost")
    email = f"{username}@{domain}"

    async with async_session() as session:
        if only_if_empty:
            total = (await session.execute(select(func.count()).select_from(User))).scalar_one()
            if total:
                existing = (await session.execute(
                    select(User).where(User.username == username)
                )).scalar_one_or_none()
                if existing is not None and not existing.is_admin:
                    _log(f"[SEED] 경고: '{username}' 계정이 이미 있지만 관리자가 아닙니다 — 승격하지 않습니다. "
                         "관리 화면에서 직접 권한을 주거나 python -m app.cli seed-admin --promote 를 사용하십시오")
                    return "conflict"
                _log("[SEED] 이미 사용자가 있어 관리자 시드를 건너뜁니다 "
                     "(.env 의 ADMIN_USERNAME / ADMIN_PASSWORD 는 삭제해도 됩니다)")
                return "skipped"

        source = "startup" if only_if_empty else "cli"
        new_install = await security_policy.is_new_install(session)
        user = (await session.execute(
            select(User).where(User.username == username)
        )).scalar_one_or_none()

        if user:
            if user.is_admin:
                _log(f"[SEED] Admin '{username}' already exists — skipped")
                return "exists"
            if not promote:
                _log(f"[SEED] 경고: '{username}' 계정이 이미 있지만 관리자가 아닙니다 — 승격하지 않습니다 "
                     "(승격하려면 --promote)")
                return "conflict"
            user.is_admin = True
            audit.stage_action(session, None, "user.set_role", "user", user.id,
                               {"username": username, "is_admin": True, "source": source})
            if new_install:
                await security_policy.seed_install_defaults(session)
            await _drop_setup_token(session)
            await session.commit()
            security_policy.invalidate_cache()
            _log(f"[SEED] User '{username}' promoted to admin")
            return "promoted"

        user = User(
            username=username,
            password_hash=hash_password(password),
            display_name=display_name or username,
            email=email,
            is_admin=True,
            is_active=True,
            email_verified=True,
        )
        session.add(user)
        await session.flush()
        audit.stage_action(session, None, "user.create", "user", user.id,
                           {"username": username, "source": source, "is_admin": True})
        # 사서함 주소. 첫 관리자의 이름은 admin 등 예약된 이름일 수 있다. 계정 파일은 설치 관리자가 작성하므로 등록하지 않는다
        from app.admin.settings import builtin_mailserver_enabled
        from app.mail.directory import assign_mailbox
        if await builtin_mailserver_enabled(session):
            await assign_mailbox(session, user, allow_system=True, legacy=False)
        if new_install:
            await security_policy.seed_install_defaults(session)      # 연속 실패 잠금, 관리자 2단계 필수
        await _drop_setup_token(session)
        await session.commit()
        security_policy.invalidate_cache()
        _log(f"[SEED] Admin '{username}' created ({email})")
        return "created"


async def _drop_setup_token(session) -> None:
    """관리자가 생성되었으므로 웹의 최초 관리자 생성용 설정 토큰을 삭제한다(동일 트랜잭션)."""
    from app.setup import token as setup_token

    await setup_token.revoke(session)


class SetupTokenRefused(Exception):
    """setup-token 거부 사유."""


async def issue_setup_token() -> str:
    """최초 관리자 생성용 설정 토큰을 신규 발급한다(이전 토큰은 무효화된다). 해시만 저장한다.

    관리자가 이미 있거나 설치 관리자가 구성한 설치이면 거부한다(`SetupTokenRefused`).
    """
    from app.db.session import async_session
    from app.setup import token as setup_token

    if setup_token.installer_managed():
        raise SetupTokenRefused("설치 관리자가 구성한 서버입니다 — 웹의 첫 관리자 만들기는 닫혀 있습니다. "
                                "관리자는 seed-admin 으로 만듭니다")
    async with async_session() as session:
        if await setup_token.has_admin(session):
            await setup_token.revoke(session)
            await session.commit()
            raise SetupTokenRefused("이미 관리자가 있습니다 — 설정 토큰은 필요 없습니다")
        return await setup_token.issue(session)


class ResetRefused(Exception):
    """reset-admin 거부 사유."""


def generate_temp_password() -> str:
    """임시 비밀번호 — URL-safe 24자(144비트). 화면에 1회만 표시한다."""
    return secrets.token_urlsafe(18)


async def reset_admin(username: str, *, disable_2fa: bool = False) -> str:
    """관리자 계정에 새 임시 비밀번호를 설정하고 그 값을 반환한다(해시만 저장).

    - 관리자가 아닌 계정·존재하지 않는 계정은 거부한다(`ResetRefused`).
    - 열린 세션·앱 토큰을 모두 무효화한다(비밀번호 분실이 아니라 탈취된 경우일 수 있다).
    - disable_2fa: 2단계 인증과 복구 코드를 삭제한다(OTP 앱까지 분실한 경우). Duo 필수 정책은 서버 전체의 설정이므로
      변경하지 않는다 — Duo 에 연결할 수 없으면 auth-rescue --duo-off 를 사용한다.
    """
    from sqlalchemy import select

    from app.auth import two_factor
    from app.auth.external_idp import local_password_state
    from app.auth.oauth_store import revoke_user_refresh_tokens
    from app.auth.password import hash_password
    from app.db.models import User
    from app.db.session import async_session

    async with async_session() as session:
        user = (await session.execute(
            select(User).where(User.username == username)
        )).scalar_one_or_none()
        if user is None:
            raise ResetRefused(f"'{username}' 계정이 없습니다")
        if not user.is_admin:
            raise ResetRefused(f"'{username}' 은(는) 관리자 계정이 아닙니다 — 일반 계정은 관리 화면에서 재설정하십시오")
        if user.totp_secret and not disable_2fa:
            _log("[RESET] 이 계정은 2단계 인증이 활성화되어 있습니다 — OTP 앱도 없으면 --disable-2fa 를 추가하여 다시 실행하십시오")

        password = generate_temp_password()
        user.password_hash = hash_password(password)
        user.password_changed_at = datetime.now(timezone.utc)
        user.password_reset_token = None
        if not user.is_active:
            _log("[RESET] 참고: 이 계정은 비활성 상태입니다 — 비밀번호만 변경했고 활성화하지는 않았습니다")
        if disable_2fa and (user.totp_secret or user.mfa_method):
            user.totp_secret = None
            user.mfa_method = None
            two_factor.clear_codes(user)
            _log("[RESET] 2단계 인증을 해제했습니다 — 로그인한 후 다시 등록하십시오")
        user.token_version = (user.token_version or 0) + 1
        await revoke_user_refresh_tokens(session, user.id)
        from app.auth.me_security import revoke_user_app_credentials
        await revoke_user_app_credentials(session, user.id)      # 앱 비밀번호(메일·DAV)·MCP 개인 토큰
        await session.commit()
        user_id, source = user.id, (user.auth_source or "local")
        blocked = await local_password_state(session, user) == "blocked"

    # 세션 레지스트리·로그인 잠금은 Redis 에 있음 — 접속 실패 시에도 token_version 으로 이미 무효화됨
    try:
        from app.auth import security_policy
        from app.auth import sessions as sess_mod

        await sess_mod.revoke_user_sessions(user_id)
        await security_policy.clear_failures(username)
        await security_policy.clear_2fa_failures(user_id)
    except Exception as e:  # noqa: BLE001
        _log(f"[RESET] 세션 레지스트리 정리는 건너뜀({type(e).__name__}) — 기존 세션은 이미 무효입니다")

    if source != "local":
        _log(f"[RESET] 참고: 이 계정은 외부 인증({source}) 계정입니다 — 디렉터리 또는 외부 IdP 가 활성화되어 있는 동안은 "
             "로컬 비밀번호로 로그인할 수 없습니다(외부 IdP 해제: auth-rescue --idp-off)")
    elif blocked:
        _log("[RESET] 참고: 비밀번호 로그인이 차단되어 있어 이 비밀번호로 로그인할 수 없습니다 — 외부 IdP 를 사용할 수 없으면 "
             "auth-rescue --local-login-on 을 실행하십시오")
    return password


async def auth_rescue(*, local_login_on: bool = False, idp_off: bool = False, duo_off: bool = False,
                      stepup_off: bool = False, require_2fa_off: bool = False, unlock: str | None = None) -> list[str]:
    """웹에 로그인할 수 없을 때의 구제 — 비밀번호 로그인 차단 해제, 외부 IdP·Duo·재인증·2단계 필수 해제, 연속 실패의 잠금 해제.

    반환값: 표시할 문장.

    인자가 없으면 현재 설정만 표시한다. 다른 워커는 정책을 최대 30초 동안 캐시한다. IdP·Duo 의 설정값과 계정 연결은 삭제하지 않는다.
    """
    from sqlalchemy import select

    from app.admin import audit
    from app.auth import duo, external_idp, security_policy, stepup
    from app.db.models import User
    from app.db.session import async_session
    from app.setup import config_store

    out: list[str] = []
    async with async_session() as session:
        if local_login_on:
            n = await external_idp.allow_local_password(session)
            audit.stage_action(session, None, "settings.local_login.update", "settings", "local_login",
                               {"disabled": False, "idp_blocks_removed": n, "source": "cli"})
            out.append("비밀번호 로그인의 차단을 해제했습니다(외부 IdP 별 차단 포함). 비밀번호를 모르는 관리자 계정은 reset-admin 으로 "
                       "임시 비밀번호를 발급하십시오")
        if idp_off:
            names = await external_idp.disable_all(session)
            audit.stage_action(session, None, "settings.idp.update", "settings", "idp", {"disabled": names, "source": "cli"})
            out.append(f"외부 IdP 를 껐습니다: {', '.join(names) or '사용 중인 IdP 없음'}. 외부 IdP 가 만든 관리자 계정도 reset-admin 으로 발급한 "
                       "임시 비밀번호로 로그인할 수 있습니다")
        if duo_off:
            await duo.set_config(session, {"enabled": False})
            audit.stage_action(session, None, "settings.duo.update", "settings", "duo", {"enabled": False, "source": "cli"})
            out.append("Duo 2단계 인증을 껐습니다. OTP 앱이 없는 사용자는 비밀번호만으로 로그인합니다(2단계 필수 정책 대상은 등록 화면으로 이동)")
        if stepup_off:
            await stepup.set_policy(session, enabled=False)
            audit.stage_action(session, None, "settings.security_policy.update", "settings", "security_policy",
                               {"stepup_enabled": False, "source": "cli"})
            out.append("재인증을 껐습니다")
        if require_2fa_off:
            await security_policy.set_policy(session, require_2fa="off")
            audit.stage_action(session, None, "settings.security_policy.update", "settings", "security_policy",
                               {"require_2fa": "off", "source": "cli"})
            out.append("2단계 인증 필수를 해제했습니다. OTP 앱을 등록한 계정은 계속 코드를 입력합니다(OTP 앱이 없으면 reset-admin --disable-2fa)")
        if unlock:
            user = (await session.execute(select(User).where(User.username == unlock))).scalar_one_or_none()
            if user is None:
                raise ResetRefused(f"'{unlock}' 계정이 없습니다")
            await security_policy.clear_failures(user.username)
            await security_policy.clear_2fa_failures(user.id)
            audit.stage_action(session, None, "auth.unlock.workspace", "user", user.id,
                               {"username": user.username, "source": "cli"})
            out.append(f"'{unlock}' 의 로그인·2단계 인증 잠금을 해제했습니다")
        await session.commit()
        cfg, pol = await duo.get_config(session), await stepup.get_policy(session)
        usable = await duo.usable_break_glass(session, cfg)
        blocked = await config_store.get_bool(session, external_idp.LOCAL_LOGIN_KEY)
        idps = [p for p in await external_idp.list_providers(session) if p["enabled"]]
        required = (await security_policy.get_policy(session))["require_2fa"]
    out.append(f"2단계 인증 필수: { {'off': '사용 안 함', 'admins': '관리자', 'all': '모든 사용자'}[required]}")
    out.append(f"비밀번호 로그인: {'차단' if blocked else '허용'}, 외부 IdP: "
               + (", ".join(p["name"] + ("(연결된 사용자의 비밀번호 로그인 차단)" if p["block_local_password"] else "") for p in idps) or "없음"))
    out.append(f"Duo: {'켜짐' if duo.config_complete(cfg) else '꺼짐'} (방식 {cfg['mode']}, 연결 실패 시 {cfg['failmode']}, "
               f"비상 계정과 공용)")
    out.append(f"사용할 수 있는 비상 계정: {', '.join(usable) or '없음'}")
    out.append(f"재인증: {'켜짐' if pol['enabled'] else '꺼짐'} ({pol['window_minutes']}분, 관리 API {'포함' if pol['admin'] else '제외'})")
    return out


class LinkRefused(Exception):
    """link-ldap 거부 사유."""


async def link_ldap(username: str, dn: str) -> str:
    """기존 계정에 LDAP 항목의 DN 을 지정한다. 반환값: 계정의 현재 인증 소스(local | ldap).

    로그인 시 사용자명만 같은 로컬 계정은 LDAP 계정으로 전환하지 않는다(app/auth/router._ldap_link_verdict).
    같은 사람임을 관리자가 확인한 계정에 한하여 이 명령으로 DN 을 지정하면 다음 LDAP 로그인에서 연결된다.
    로컬 비밀번호·세션·앱 비밀번호는 변경하지 않는다.
    """
    from sqlalchemy import select

    from app.admin import audit
    from app.auth.ldap_client import dn_key, same_dn
    from app.db.models import User
    from app.db.session import async_session

    dn = (dn or "").strip()
    key = dn_key(dn)
    if not key or not isinstance(key[0], tuple) or len(dn) > 255:
        raise LinkRefused("DN 형식이 올바르지 않습니다(예: CN=Kim,OU=Staff,DC=example,DC=com, 255자 이하)")
    async with async_session() as session:
        user = (await session.execute(select(User).where(User.username == username))).scalar_one_or_none()
        if user is None:
            raise LinkRefused(f"'{username}' 계정이 없습니다")
        others = (await session.execute(
            select(User).where(User.id != user.id, User.external_id.is_not(None))
        )).scalars().all()
        taken = next((u.username for u in others if same_dn(u.external_id, dn)), None)
        if taken:
            raise LinkRefused(f"이 DN 은 이미 '{taken}' 계정에 연결되어 있습니다")
        previous, user.external_id = user.external_id, dn
        audit.stage_action(session, None, "auth.ldap.link_assign", "user", user.id,
                           {"username": username, "dn": dn, "previous_dn": previous, "source": "cli"})
        await session.commit()
        return user.auth_source or "local"


async def gitea_links() -> list[dict]:
    """활성 사용자별 Gitea 계정 연결 상태.

    연결은 사용자명이 아니라 명시 연결(users.gitea_login)·OIDC 자동 가입 계정으로만 판정한다(app/git/identity.py).
    연결이 없는 사용자에 대해서는 이름이 같은 Gitea 계정이 있는지를 함께 반환한다 — 같은 사람인지는 관리자가 확인한다.
    """
    from sqlalchemy import select

    from app.config import get_settings
    from app.db.models import User
    from app.db.session import async_session
    from app.git import gitea, identity

    if not get_settings().gitea_token:
        raise LinkRefused("Gitea 연동(GITEA_TOKEN)이 설정되지 않았습니다")
    missing = await gitea.missing_admin_scopes(force=True)
    if missing is None:
        raise LinkRefused("Git 서버에 연결하지 못했습니다")
    if missing:
        raise LinkRefused(gitea.scope_warning(missing))
    async with async_session() as session:
        users = (await session.execute(
            select(User).where(User.is_active.is_(True)).order_by(User.username)
        )).scalars().all()
    out = []
    for u in users:
        login, via = await identity.lookup(u)
        same = None
        if login is None and identity.LOGIN_RE.match(u.username) and u.username not in (".", ".."):
            same = await gitea.admin_get_user(u.username)
        out.append({"username": u.username, "login": login, "via": via, "assigned": u.gitea_login,
                    "same_name": (same or {}).get("login"), "same_name_admin": bool((same or {}).get("is_admin"))})
    return out


async def link_gitea(username: str, login: str | None) -> tuple[str | None, str | None]:
    """기존 계정에 Gitea 계정을 지정하거나 해제한다. 반환값: (이전 값, 새 값). 관리 화면과 같은 검증을 적용한다."""
    from fastapi import HTTPException
    from sqlalchemy import select

    from app.admin import audit
    from app.db.models import User
    from app.db.session import async_session
    from app.git.admin_router import assign_link

    async with async_session() as session:
        user = (await session.execute(select(User).where(User.username == username))).scalar_one_or_none()
        if user is None:
            raise LinkRefused(f"'{username}' 계정이 없습니다")
        try:
            old, new = await assign_link(session, user, login)
        except HTTPException as e:
            raise LinkRefused(str(e.detail)) from None
        audit.stage_action(session, None, "user.gitea_link", "user", user.id,
                           {"username": username, "from": old, "to": new, "source": "cli"})
        await session.commit()
        return old, new


async def oauth_dynamic_clients() -> list[dict]:
    """동적 등록(RFC 7591)된 OAuth 클라이언트 — 등록 순."""
    from sqlalchemy import select

    from app.db.models import OAuthDynamicClient
    from app.db.session import async_session

    async with async_session() as session:
        rows = (await session.execute(select(OAuthDynamicClient).order_by(OAuthDynamicClient.created_at))).scalars().all()
    return [{"client_id": r.client_id, "name": r.client_name, "created_at": str(r.created_at or ""),
             "last_used_at": str(r.last_used_at or "")} for r in rows]


async def delete_oauth_dynamic_client(client_id: str) -> bool:
    """동적 등록 클라이언트를 삭제한다 — 동의 기록을 삭제하고 리프레시 토큰을 폐기한다. 없으면 False."""
    from app.admin import audit
    from app.auth.oauth_provider import delete_dynamic_client
    from app.db.session import async_session

    async with async_session() as session:
        if not await delete_dynamic_client(session, client_id):
            return False
        audit.stage_action(session, None, "oauth.client.delete_dynamic", "oauth_client", None,
                           {"client_id": client_id, "source": "cli"})
        await session.commit()
        return True


async def revoke_oidc_keys() -> str:
    """OIDC 서명 키를 모두 폐기하고 새 키를 생성한다. 반환값: 새 kid."""
    from app.admin import audit
    from app.auth import jwks
    from app.db.session import async_session

    async with async_session() as session:
        key = await jwks.revoke_all_now(session)
        await audit.log_action(session, None, "oauth.signing_key.revoke_all", "oidc_key", None,
                               {"new_kid": key.kid, "source": "cli"})
        return key.kid


# ─── 하위 명령 ───


def _cmd_gen_secrets(args) -> int:
    from app import security_defaults as sd

    only = args.only or None
    try:
        if args.merge:
            with open(args.merge, encoding="utf-8", newline="") as f:
                text = f.read()
            merged, filled = sd.merge_env(text, only)
            if args.in_place:
                with open(args.merge, "w", encoding="utf-8", newline="") as f:
                    f.write(merged)
                # 값은 출력하지 않음 — 이름만 출력
                print(f"{args.merge}: {len(filled)}개 채움" + (f" ({', '.join(filled)})" if filled else ""),
                      file=sys.stderr)
            elif args.format == "json":
                print(json.dumps({"filled": filled, "env": merged}, ensure_ascii=False))
            else:
                sys.stdout.write(merged)
            return 0
        if args.in_place:
            print("ERROR: --in-place 는 --merge <파일> 과 함께 사용합니다", file=sys.stderr)
            return 2
        values = sd.generate(only)
    except KeyError as e:
        print(f"ERROR: 알 수 없는 비밀값 이름: {e.args[0]}\n사용할 수 있는 이름: {', '.join(sd.names())}", file=sys.stderr)
        return 2
    except OSError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    if args.format == "json":
        print(json.dumps(values, indent=2))
    else:
        for key, value in values.items():
            print(f"{key}={value}")
    return 0


def _cmd_check_secrets(args) -> int:
    from app import security_defaults as sd

    try:
        sd.enforce(emit=lambda line: print(line, file=sys.stderr, flush=True))
    except sd.InsecureDefaults:
        return 1
    return 0


def _cmd_seed_admin(args) -> int:
    username = args.username or os.environ.get("ADMIN_USERNAME", "")
    password = args.password or os.environ.get("ADMIN_PASSWORD", "")
    if not username:
        print("ERROR: --username 이 필요합니다(또는 ADMIN_USERNAME)", file=sys.stderr)
        return 1
    if not password and not args.promote:
        if sys.stdin.isatty():
            import getpass
            password = getpass.getpass("관리자 비밀번호: ")
            if password != getpass.getpass("한 번 더: "):
                print("ERROR: 두 입력이 다릅니다", file=sys.stderr)
                return 1
        if not password:
            print("ERROR: --password 가 필요합니다(또는 ADMIN_PASSWORD, 터미널이면 물어봅니다)", file=sys.stderr)
            return 1
    result = asyncio.run(seed_admin(username, password, args.display_name, promote=args.promote))
    return 1 if result == "conflict" else 0


def _cmd_reset_admin(args) -> int:
    try:
        password = asyncio.run(reset_admin(args.username, disable_2fa=args.disable_2fa))
    except ResetRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"[RESET] '{args.username}' 의 임시 비밀번호(지금 한 번만 표시됩니다 — 로그인한 후 바로 변경하십시오):")
    print(password)
    return 0


def _cmd_auth_rescue(args) -> int:
    try:
        lines = asyncio.run(auth_rescue(local_login_on=args.local_login_on, idp_off=args.idp_off, duo_off=args.duo_off,
                                        stepup_off=args.stepup_off, require_2fa_off=args.require_2fa_off, unlock=args.unlock))
    except ResetRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    for line in lines:
        print(f"[AUTH] {line}")
    return 0


def _cmd_link_ldap(args) -> int:
    try:
        source = asyncio.run(link_ldap(args.username, args.dn))
    except LinkRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"'{args.username}' 계정에 DN 을 지정했습니다"
          + (" — 다음 LDAP 로그인에서 LDAP 계정으로 전환됩니다" if source == "local" else ""))
    print("계정을 다른 사람이 쓰고 있었을 가능성이 있으면 관리 › 사람·권한 › 사용자에서 강제 로그아웃하십시오(앱 비밀번호도 폐기됩니다)")
    return 0


def _cmd_gitea_links(args) -> int:
    try:
        rows = asyncio.run(gitea_links())
    except LinkRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    if args.json:
        print(json.dumps(rows, ensure_ascii=False))
        return 0
    via = {"explicit": "관리자 지정", "oidc": "SSO 자동 가입 계정"}
    for r in rows:
        if r["login"]:
            print(f"{r['username']}: {r['login']} ({via.get(r['via'], r['via'])})")
        elif r["assigned"]:
            print(f"{r['username']}: 연결 없음 — 지정된 Gitea 계정 '{r['assigned']}' 이(가) 없거나 로그인 금지 상태")
        elif r["same_name"]:
            print(f"{r['username']}: 연결 없음 — 이름이 같은 Gitea 계정 '{r['same_name']}' 있음"
                  + (" [Gitea 사이트 관리자]" if r["same_name_admin"] else ""))
        else:
            print(f"{r['username']}: 연결 없음")
    print("같은 사람의 계정임을 확인한 후 link-gitea <아이디> --login <Gitea 계정> 으로 지정하십시오", file=sys.stderr)
    return 0


def _cmd_link_gitea(args) -> int:
    try:
        old, new = asyncio.run(link_gitea(args.username, None if args.unlink else args.login))
    except LinkRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print(f"'{args.username}' 계정의 Gitea 연결: {old or '(없음)'} → {new or '(없음)'} — 최대 60초 후 반영됩니다")
    return 0


def _cmd_oauth_clients(args) -> int:
    if args.delete:
        if not asyncio.run(delete_oauth_dynamic_client(args.delete)):
            print("ERROR: 등록된 클라이언트가 없습니다", file=sys.stderr)
            return 1
        print(f"삭제했습니다: {args.delete} — 발급된 액세스 토큰은 최대 1시간 후 만료됩니다")
        return 0
    for r in asyncio.run(oauth_dynamic_clients()):
        print(f"{r['client_id']}  {r['name'] or '-'}  등록 {r['created_at'][:19]}  최근 사용 {r['last_used_at'][:19] or '없음'}")
    return 0


def _cmd_revoke_oidc_keys(args) -> int:
    if not args.yes:
        print("ERROR: 발급된 액세스 토큰이 모두 즉시 무효가 됩니다. 실행하려면 --yes 를 지정하십시오", file=sys.stderr)
        return 2
    print(f"서명 키를 폐기했습니다. 새 kid={asyncio.run(revoke_oidc_keys())}")
    return 0


def _cmd_setup_token(args) -> int:
    try:
        token = asyncio.run(issue_setup_token())
    except SetupTokenRefused as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 1
    print("[SETUP] 새 설정 토큰(지금 한 번만 표시됩니다 — 이전 토큰은 더 사용할 수 없습니다). /setup 화면에 입력하십시오:")
    print(token)
    return 0


# 설치 관리자가 입력할 수 있는 설정 키(그 외는 거부)
CONFIGURE_SETTINGS = {
    "smtp.security": ("starttls", "ssl", "none"),
    "git.account_sync": ("on", "off"),
    # 정규식 — 기본 목록에 없는 웹푸시 서비스의 호스트 이름(쉼표·공백 구분, 빈 값은 해제). IP 주소는 발송 시 거부된다
    "push.extra_hosts": re.compile(r"[A-Za-z0-9.\-, ]{0,1000}"),
    # 사용자별 24시간 외부 회의 초대 메일 상한. 0 은 무제한
    "meetings.invite_external_daily_limit": re.compile(r"[0-9]{1,6}"),
}


def _setting_allowed(key: str, value) -> bool:
    rule = CONFIGURE_SETTINGS.get(key)
    if rule is None or not isinstance(value, str):
        return False
    return bool(rule.fullmatch(value)) if isinstance(rule, re.Pattern) else value in rule


async def configure(payload: dict) -> list[str]:
    """DB 에 저장되는 설정을 입력한다(환경변수로는 지정할 수 없는 항목). 반환값: 입력한 항목 이름.

    payload: {"settings": {"smtp.security": "ssl"}, "ai": {"kind", "model", "base_url", "api_key"}}
    값은 표준 입력으로만 수신한다 — API 키가 명령 인자나 환경변수에 남지 않도록 하기 위함이다.
    """
    from app.admin.settings import set_setting
    from app.db.models import Base
    from app.db.session import async_session, engine

    settings = payload.get("settings") or {}
    for key, value in settings.items():
        if not _setting_allowed(key, value):
            raise ValueError(f"입력할 수 없는 설정: {key}")
    ai = payload.get("ai")

    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    done: list[str] = []
    async with async_session() as db:
        for key, value in settings.items():
            await set_setting(db, key, value)
            done.append(key)
        if ai:
            from app.ai.config import set_ai_config

            await set_ai_config(db, kind=ai.get("kind") or "", model=ai.get("model") or "",
                                base_url=ai.get("base_url") or "", api_key=ai.get("api_key") or "")
            done.append("ai")
        await db.commit()
    return done


def _cmd_configure(args) -> int:
    try:
        payload = json.loads(sys.stdin.read() or "{}")
        if not isinstance(payload, dict):
            raise ValueError("JSON 객체가 아닙니다")
        done = asyncio.run(configure(payload))
    except ValueError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        return 2
    print("configured: " + (", ".join(done) if done else "(없음)"))   # 값은 출력하지 않음
    return 0


# ─── 스키마 ───

# migrate 종료 코드
MIGRATE_OK = 0          # 적용 완료 또는 적용 대상 없음
MIGRATE_FAILED = 1      # 단계 실패 / --check 에서 대기 단계 있음
MIGRATE_TOO_NEW = 3     # DB 가 코드보다 최신 — 백업에서 복원 필요
MIGRATE_DRIFT = 4       # 버전은 일치하나 누락된 테이블·컬럼 존재(--repair)


async def _migrate_async(args) -> int:
    from app.db import migrate as mg
    from app.db.session import engine

    err = lambda line: print(line, file=sys.stderr, flush=True)  # noqa: E731
    try:
        if args.status or args.check:
            info = await mg.status(engine)
            if args.json:
                print(json.dumps(info, ensure_ascii=False, indent=2))
            else:
                names = {"empty": "빈 DB", "legacy": "버전 기록 이전의 설치", "versioned": "버전 기록 있음"}
                print(f"코드가 요구하는 스키마 버전: {info['required']}")
                print(f"DB 스키마 버전: {info['current']} ({names[info['state']]})")
                for row in info["applied"]:
                    print(f"  적용됨 {row['version']:>3}  {row['name']}  ({row['applied_at']}, 제품 {row['app_version'] or '?'})")
                    for note in filter(None, row["notes"].splitlines()):
                        print(f"        경고: {note}")
                for row in info["pending"]:
                    print(f"  대기   {row['version']:>3}  {row['name']}")
                if info["missing"]:
                    print("  빠진 테이블·컬럼: " + ", ".join(info["missing"]))
            if info["too_new"]:
                err(f"ERROR: {mg.SchemaTooNew(info['current'], info['required'])}")
                return MIGRATE_TOO_NEW
            if args.check:
                if info["pending"]:
                    return MIGRATE_FAILED
                if info["missing"]:
                    return MIGRATE_DRIFT
            return MIGRATE_OK

        if args.on_start:
            await mg.ensure_schema(engine, verify=True)
            return MIGRATE_OK

        result = await mg.migrate(engine, repair=args.repair)
        if result.applied:
            print(f"[DB] 스키마 {result.from_version} → {result.to_version}: "
                  + ", ".join(f"{v}({n})" for v, n in result.applied))
        else:
            print(f"[DB] 적용할 단계가 없습니다(스키마 {result.to_version})")
        if result.warnings:
            print(f"[DB] 경고 {len(result.warnings)}건 — python -m app.cli migrate --status 로 볼 수 있습니다")
        return MIGRATE_OK
    except mg.SchemaTooNew as e:
        err(f"ERROR: {e}")
        return MIGRATE_TOO_NEW
    except mg.SchemaDrift as e:
        err(f"ERROR: {e}")
        return MIGRATE_DRIFT
    except (mg.MigrationError, mg.SchemaOutdated) as e:
        err(f"ERROR: {e}")
        cause = getattr(e, "cause", None)
        if isinstance(cause, BaseException):
            err(f"  원인: {type(cause).__name__}: {str(cause).strip()[:2000]}")
        return MIGRATE_FAILED
    except Exception as e:  # noqa: BLE001 — DB 접속 불가 등: 원인을 그대로 출력하고 실패로 종료한다
        err(f"ERROR: 스키마 작업 실패 — {type(e).__name__}: {str(e).strip()[:2000]}")
        return MIGRATE_FAILED
    finally:
        await engine.dispose()


def _cmd_migrate(args) -> int:
    return asyncio.run(_migrate_async(args))


def _cmd_schema_version(args) -> int:
    from app.db.schema_version import SCHEMA_VERSION

    if args.fingerprint:
        from app.db.migrate import models_fingerprint

        print(models_fingerprint())
        return 0
    print(SCHEMA_VERSION)
    return 0


def _cmd_verify_audit(args: argparse.Namespace) -> int:
    """감사 기록 해시 체인 검증 — 결과(JSON)를 출력한다. 실행 사실은 감사 기록에 남기지 않는다."""
    from app.admin.audit_chain import snapshot_verify

    out = asyncio.run(snapshot_verify())
    print(json.dumps(out, ensure_ascii=False, indent=2))
    return 0 if out["ok"] else 1


def _cmd_check_config(args: argparse.Namespace) -> int:
    """조치가 필요한 구성을 출력한다. --json 이면 종료 코드는 항상 0 이다(설치 관리자용)."""
    from app import advisories
    from app.db.session import async_session

    async def _go() -> list[dict]:
        async with async_session() as db:
            return await advisories.collect(db)

    items = asyncio.run(_go())
    if args.json:
        print(json.dumps([{**i, "text": " — ".join(advisories.describe(i))} for i in items], ensure_ascii=False))
        return 0
    for item in items:
        title, body = advisories.describe(item)
        print(f"[주의] {title}\n  {body}")
    if not items:
        print("조치가 필요한 항목이 없습니다")
    return 1 if items else 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="app.cli", description="Workspace CLI")
    sub = parser.add_subparsers(dest="command")

    gen = sub.add_parser("gen-secrets", help="비밀값을 안전한 난수로 만든다")
    gen.add_argument("--format", choices=("env", "json"), default="env")
    gen.add_argument("--only", nargs="+", metavar="NAME", help="이 이름들만")
    gen.add_argument("--merge", metavar="FILE", help=".env 파일을 읽어 비어 있는 비밀값만 채운다")
    gen.add_argument("--in-place", action="store_true", help="--merge 결과를 그 파일에 쓴다(기본은 화면 출력)")
    gen.set_defaults(func=_cmd_gen_secrets)

    chk = sub.add_parser("check-secrets", help="기동 검사와 같은 판정(문제가 있으면 종료 코드 1)")
    chk.set_defaults(func=_cmd_check_secrets)

    seed = sub.add_parser("seed-admin", help="관리자 계정을 만든다")
    seed.add_argument("--username", default="", help="관리자 아이디 (기본: $ADMIN_USERNAME)")
    seed.add_argument("--password", default="", help="비밀번호 (기본: $ADMIN_PASSWORD, 없으면 물어본다)")
    seed.add_argument("--display-name", default=None, help="표시 이름 (기본: 아이디)")
    seed.add_argument("--promote", action="store_true",
                      help="같은 이름의 일반 계정이 있으면 관리자로 승격한다(비밀번호는 그대로)")
    seed.set_defaults(func=_cmd_seed_admin)

    reset = sub.add_parser("reset-admin", help="관리자 계정에 임시 비밀번호를 발급한다(한 번만 출력)")
    reset.add_argument("username", help="관리자 아이디")
    reset.add_argument("--disable-2fa", action="store_true", help="2단계 인증·복구 코드도 해제한다")
    reset.set_defaults(func=_cmd_reset_admin)

    ar = sub.add_parser("auth-rescue", help="로그인 보안 설정을 표시하고, 웹에 로그인할 수 없을 때 해제한다")
    ar.add_argument("--local-login-on", action="store_true", help="비밀번호 로그인의 차단을 해제한다(외부 IdP 별 차단 포함)")
    ar.add_argument("--idp-off", action="store_true", help="외부 IdP 를 모두 끄고 비밀번호 로그인의 차단을 해제한다(설정값과 계정 연결은 유지)")
    ar.add_argument("--duo-off", action="store_true", help="Duo 2단계 인증을 끈다(설정값과 등록 정보는 유지)")
    ar.add_argument("--stepup-off", action="store_true", help="재인증을 끈다")
    ar.add_argument("--require-2fa-off", action="store_true", help="2단계 인증 필수 정책을 해제한다(계정에 등록한 OTP 앱은 유지)")
    ar.add_argument("--unlock", metavar="아이디", help="로그인·2단계 인증의 연속 실패 잠금을 해제한다")
    ar.set_defaults(func=_cmd_auth_rescue)

    link = sub.add_parser("link-ldap", help="기존 계정에 LDAP 항목(DN)을 지정한다(로컬 계정 전환·DN 변경)")
    link.add_argument("username", help="워크스페이스 아이디")
    link.add_argument("--dn", required=True, help="디렉터리 항목의 DN")
    link.set_defaults(func=_cmd_link_ldap)

    gl = sub.add_parser("gitea-links", help="사용자별 Gitea 계정 연결 상태를 표시한다(변경하지 않음)")
    gl.add_argument("--json", action="store_true", help="JSON 으로 출력")
    gl.set_defaults(func=_cmd_gitea_links)

    lg = sub.add_parser("link-gitea", help="기존 계정에 Gitea 계정을 지정하거나 해제한다")
    lg.add_argument("username", help="워크스페이스 아이디")
    which = lg.add_mutually_exclusive_group(required=True)
    which.add_argument("--login", help="Gitea 계정 이름")
    which.add_argument("--unlink", action="store_true", help="명시 연결 해제")
    lg.set_defaults(func=_cmd_link_gitea)

    oc = sub.add_parser("oauth-clients", help="동적 등록(DCR)된 OAuth 클라이언트를 표시하거나 삭제한다")
    oc.add_argument("--delete", metavar="CLIENT_ID", help="삭제할 클라이언트 ID")
    oc.set_defaults(func=_cmd_oauth_clients)

    rk = sub.add_parser("revoke-oidc-keys", help="OIDC 서명 키를 즉시 폐기하고 새 키를 만든다(유출 대응)")
    rk.add_argument("--yes", action="store_true", help="실행 확인")
    rk.set_defaults(func=_cmd_revoke_oidc_keys)

    va = sub.add_parser("verify-audit", help="감사 기록의 해시 체인을 검증한다(문제가 있으면 종료 코드 1)")
    va.set_defaults(func=_cmd_verify_audit)

    cc = sub.add_parser("check-config", help="업데이트 후 조치가 필요한 구성을 확인한다(있으면 종료 코드 1, 변경하지 않음)")
    cc.add_argument("--json", action="store_true", help="JSON 목록으로 출력한다(종료 코드 0)")
    cc.set_defaults(func=_cmd_check_config)

    st = sub.add_parser("setup-token", help="첫 관리자 만들기용 설정 토큰을 다시 발급한다(관리자가 없을 때만)")
    st.set_defaults(func=_cmd_setup_token)

    conf = sub.add_parser("configure", help="DB 에 저장되는 설정을 표준 입력(JSON)으로 입력한다 — 설치 관리자용")
    conf.set_defaults(func=_cmd_configure)

    mig = sub.add_parser("migrate", help="DB 스키마 변경 단계를 적용한다(실패하면 종료 코드 1)")
    mode = mig.add_mutually_exclusive_group()
    mode.add_argument("--check", action="store_true", help="적용하지 않고, 적용할 것이 있으면 종료 코드 1")
    mode.add_argument("--status", action="store_true", help="현재 버전·대기 단계·기록을 표시한다")
    mode.add_argument("--repair", action="store_true",
                      help="기준선 보정(빠진 테이블·컬럼·인덱스 채우기)을 다시 돌린 뒤 대기 단계를 적용한다")
    mode.add_argument("--on-start", action="store_true",
                      help="컨테이너 기동용 — JW_MIGRATE_ON_START 를 따르고, 끝나면 모델과 DB 를 대조한다")
    mig.add_argument("--json", action="store_true", help="--status/--check 결과를 JSON 으로")
    mig.set_defaults(func=_cmd_migrate)

    sv = sub.add_parser("schema-version", help="이 코드가 요구하는 DB 스키마 버전(숫자만, DB 없이)")
    sv.add_argument("--fingerprint", action="store_true", help="버전 대신 모델 지문을 출력(개발용)")
    sv.set_defaults(func=_cmd_schema_version)

    # backup · restore — app/backup/cli.py
    from app.backup.cli import add_parsers as add_backup_parsers

    add_backup_parsers(sub)

    # mail-directory — app/mail/cli.py
    from app.mail.cli import add_parsers as add_mail_parsers

    add_mail_parsers(sub)
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if not getattr(args, "func", None):
        parser.print_help()
        return 1
    return args.func(args)


if __name__ == "__main__":
    sys.exit(main())
