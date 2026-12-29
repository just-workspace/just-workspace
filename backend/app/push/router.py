"""Push notification API — VAPID key distribution + subscription management."""

import json
import logging
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.db.models import PushSubscription as PushSubModel, User
from app.db.session import get_db

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/push", tags=["push"])


class PushSubscription(BaseModel):
    endpoint: str
    keys: dict
    expirationTime: float | None = None


# ── 웹푸시 구독 주소 허용 목록 ──
# 구독 endpoint 는 브라우저가 정하지만 API 로는 임의의 주소를 등록할 수 있다. 검사하지 않으면 backend 가 내부망 주소로
# POST 를 전송하는 SSRF 가 되고, 시험 푸시의 sent 값으로 내부 포트의 개방 여부를 확인할 수 있다.
# 주요 브라우저의 푸시 서비스만 허용한다(호스트가 같거나 그 하위 도메인). 그 외 푸시 서비스를 사용하는 환경은
# 설정 'push.extra_hosts'(쉼표·공백 구분 호스트)에 추가한다 — python -m app.cli configure.
PUSH_HOST_SUFFIXES = (
    "fcm.googleapis.com",                 # Chrome·Edge(구)·Samsung Internet·Opera
    "android.googleapis.com",             # 옛 GCM 주소
    "push.services.mozilla.com",          # Firefox(updates.push.services.mozilla.com)
    "notify.windows.com",                 # Edge(WNS, *.notify.windows.com)
    "push.apple.com",                     # Safari(web.push.apple.com)
)
PUSH_EXTRA_HOSTS_KEY = "push.extra_hosts"


def _parse_extra_hosts(raw: str | None) -> tuple[str, ...]:
    if not raw:
        return ()
    return tuple(h.strip().lower().strip(".") for h in raw.replace(",", " ").split() if h.strip())


async def push_extra_hosts(db: AsyncSession) -> tuple[str, ...]:
    """관리자가 추가한 푸시 서비스 호스트. 조회에 실패하면 기본 목록만 사용한다.

    조회는 저장점(begin_nested) 안에서 수행한다. 실패 시 저장점만 롤백하여 같은 요청 세션의 다른 ORM 객체
    (get_current_user 의 User 등)가 만료되지 않도록 한다.
    """
    from app.admin.settings import get_setting
    try:
        async with db.begin_nested():
            raw = await get_setting(db, PUSH_EXTRA_HOSTS_KEY)
        return _parse_extra_hosts(raw)
    except Exception:
        logger.warning("푸시 허용 호스트 설정을 읽지 못해 기본 목록만 사용합니다", exc_info=True)
        return ()


def endpoint_allowed(endpoint: str, extra_hosts: tuple[str, ...] = ()) -> bool:
    """https·기본 포트·허용 목록 호스트만 True. IP 주소·사용자 정보·다른 포트는 거부한다.

    호스트 이름에 사용할 수 없는 문자가 있으면 거부한다. 발송에 사용하는 urllib3 는 역슬래시에서 호스트를 끝내므로
    '10.0.0.5(역슬래시).fcm.googleapis.com' 은 urlsplit 에서는 허용 호스트, 실제 접속은 10.0.0.5 가 된다.
    """
    import ipaddress
    from urllib.parse import urlsplit

    if not isinstance(endpoint, str) or len(endpoint) > 2048:
        return False
    if any(c == "\\" or c.isspace() or ord(c) < 32 or ord(c) == 127 for c in endpoint):
        return False
    try:
        u = urlsplit(endpoint)
        port = u.port
    except ValueError:
        return False
    if u.scheme != "https" or u.username or u.password or port not in (None, 443):
        return False
    host = (u.hostname or "").lower().rstrip(".")
    if not re.fullmatch(r"[a-z0-9.-]+", host):
        return False
    try:
        ipaddress.ip_address(host)
        return False
    except ValueError:
        pass
    for suffix in PUSH_HOST_SUFFIXES + tuple(extra_hosts):
        if suffix and (host == suffix or host.endswith("." + suffix)):
            return True
    return False


VAPID_SETTING_KEY = "push.vapid"
_vapid_cache: tuple[str, str] | None = None


def _b64url(b: bytes) -> str:
    import base64
    return base64.urlsafe_b64encode(b).rstrip(b"=").decode()


def _b64url_decode(s: str) -> bytes:
    import base64
    return base64.urlsafe_b64decode(s + "=" * (-len(s) % 4))


