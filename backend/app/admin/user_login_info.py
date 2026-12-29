"""관리 › 사람·권한 › 사용자 표의 "로그인 방식"·"2단계 인증" 열.

- login_methods: [{kind: local|ldap|idp, name?, disabled?}]. 계정의 출처(auth_source)가 첫 항목이며 연결된 외부 IdP 를 덧붙인다.
  비밀번호 로그인이 차단된 계정, 꺼진 IdP·LDAP 은 disabled 로 표시한다. 등록되어 있으나 현재 사용할 수 없는 방식이다.
- mfa: 로그인 시 먼저 요구하는 수단(duo|totp|none), mfa_methods: 선택할 수 있는 수단 전체.
  app/auth/mfa.py 의 plan_second_factor 와 같은 규칙이며 Duo 의 연결 상태는 확인하지 않는다. 외부 IdP 가 수행한 2단계 인증은
  로그인마다 다르므로 반영하지 않는다.

표시 전용이다. 로그인의 허용 여부는 app/auth 의 각 판정이 결정한다.
"""

from __future__ import annotations

from sqlalchemy import select

from app.auth import duo, external_idp, ldap_client, security_policy
from app.db.models import ExternalIdentity, User
from app.setup import config_store


async def login_methods(db, users: list[User]) -> dict[str, list[dict]]:
    links: dict[str, list[str]] = {}
    if users:
        rows = (await db.execute(
            select(ExternalIdentity.user_id, ExternalIdentity.provider_id)
            .where(ExternalIdentity.user_id.in_([u.id for u in users]))
            .order_by(ExternalIdentity.created_at, ExternalIdentity.provider_id)
        )).all()
        for uid, pid in rows:
            links.setdefault(uid, []).append(pid)
    providers = {p["id"]: p for p in await external_idp.list_providers(db)}
    local_blocked = await config_store.get_bool(db, external_idp.LOCAL_LOGIN_KEY)
    ldap_on = await ldap_client.is_enabled(db)
    cfg = await duo.get_config(db)

    def method(kind: str, usable: bool, name: str | None = None) -> dict:
        return {"kind": kind, **({"name": name} if name else {}), **({} if usable else {"disabled": True})}

    out: dict[str, list[dict]] = {}
    for u in users:
        source = (u.auth_source or "local").lower()
        linked = [(pid, providers.get(pid)) for pid in links.get(u.id, [])]
        active = [p for _pid, p in linked if p and p["enabled"]]
        methods = [method("idp", bool(p and p["enabled"]), p["name"] if p else pid) for pid, p in linked]
        blocked = (local_blocked or any(p["block_local_password"] for p in active)) and not duo.is_break_glass(cfg, u)
        if source == "ldap":
            methods.insert(0, method("ldap", ldap_on))
            if u.password_hash and not ldap_on:
                methods.append(method("local", not blocked))
        elif source == "oidc":
            # IdP 가 만든 계정의 비밀번호는 연결된 IdP 가 모두 꺼졌거나 삭제된 경우에만 사용할 수 있다
            if u.password_hash:
                methods.append(method("local", not active and not blocked))
        elif u.password_hash:
            methods.insert(0, method("local", not blocked))
        out[u.id] = methods
    return out


async def mfa_summary(db, users: list[User]) -> dict[str, dict]:
    cfg = await duo.get_config(db)
    scoped = await duo.scoped_user_ids(db, [u.id for u in users], cfg)
    pol = await security_policy.get_policy_cached(db)
    out: dict[str, dict] = {}
    for u in users:
        in_scope = u.id in scoped and not duo.is_break_glass(cfg, u)
        pref = (u.mfa_method or "").strip().lower()
        if in_scope and cfg["mode"] == "required":
            methods = ["duo"]
        else:
            methods = ["totp"] if u.totp_secret else []
            if in_scope and (pref == "duo" or methods or security_policy.totp_required_for(pol, u)):
                methods.append("duo")
        out[u.id] = {"mfa": (pref if pref in methods else methods[0]) if methods else "none", "mfa_methods": methods}
    return out
