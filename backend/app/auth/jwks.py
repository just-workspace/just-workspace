"""OIDC 서명 키 관리 + JWKS 발행.

OpenID Connect Discovery 1.0 은 ``jwks_uri`` 를 REQUIRED 로, 그리고
``id_token_signing_alg_values_supported`` 에 **RS256 을 MUST** 로 규정한다.
이전 구현은 HS256(대칭키) 단독이어서 두 조건을 모두 위반했고, 표준 OIDC 클라이언트는
서명을 검증할 수단이 없었다.

토큰은 **RS256** 으로 서명하고 헤더에 ``kid`` 를 포함한다. 검증 역시 발행한 RSA 키로만 수행한다 —
대칭키(SECRET_KEY)로 서명한 토큰은 거부한다(해당 키만으로 토큰 생성이 가능해지기 때문이다).
"""

from __future__ import annotations

import asyncio
import base64
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import OAuthSigningKey

logger = logging.getLogger(__name__)

ALGORITHM = "RS256"
KEY_SIZE = 2048
PURPOSE = "oidc"
# 다음 서명 키 — JWKS 에 먼저 게시한 후(사전 게시) 교체 시점에 PURPOSE 로 승격한다.
# 부분 유니크 인덱스(purpose, retired_at IS NULL)가 목적별이므로 활성 키와 공존할 수 있다.
NEXT_PURPOSE = "oidc-next"
# 폐기 키 — 목적 값을 변경해 두면 부분 인덱스를 지원하지 않는 DB(테스트 SQLite)에서도 충돌하지 않는다.
RETIRED_PURPOSE = "oidc-retired"
ROTATE_DAYS = 90          # 활성 키 수명
PREPUBLISH = timedelta(days=1)   # 승격 전 JWKS 사전 게시 기간(RP 측 JWKS 캐시 갱신 여유)
RETAIN = timedelta(days=7)       # 폐기 키를 JWKS 에 유지하는 기간(최장 토큰 수명 1시간보다 충분히 길게)
# 자체 검증(verify_access_token)에서 폐기 키를 허용하는 기간 — 액세스 토큰 수명(1시간)에 시계 오차 여유를 더한다.
# JWKS 게시 기간(RETAIN, RP 캐시 대비)과 분리한다. 같은 값을 사용하면 교체 후에도 폐기 키로 서명한 토큰을 7일간 허용한다.
VERIFY_GRACE = timedelta(hours=1, minutes=5)
CACHE_TTL = 60            # 워커별 활성 키 캐시(초) — 다른 워커가 교체해도 이 시간 내에 반영된다

# 키 세대 번호(Redis) — 교체·즉시 폐기 시 증가시킨다. 워커는 캐시를 사용할 때마다 이 값을 대조하여 다른 워커가 변경한
# 키를 CACHE_TTL 을 기다리지 않고 반영한다. Redis 를 읽지 못하면 CACHE_TTL 캐시로 동작한다.
GEN_KEY = "oidc:signing:gen"
GEN_TIMEOUT = 0.5

# 프로세스 내 캐시 — 워커별로 하나씩 생성된다. 키는 거의 변경되지 않으므로 단순 캐시로 충분하다.
_lock = threading.Lock()
_cache: dict[str, object] = {"active": None, "all": None, "at": 0.0, "gen": None}


async def _shared_gen() -> str | None:
    """Redis 의 키 세대 번호. 읽지 못하면 None."""
    try:
        from app.chat.redis_client import get_redis

        r = await get_redis()
        v = await asyncio.wait_for(r.get(GEN_KEY), timeout=GEN_TIMEOUT)
        return str(v) if v is not None else "0"
    except Exception:  # noqa: BLE001
        return None


async def _set_active_cache(row: OAuthSigningKey) -> None:
    """키를 변경한 워커가 호출한다 — 세대 번호를 증가시켜 다른 워커가 다음 서명에서 캐시를 폐기하게 한다."""
    gen = None
    try:
        from app.chat.redis_client import get_redis

        r = await get_redis()
        gen = str(await asyncio.wait_for(r.incr(GEN_KEY), timeout=GEN_TIMEOUT))
    except Exception as exc:  # noqa: BLE001
        logger.warning("OIDC 서명키 세대 번호 갱신 실패(다른 워커는 최대 %d초 후 반영): %s", CACHE_TTL, type(exc).__name__)
    with _lock:
        _cache["active"] = row
        _cache["at"] = time.monotonic()
        _cache["gen"] = gen


