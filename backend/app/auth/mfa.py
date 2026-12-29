"""2단계 인증의 공통 규칙 — 수단의 선택, 인증 방식(amr·acr), 관리자 알림.

로그인은 두 단계로 구성된다.
  1차 인증 — 로컬 비밀번호 또는 외부 LDAP(amr ["pwd"]), 외부 IdP(amr ["fed", …], app/auth/external_idp.py). 관리자가 IdP 의
    2단계를 인정하도록 지정했고 IdP 가 2단계의 수행을 알린 로그인은 2차 인증을 거치지 않는다.
  2차 인증 — 수단별 모듈이 검증한다.
      totp      OTP 앱의 6자리 코드(app/auth/router.py /2fa/verify)
      duo       Duo Universal Prompt(app/auth/duo.py, 기본 꺼짐)
      recovery  복구 코드(app/auth/two_factor.py). 다른 수단이 있는 로그인의 대체 수단이다

어느 수단을 요구할지는 plan_second_factor 가 결정한다.
  * Duo 가 꺼져 있거나 사용자가 적용 대상이 아니면 OTP 앱을 등록한 사용자만 2단계를 거친다.
  * Duo 적용 대상이고 mode=required 이면 Duo 만 허용한다. OTP 앱은 Duo 에 연결할 수 없을 때만 사용한다.
  * mode=optional 이면 사용자가 선택한다(users.mfa_method). OTP 앱도 Duo 선택도 없는 사용자는 2단계 없이 로그인하되,
    관리자 정책(require_2fa)의 대상이면 Duo 를 제시한다.
  * 비상 계정(관리자가 지정한 로컬 계정)은 Duo 를 거치지 않는다. OTP 앱이 등록되어 있으면 OTP 앱을 요구한다.
  * Duo 에 연결할 수 없으면 OTP 앱 → failmode=open 이면 비밀번호만으로 통과(감사 기록) → 복구 코드 → 거부의 순서로 판정한다.

amr 값(RFC 8176): pwd(비밀번호)·otp(일회용 코드)·mfa(2개 이상의 요소)·swk/hwk/sms/tel(Duo 의 요소별 값).
"duo" 는 등록되지 않은 사설 값이며 Duo 를 거쳤다는 표식으로 함께 기록한다.
"""

from __future__ import annotations

import logging
import time

logger = logging.getLogger(__name__)

AMR_PWD = "pwd"
AMR_OTP = "otp"
AMR_MFA = "mfa"
AMR_DUO = "duo"

ACR_1FA = "urn:just-workspace:acr:1fa"
ACR_MFA = "urn:just-workspace:acr:mfa"
# 다른 서비스가 2단계 인증 세션을 요구할 때 사용하는 표기도 같은 의미로 허용한다
ACR_MFA_ALIASES = frozenset({
    ACR_MFA,
    "http://schemas.openid.net/pape/policies/2007/06/multi-factor",
    "https://refeds.org/profile/mfa",
    "mfa",
})
ACR_VALUES_SUPPORTED = [
    ACR_1FA,
    ACR_MFA,
    "http://schemas.openid.net/pape/policies/2007/06/multi-factor",
    "https://refeds.org/profile/mfa",
]

METHODS = ("totp", "duo")


def is_mfa(amr) -> bool:
    return AMR_MFA in (amr or [])


def acr_for(amr) -> str:
    return ACR_MFA if is_mfa(amr) else ACR_1FA


def acr_satisfied(requested: list[str], amr) -> tuple[bool, str | None]:
    """OIDC acr_values 판정 — (충족 여부, 응답에 기록할 acr). 요청 순서(선호도)대로 확인한다.

    알 수 없는 값만 있으면 충족으로 판정한다(OIDC Core 3.1.2.1 — acr_values 는 자발적 요청이며, 지원하지 않는 값은
    무시하고 실제 acr 을 반환한다). 2단계 값만 요청했으나 세션이 1단계이면 미충족이다.
    """
    req = [r for r in requested if r]
    mfa = is_mfa(amr)
    known = False
    for r in req:
        if r in ACR_MFA_ALIASES:
            known = True
            if mfa:
                return True, r
        elif r == ACR_1FA:
            return True, acr_for(amr)
    if not known:
        return True, acr_for(amr)
    return False, None