def generate_vapid_keys() -> tuple[str, str]:
    """(공개 키, 비공개 키) — 공개 = 비압축 점 65바이트, 비공개 = 32바이트 정수, 모두 base64url(패딩 없음).

    py_vapid 의 키 출력 메서드는 버전마다 이름이 상이하므로(1.9 에는 public_key_urlsafe_base64 가 없다 → 500)
    cryptography 로 직접 생성한다. 비공개 키 형식은 pywebpush(py_vapid Vapid.from_string)가 그대로 읽는다."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    priv = _b64url(key.private_numbers().private_value.to_bytes(32, "big"))
    pub = _b64url(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))
    return pub, priv


def public_from_private(priv: str) -> str:
    """비공개 키(32바이트 base64url)에서 공개 키를 재생성한다 — env 에 비공개 키만 있는 경우."""
    from cryptography.hazmat.primitives import serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.derive_private_key(int.from_bytes(_b64url_decode(priv), "big"), ec.SECP256R1())
    return _b64url(key.public_key().public_bytes(
        serialization.Encoding.X962, serialization.PublicFormat.UncompressedPoint))


async def get_vapid_keys(db: AsyncSession) -> tuple[str, str]:
    """VAPID 키 — env(VAPID_PUBLIC_KEY/PRIVATE_KEY) → DB 저장본 → 없으면 생성하여 DB 에 저장.

    워커 8개가 동시에 최초 호출하면 각자 생성할 수 있으므로 단일 행(PK) INSERT 로 경합시키고, 경합에서 진 워커는 저장된 값을 재조회한다.
    (이전에는 워커·재시작마다 상이한 키를 생성하여 구독이 무효화되었고, 존재하지 않는 메서드를 호출하여 500 이 발생했다.)"""
    global _vapid_cache
    from app.config import get_settings
    from app.db.models import SystemSetting
    from sqlalchemy.exc import IntegrityError

    settings = get_settings()
    priv = (settings.vapid_private_key or "").strip()
    if priv:
        pub = (settings.vapid_public_key or "").strip() or public_from_private(priv)
        return pub, priv
    if _vapid_cache:
        return _vapid_cache

    async def _read() -> tuple[str, str] | None:
        row = await db.get(SystemSetting, VAPID_SETTING_KEY)
        if row is None:
            return None
        try:
            d = json.loads(row.value)
            if d.get("public") and d.get("private"):
                return d["public"], d["private"]
        except (ValueError, AttributeError):
            pass
        logger.warning("저장된 VAPID 키(%s)를 읽지 못했습니다", VAPID_SETTING_KEY)
        return None

    got = await _read()
    if got is None:
        pub, priv = generate_vapid_keys()
        try:
            db.add(SystemSetting(key=VAPID_SETTING_KEY, value=json.dumps({"public": pub, "private": priv})))
            await db.commit()
            logger.info("VAPID 키를 만들어 DB(%s)에 저장했습니다", VAPID_SETTING_KEY)
            got = (pub, priv)
        except IntegrityError:
            await db.rollback()      # 다른 워커가 먼저 저장 — 해당 키 사용
            got = await _read()
    if got:
        _vapid_cache = got
        return got
    return "", ""


@router.get("/vapid-key")
async def get_vapid_key(db: AsyncSession = Depends(get_db)):
    """Return VAPID public key for client subscription."""
    try:
        pub, _ = await get_vapid_keys(db)
    except Exception:
        logger.exception("VAPID 키 준비 실패")
        pub = ""
    if not pub:
        raise HTTPException(status_code=503, detail="Push notifications not configured")
    return {"vapid_public_key": pub}


@router.post("/subscribe")
async def subscribe(
    sub: PushSubscription,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Store push subscription for the current user."""
    user_id = str(user.id)
    if not endpoint_allowed(sub.endpoint, await push_extra_hosts(db)):
        raise HTTPException(status_code=400, detail="지원하지 않는 푸시 서비스 주소입니다")

    # 동일 브라우저(endpoint)에 남아 있는 다른 사용자의 구독은 삭제한다 — 공용 PC 에서 이전 사용자가 구독을
    # 해제하지 않고 떠난 경우에도 해당 사용자의 알림이 현재 사용자 화면에 표시되지 않도록 한다.
    await db.execute(
        delete(PushSubModel).where(
            PushSubModel.endpoint == sub.endpoint,
            PushSubModel.user_id != user_id,
        )
    )

    # Avoid duplicates
    existing = await db.execute(
        select(PushSubModel).where(
            PushSubModel.user_id == user_id,
            PushSubModel.endpoint == sub.endpoint,
        )
    )
    if existing.scalars().first():
        await db.commit()
        return {"ok": True}

    row = PushSubModel(
        user_id=user_id,
        endpoint=sub.endpoint,
        keys_json=json.dumps(sub.keys),
        expiration_time=sub.expirationTime,
    )
    db.add(row)
    await db.commit()
    logger.info("Push subscription added for user %s", user_id)
    return {"ok": True}