def _generate() -> tuple[str, str, str]:
    """(kid, private_pem, public_pem) 생성."""
    key = rsa.generate_private_key(public_exponent=65537, key_size=KEY_SIZE)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    ).decode()
    public_pem = key.public_key().public_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PublicFormat.SubjectPublicKeyInfo,
    ).decode()
    return secrets.token_urlsafe(16), private_pem, public_pem


async def get_active_key(db: AsyncSession) -> OAuthSigningKey:
    """활성 서명키를 반환한다. 없으면 생성한다.

    uvicorn 워커가 8개이므로 최초 기동 시 동시 생성이 시도된다. ``retired_at IS NULL``
    부분 유니크 인덱스가 두 번째 INSERT 를 차단하며, 그 경우 타 워커가 생성한 키를 재조회한다.
    """
    cached = _cache.get("active")
    gen = await _shared_gen()
    if isinstance(cached, OAuthSigningKey) and time.monotonic() - float(_cache.get("at") or 0) < CACHE_TTL:
        # 세대 번호를 읽지 못했거나(Redis 장애) 캐시를 채운 시점과 같으면 캐시를 사용한다
        if gen is None or _cache.get("gen") is None or gen == _cache.get("gen"):
            return cached

    row = (
        await db.execute(
            select(OAuthSigningKey).where(
                OAuthSigningKey.purpose == PURPOSE,
                OAuthSigningKey.retired_at.is_(None),
            )
        )
    ).scalar_one_or_none()

    if row is None:
        kid, priv, pub = _generate()
        row = OAuthSigningKey(
            kid=kid, purpose=PURPOSE, algorithm=ALGORITHM,
            private_pem=priv, public_pem=pub,
        )
        db.add(row)
        try:
            await db.commit()
            logger.info("OIDC 서명키 생성: kid=%s alg=%s", kid, ALGORITHM)
        except Exception:
            # 타 워커가 먼저 삽입함 — 해당 키를 사용한다.
            await db.rollback()
            row = (
                await db.execute(
                    select(OAuthSigningKey).where(
                        OAuthSigningKey.purpose == PURPOSE,
                        OAuthSigningKey.retired_at.is_(None),
                    )
                )
            ).scalar_one()

    with _lock:
        _cache["active"] = row
        _cache["at"] = time.monotonic()
        # DB 를 읽기 전의 세대 번호 — 그 사이에 교체가 있었으면 다음 호출에서 다시 읽는다
        _cache["gen"] = gen
    return row


async def get_all_keys(db: AsyncSession) -> list[OAuthSigningKey]:
    """JWKS 에 포함할 키 전체 — 폐기된 키도 포함한다.

    회전 직후에도 **이전 키로 서명된 토큰이 아직 유효**하므로, 해당 키를 JWKS 에서
    즉시 제거하면 RP 가 검증에 실패한다.
    """
    rows = (
        await db.execute(
            select(OAuthSigningKey)
            .where(OAuthSigningKey.purpose.in_((PURPOSE, NEXT_PURPOSE, RETIRED_PURPOSE)))
            .order_by(OAuthSigningKey.created_at.desc())
        )
    ).scalars().all()
    return list(rows)


async def get_verification_keys(db: AsyncSession, now: datetime | None = None) -> list[OAuthSigningKey]:
    """자체 토큰 검증에 사용할 키 — 활성·다음 키, 그리고 폐기 후 VERIFY_GRACE 가 지나지 않은 키.

    폐기 키는 이후 서명에 사용되지 않으므로 폐기 시각부터 액세스 토큰 수명이 지나면 정상 토큰은 남아 있지 않다.
    그 후에 해당 키로 서명된 토큰은 유출된 키로 위조한 것으로 판단하여 거부한다.
    """
    now = now or datetime.now(timezone.utc)
    return [k for k in await get_all_keys(db)
            if k.retired_at is None or now - _aware(k.retired_at) <= VERIFY_GRACE]