def duo_factor_amr(factor: str | None) -> list[str]:
    """Duo auth_context.factor → RFC 8176 값."""
    f = (factor or "").lower()
    if "push" in f:
        return ["swk"]
    if "phone" in f:
        return ["tel"]
    if "sms" in f:
        return ["sms"]
    if any(k in f for k in ("webauthn", "yubikey", "hardware", "u2f", "security_key")):
        return ["hwk"]
    if "passcode" in f or "bypass" in f:
        return ["otp"]
    return []


def login_amr(primary: list[str], method: str | None, factor_amr: list[str] | None = None) -> list[str]:
    """1차 amr 과 2차 수단 → 세션 amr."""
    out = list(primary or [AMR_PWD])
    extra: list[str] = []
    if method == "totp":
        extra = [AMR_OTP, AMR_MFA]
    elif method == "duo":
        extra = [AMR_DUO, *(factor_amr or []), AMR_MFA]
    for a in extra:
        if a not in out:
            out.append(a)
    return out


# ── 로그인 2단계 계획 ───────────────────────────────────


async def plan_second_factor(db, user) -> dict:
    """로그인의 2단계 계획.

    반환: {"methods": [...], "default": str|None, "failopen": bool, "failclosed": bool, "break_glass": bool}
      methods 가 비어 있으면 2단계 없이 세션을 발급한다(failopen 이면 호출자가 감사 기록을 남긴다).
      failclosed 이면 로그인을 거부한다.
    """
    from app.auth import duo, security_policy, two_factor

    out = {"methods": [], "default": None, "failopen": False, "failclosed": False, "break_glass": False}
    has_totp = bool(user.totp_secret)
    recovery = two_factor.remaining(user) > 0
    cfg = await duo.get_config(db, reveal=True)
    in_scope = await duo.user_in_scope(db, user, cfg)
    if in_scope and duo.is_break_glass(cfg, user):
        out["break_glass"] = True
        in_scope = False
    pref = (user.mfa_method or "").strip().lower()

    methods: list[str] = []
    if in_scope and cfg["mode"] == "required":
        methods = ["duo"]
    else:
        if has_totp:
            methods.append("totp")
        if in_scope:
            pol = await security_policy.get_policy_cached(db)
            if pref == "duo" or methods or security_policy.totp_required_for(pol, user):
                methods.append("duo")

    if "duo" in methods and not await duo.healthy(cfg):
        logger.warning("[mfa] Duo 연결 실패 user=%s mode=%s failmode=%s", user.username, cfg["mode"], cfg["failmode"])
        if has_totp:
            methods = ["totp"]
        elif cfg["failmode"] == "open":
            methods = []
            out["failopen"] = True
        elif recovery:
            methods = ["recovery"]
        else:
            methods = []
            out["failclosed"] = True
    # 복구 코드 — 2단계가 필요한 로그인에는 항상 대체 수단으로 제시한다(Duo 필수 정책 포함)
    if methods and "recovery" not in methods and recovery:
        methods.append("recovery")
    out["methods"] = methods
    if methods:
        out["default"] = pref if pref in methods else methods[0]
    return out


def mfa_fresh(rec, window_minutes: int, now: float | None = None) -> bool:
    """세션이 최근 window 분 이내에 2단계 인증을 거쳤는지 여부."""
    if not isinstance(rec, dict):
        return False
    at = int(rec.get("mfa_at") or 0)
    return bool(at) and (now or time.time()) - at <= max(1, int(window_minutes)) * 60


# ── 관리자 알림(비상 계정 로그인, 장애 시 통과 정책 저장) ──

_bg_tasks: set = set()


def notify_admins(subject: str, body: str, exclude_user_id: str | None = None) -> None:
    """다른 활성 관리자 전원에게 알린다(앱 알림과 시스템 메일, 비동기). 실패는 로그에만 기록한다."""
    import asyncio

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    t = loop.create_task(_notify_admins(subject, body, exclude_user_id or ""))
    _bg_tasks.add(t)
    t.add_done_callback(_bg_tasks.discard)