@router.post("/unsubscribe")
async def unsubscribe(
    sub: PushSubscription,
    user: User = Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    """Remove push subscription for the current user."""
    await db.execute(
        delete(PushSubModel).where(
            PushSubModel.user_id == str(user.id),
            PushSubModel.endpoint == sub.endpoint,
        )
    )
    await db.commit()
    return {"ok": True}


async def _recipient_active(user_id: str) -> bool:
    """푸시 수신자가 존재하고 활성 상태인지 여부. 조회 실패 시 전송하지 않는 쪽으로 판정한다."""
    from app.db.session import async_session
    try:
        async with async_session() as db:
            return bool(await db.scalar(select(User.is_active).where(User.id == user_id)))
    except Exception as e:  # noqa: BLE001
        logger.debug("푸시 수신자 확인 실패(%s): %s", user_id, e)
        return False


async def drop_user_subscriptions(db: AsyncSession, user_id: str) -> int:
    """사용자의 브라우저 웹푸시 구독을 전부 삭제한다(정지 처리). 커밋은 호출자가 수행한다. 반환: 삭제 수."""
    res = await db.execute(delete(PushSubModel).where(PushSubModel.user_id == user_id))
    return int(res.rowcount or 0)


def _is_gone(exc: Exception) -> bool:
    """푸시 서버가 "이 구독은 없다" 로 응답했는지 여부(404 Not Found · 410 Gone)."""
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return status in (404, 410)


async def send_push(user_id: str, title: str, body: str, url: str | None = None,
                    bypass_dnd: bool = False) -> int:
    """Send push notification to all subscriptions of a user. 전송한 구독 수를 반환한다.

    방해 금지 일정(app/notifications/dnd.py)에 해당하면 전송하지 않는다 — 모든 웹푸시가 본 함수를 경유하므로
    채팅 멘션·알림 센터 푸시 모두에 적용된다. 시험 푸시만 bypass_dnd=True 로 생략한다.
    """
    from app.db.session import async_session

    # 정지·삭제된 계정에는 전송하지 않는다 — 채널 멤버십·브라우저 구독이 남아 있으면 정지된 사용자의 기기에
    # 대화 본문이 계속 표시된다. 시험 푸시도 예외로 두지 않는다.
    if not await _recipient_active(user_id):
        return 0
    if not bypass_dnd:
        from app.notifications.dnd import schedule_blocks
        if await schedule_blocks(user_id):
            return 0

    async with async_session() as db:
        result = await db.execute(
            select(PushSubModel).where(PushSubModel.user_id == user_id)
        )
        subs = result.scalars().all()

    if not subs:
        return 0

    async with async_session() as db:
        _, priv = await get_vapid_keys(db)
        extra_hosts = await push_extra_hosts(db)
    if not priv:
        return 0
    # 검사 도입 이전에 저장된 구독과 허용 목록에서 제외된 호스트에는 전송하지 않는다(행은 유지한다)
    allowed_subs = [s for s in subs if endpoint_allowed(s.endpoint, extra_hosts)]
    if len(allowed_subs) != len(subs):
        logger.warning("허용 목록에 없는 웹푸시 구독 %d건을 생략했습니다(user=%s)", len(subs) - len(allowed_subs), user_id)
    subs = allowed_subs
    if not subs:
        return 0

    try:
        from pywebpush import webpush
    except ImportError:
        logger.warning("pywebpush not installed — cannot send push")
        return 0

    from app.config import get_settings
    settings = get_settings()
    claims = {"sub": f"mailto:{settings.smtp_from or 'noreply@localhost'}"}

    payload = json.dumps({
        "title": title,
        "body": body,
        "url": url or "/",
    })

    import asyncio

    dead_ids = []
    sent = 0
    for sub in subs:
        try:
            sub_info = {"endpoint": sub.endpoint, "keys": json.loads(sub.keys_json)}
            # webpush 는 동기 HTTP 호출이다 — 이벤트 루프(다른 요청·웹소켓)를 차단하지 않도록 스레드에서 실행한다.
            # vapid_claims 는 호출마다 aud 가 채워지므로 구독마다 사본을 전달한다.
            await asyncio.to_thread(
                webpush,
                subscription_info=sub_info,
                data=payload,
                vapid_private_key=priv,
                vapid_claims=dict(claims),
            )
            sent += 1
        except Exception as e:
            logger.debug("Push send failed for %s: %s", sub.endpoint[:50], e)
            # 구독이 실제로 소멸한 경우(404·410)에만 삭제한다. 타임아웃·5xx·429 같은 일시 오류에 삭제하면
            # 사용자가 앱을 다시 열 때까지 푸시가 중단된다.
            if _is_gone(e):
                dead_ids.append(sub.id)

    # Clean up expired/dead subscriptions
    if dead_ids:
        async with async_session() as db:
            await db.execute(
                delete(PushSubModel).where(PushSubModel.id.in_(dead_ids))
            )
            await db.commit()
    return sent