def _b64u(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode()


def to_jwk(row: OAuthSigningKey) -> dict:
    """공개키를 RFC 7517 JWK 로 변환 — 공개 성분(n, e)만 포함한다."""
    pub = serialization.load_pem_public_key(row.public_pem.encode())
    numbers = pub.public_numbers()  # type: ignore[attr-defined]
    n = numbers.n.to_bytes((numbers.n.bit_length() + 7) // 8, "big")
    e = numbers.e.to_bytes((numbers.e.bit_length() + 7) // 8, "big")
    return {
        "kty": "RSA",
        "use": "sig",
        "alg": row.algorithm,
        "kid": row.kid,
        "n": _b64u(n),
        "e": _b64u(e),
    }


async def jwks_document(db: AsyncSession) -> dict:
    """JWKS 문서. 키가 아직 없으면 생성한다.

    키를 최초 서명 시점에만 생성하면, RP 가 그 전에 JWKS 를 조회했을 때 빈 집합을
    수신한다. 대부분의 OIDC 클라이언트는 등록·최초 접속 시 JWKS 를 캐시하므로
    빈 응답을 반환하면 이후 서명 검증이 계속 실패한다.
    """
    await get_active_key(db)
    return {"keys": [to_jwk(r) for r in await get_all_keys(db)]}


async def rotate(db: AsyncSession) -> OAuthSigningKey:
    """새 키를 생성하고 기존 키를 폐기 표시한다(JWKS 에는 유지된다)."""
    now = datetime.now(timezone.utc)
    for row in await get_all_keys(db):
        if row.retired_at is None:
            row.retired_at = now
            row.purpose = RETIRED_PURPOSE
    await db.flush()
    kid, priv, pub = _generate()
    new = OAuthSigningKey(
        kid=kid, purpose=PURPOSE, algorithm=ALGORITHM,
        private_pem=priv, public_pem=pub,
    )
    db.add(new)
    await db.commit()
    await _set_active_cache(new)
    logger.info("OIDC 서명키 회전: 새 kid=%s", kid)
    return new


def _aware(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


async def maintain(db: AsyncSession, now: datetime | None = None) -> str:
    """정기 교체 1회분 — 사전 게시 → (게시 기간 경과 후) 승격 → 오래된 폐기 키 정리.

    반환: 수행한 동작(none|prepublish|promote). 정리는 항상 함께 수행한다.
    """
    now = now or datetime.now(timezone.utc)
    await get_active_key(db)   # 없으면 생성한다
    # 캐시 객체는 다른 세션에 속하므로 변경이 반영되지 않는다 — 현재 세션에서 재조회한다
    active = (await db.execute(select(OAuthSigningKey).where(
        OAuthSigningKey.purpose == PURPOSE, OAuthSigningKey.retired_at.is_(None)))).scalar_one()
    nxt = (await db.execute(select(OAuthSigningKey).where(
        OAuthSigningKey.purpose == NEXT_PURPOSE, OAuthSigningKey.retired_at.is_(None)))).scalar_one_or_none()
    age = now - (_aware(active.created_at) or now)
    action = "none"
    if nxt is None and age >= timedelta(days=ROTATE_DAYS) - PREPUBLISH:
        kid, priv, pub = _generate()
        db.add(OAuthSigningKey(kid=kid, purpose=NEXT_PURPOSE, algorithm=ALGORITHM, private_pem=priv, public_pem=pub,
                               created_at=now))
        await db.commit()
        logger.info("OIDC 다음 서명키 사전 게시: kid=%s", kid)
        action = "prepublish"
    elif nxt is not None and age >= timedelta(days=ROTATE_DAYS) and now - (_aware(nxt.created_at) or now) >= PREPUBLISH:
        active.retired_at = now
        active.purpose = RETIRED_PURPOSE
        await db.flush()
        nxt.purpose = PURPOSE
        await db.commit()
        await _set_active_cache(nxt)
        logger.info("OIDC 서명키 교체: kid %s → %s", active.kid, nxt.kid)
        action = "promote"
    res = await db.execute(delete(OAuthSigningKey).where(
        OAuthSigningKey.purpose.in_((PURPOSE, RETIRED_PURPOSE)), OAuthSigningKey.retired_at.is_not(None),
        OAuthSigningKey.retired_at < now - RETAIN))
    if res.rowcount:
        logger.info("OIDC 폐기 서명키 정리: %d개", res.rowcount)
    await db.commit()
    return action


async def _next_key(db: AsyncSession) -> OAuthSigningKey | None:
    return (await db.execute(select(OAuthSigningKey).where(
        OAuthSigningKey.purpose == NEXT_PURPOSE, OAuthSigningKey.retired_at.is_(None)))).scalar_one_or_none()


async def key_status(db: AsyncSession) -> list[dict]:
    """관리 화면의 키 목록. 공개 정보만 포함한다."""
    await get_active_key(db)
    out = []
    for r in await get_all_keys(db):
        created, retired = _aware(r.created_at), _aware(r.retired_at)
        state = "retired" if retired else "next" if r.purpose == NEXT_PURPOSE else "active"
        out.append({
            "kid": r.kid, "alg": r.algorithm, "state": state,
            "created_at": created.isoformat() if created else None,
            "rotate_at": (created + timedelta(days=ROTATE_DAYS)).isoformat() if state == "active" and created else None,
            "remove_at": (retired + RETAIN).isoformat() if retired else None,
        })
    return out


async def prepublish_now(db: AsyncSession) -> OAuthSigningKey:
    """다음 키를 JWKS 에 미리 게시한다(이미 있으면 그대로 반환한다). 서명에는 계속 활성 키를 사용한다."""
    await get_active_key(db)
    if (nxt := await _next_key(db)) is not None:
        return nxt
    kid, priv, pub = _generate()
    nxt = OAuthSigningKey(kid=kid, purpose=NEXT_PURPOSE, algorithm=ALGORITHM, private_pem=priv, public_pem=pub,
                          created_at=datetime.now(timezone.utc))
    db.add(nxt)
    await db.commit()
    logger.info("OIDC 다음 서명키 사전 게시(관리자): kid=%s", kid)
    return nxt


async def promote_now(db: AsyncSession) -> OAuthSigningKey:
    """즉시 교체한다. 미리 게시한 키가 있으면 그 키로, 없으면 새 키로 교체하며 이전 키는 RETAIN 동안 JWKS 에 유지한다."""
    nxt = await _next_key(db)
    if nxt is None:
        return await rotate(db)
    for row in await get_all_keys(db):
        if row.retired_at is None and row.kid != nxt.kid:
            row.retired_at = datetime.now(timezone.utc)
            row.purpose = RETIRED_PURPOSE
    await db.flush()
    nxt.purpose = PURPOSE
    await db.commit()
    await _set_active_cache(nxt)
    logger.info("OIDC 서명키 교체(관리자): 새 kid=%s", nxt.kid)
    return nxt


async def revoke_all_now(db: AsyncSession) -> OAuthSigningKey:
    """즉시 폐기(유출 대응) — 기존 OIDC 키를 전부(활성·다음·폐기 키) 삭제하고 새 키 하나로 시작한다.

    사전 게시한 다음 키도 같은 DB 에 있으므로 함께 유출된 것으로 간주한다. 결과:
      - 발급된 액세스 토큰(최대 1시간)은 즉시 검증에 실패한다. 리프레시 토큰은 유지되므로 클라이언트는 새 토큰을 받는다.
      - JWKS 를 캐시한 RP 는 새 kid 로 재조회할 때까지 새 토큰의 검증에 실패할 수 있다.
    """
    old = await get_all_keys(db)
    for row in old:
        await db.delete(row)
    await db.flush()
    kid, priv, pub = _generate()
    new = OAuthSigningKey(kid=kid, purpose=PURPOSE, algorithm=ALGORITHM, private_pem=priv, public_pem=pub,
                          created_at=datetime.now(timezone.utc))
    db.add(new)
    await db.commit()
    await _set_active_cache(new)
    logger.warning("OIDC 서명키 즉시 폐기: 이전 키 %d개 삭제, 새 kid=%s", len(old), kid)
    return new


async def run_key_maintenance() -> None:
    """6시간마다 maintain 을 수행한다 — 단일 워커만(Redis 락). Redis 를 사용할 수 없으면 해당 회차를 생략한다."""
    from app.db.session import async_session
    while True:
        try:
            from app.chat.redis_client import get_redis
            r = await get_redis()
            if await r.set("oauth:jwks:maint", "1", nx=True, ex=3000):
                async with async_session() as db:
                    await maintain(db)
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.warning("[jwks] 서명키 정기 작업 실패: %s", e)
        await asyncio.sleep(6 * 3600)