def notify_break_glass(user, ip: str | None) -> None:
    """비상 계정이 Duo 또는 비밀번호 로그인의 차단을 적용받지 않고 로그인했다."""
    from datetime import datetime, timezone

    when = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    notify_admins(
        "비상 계정 로그인",
        f"비상 계정 {user.username} 이(가) 비밀번호로 로그인했습니다. 비상 계정에는 Duo 2단계 인증과 비밀번호 로그인 차단이 적용되지 않습니다.\n\n"
        f"IP: {ip or '-'}\n시각: {when}\n\n"
        "예정된 작업이 아니면 관리 › 사람·권한 › 사용자에서 해당 세션을 종료하고, 감사 기록(auth.duo.break_glass, auth.local_login.break_glass)을 확인한 후 "
        "해당 계정의 비밀번호를 변경하십시오.",
        user.id,
    )


async def _notify_admins(subject: str, text: str, exclude_user_id: str) -> None:
    import asyncio
    from email.mime.text import MIMEText

    from sqlalchemy import select

    from app.admin.settings import get_smtp_config, send_system_email
    from app.config import get_settings
    from app.db.models import User
    from app.db.session import async_session
    from app.notifications.service import create_notification

    try:
        async with async_session() as db:
            rows = (await db.execute(
                select(User).where(User.is_admin.is_(True), User.is_active.is_(True), User.id != exclude_user_id)
            )).scalars().all()
            to = sorted({(u.recovery_email or u.email) for u in rows if (u.recovery_email or u.email)})
            ids = [u.id for u in rows]
            cfg = await get_smtp_config(db)
            # 시스템 메일을 구성하지 않은 설치에서도 전달되도록 앱 알림을 먼저 남긴다
            for user_id in ids:
                await create_notification(db, user_id, "system", subject, body=text, link="/admin/logs")
    except Exception as e:  # noqa: BLE001
        logger.warning("[mfa] 관리자 알림 실패: %s", e)
        return
    if not to:
        return
    try:
        msg = MIMEText(text, "plain", "utf-8")
        msg["Subject"] = f"[{get_settings().app_name}] {subject}"
        msg["From"] = cfg.from_addr
        msg["To"] = ", ".join(to)
        await asyncio.to_thread(send_system_email, cfg, msg)
    except Exception as e:  # noqa: BLE001
        logger.warning("[mfa] 관리자 알림 메일 실패: %s", e)


# ── 비상 계정의 최근 로그인(관리 화면 상단 안내) ─────────────

BREAK_GLASS_KEY = "duo:breakglass:recent"
BREAK_GLASS_KEEP = 20
BREAK_GLASS_TTL = 86400 * 7


async def record_break_glass_session(user, sid: str, ip: str | None) -> None:
    import json

    try:
        from app.chat.redis_client import get_redis

        r = await get_redis()
        await r.lpush(BREAK_GLASS_KEY, json.dumps({
            "user_id": user.id, "username": user.username, "sid": sid, "ip": ip or "", "at": int(time.time()),
        }))
        await r.ltrim(BREAK_GLASS_KEY, 0, BREAK_GLASS_KEEP - 1)
        await r.expire(BREAK_GLASS_KEY, BREAK_GLASS_TTL)
    except Exception as e:  # noqa: BLE001
        logger.warning("[mfa] 비상 계정 로그인 기록 실패: %s", e)


async def recent_break_glass() -> list[dict]:
    """최근 7일의 비상 계정 로그인(최대 20건). active 는 그 세션의 유효 여부이다."""
    import json

    from app.auth import sessions as sess_mod

    try:
        from app.chat.redis_client import get_redis

        items = [json.loads(v) for v in await (await get_redis()).lrange(BREAK_GLASS_KEY, 0, -1)]
        for it in items:
            it["active"] = (await sess_mod.get_session(it.get("sid") or "")) is not None
        return items
    except Exception:  # noqa: BLE001
        return []
