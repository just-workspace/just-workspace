"""서버측 세션 레지스트리 (Redis) — per-device 추적/원격 로그아웃.

로그인마다 고유 sid 를 발급하고 IP/hostname/UA/타임스탬프를 Redis 에 기록한다.
- sess:{sid}      -> JSON 세션 레코드 (TTL = 세션 수명, 슬라이딩)
- usess:{user_id} -> 해당 사용자의 sid Set (목록 조회/일괄 취소용)

get_current_user 가 매 요청마다 sid 존재를 확인한다 → 없으면(취소/만료) 401.
Redis 장애 시에는 fail-open(tv 검사만으로 통과)하여 전체 장애를 방지한다.
"""

import asyncio
import ipaddress
import json
import logging
import secrets
import socket
import time

from fastapi import Request

from app.chat.redis_client import get_redis

logger = logging.getLogger(__name__)

_SESS = "sess:"
_REVOKED = "revoked:"         # 개별 폐기 표식 — 늦게 도착한 갱신이 폐기된 세션을 되살리지 못하게 잠시 남긴다
_REVOKED_TTL = 120
_USESS = "usess:"
_TOUCH_INTERVAL = 60          # last_seen 갱신 최소 간격(초) — 매 요청 쓰기 방지
_USET_TTL = 86400 * 31        # 사용자 sid Set 최소 보존 기간 — 실제로는 그 Set 의 어떤 세션보다 오래 유지되도록 연장한다(_extend_uset)


def _bcl():
    """app.auth.backchannel — 지연 import(본 모듈의 경량 유지 목적)."""
    from app.auth import backchannel
    return backchannel


async def _close_sockets(user_id: str | None = None, sid: str | None = None, everyone: bool = False) -> None:
    """폐기된 세션·사용자의 열린 WebSocket(실시간 소켓·위키 공동편집)을 모든 워커에서 닫는다(app/realtime/ws_guard.py)."""
    try:
        from app.realtime import ws_guard
        await ws_guard.publish_revoke(user_id=user_id, sid=sid, everyone=everyone)
    except Exception as e:  # noqa: BLE001
        logger.warning("[sessions] 소켓 회수 알림 실패: %s", e)


async def _extend_uset(r, user_id: str, ttl: int) -> None:
    """usess:{user_id} 의 TTL 을 max(_USET_TTL, ttl) 이상으로 연장한다(단축하지 않는다).

    세션 레코드(sess:{sid})는 활동마다 TTL 이 연장되나(touch_session) Set 은 로그인 시에만 연장하면, 31일 넘게
    새 로그인 없이 사용되는 세션이 Set 에서 누락되어 기기 목록과 "다른 기기 모두 로그아웃"의 대상에서 빠진다.
    """
    want = max(_USET_TTL, int(ttl or 0))
    key = _USESS + user_id
    try:
        left = int(await r.ttl(key))
    except Exception:  # noqa: BLE001
        left = -1
    if left < want:         # -2: 키 없음 · -1: 만료 미설정도 포함
        await r.expire(key, want)


def client_ip(request: Request) -> str:
    """실제 클라이언트 IP — 백엔드 전체가 사용하는 단일 규칙(세션·접속 로그·감사 로그·레이트리밋).

    헤더는 **읽지 않는다.** 신뢰 경계는 앞단 계층에서 보장한다:
    - ws-nginx 는 앞단 리버스 프록시 연결일 때만 X-Real-IP 를 승격(realip)하고, 뒤로는
      X-Forwarded-For 를 그 값 하나로 **덮어써** 전달한다.
    - uvicorn 은 `--proxy-headers --forwarded-allow-ips 172.28.0.2`(ws-nginx 고정 IP)로 기동하므로
      해당 연결에서 온 XFF 만 `request.client` 에 반영한다.
    따라서 여기서 X-Real-IP/XFF 를 다시 읽으면 LAN·도커망에서 nginx 를 경유하지 않은
    요청이 헤더로 IP 를 위조할 수 있게 된다. slowapi 의
    `get_remote_address` 도 동일한 `request.client.host` 를 사용하므로 키가 자동으로 일치한다.
    """
    return request.client.host if request.client else ""


def _is_non_public(ip: str) -> bool:
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return True
    return a.is_private or a.is_loopback or a.is_link_local or a.is_unspecified


async def resolve_hostname(ip: str) -> str:
    """역방향 DNS(PTR)로 hostname 조회. 실패/사설망이면 빈 문자열. 블로킹 호출이므로 executor+타임아웃 사용.

    사설·루프백은 조회하지 않는다 — 컨테이너 /etc/hosts 의 `host.docker.internal`
    같은 내부 별칭이 세션 목록에 기기 이름으로 표시되는 것을 방지한다.
    """
    if not ip or _is_non_public(ip):
        return ""
    try:
        loop = asyncio.get_running_loop()
        res = await asyncio.wait_for(
            loop.run_in_executor(None, socket.gethostbyaddr, ip), timeout=1.5
        )
        return res[0]
    except Exception:
        return ""


async def create_session(user_id: str, ip: str, hostname: str, ua: str, ttl: int,
                         amr: list[str] | None = None, mfa_at: int | None = None, login_at: int | None = None) -> str:
    """세션 레코드 생성 후 sid 반환. Redis 장애 시 sid만 반환(레지스트리 없이 동작).

    amr 은 인증 방식(RFC 8176), mfa_at 은 마지막 2단계 인증 시각(epoch 초)이다. 이 필드가 없는 이전 레코드는
    ["pwd"] 와 "2단계 없음"으로 해석한다. login_at 은 로그인 절차를 마치고 만든 세션의 로그인 시각이다. 링크 로그인처럼 인증 없이
    이어서 만든 세션에는 없으며, 2단계 등록이 강제된 로그인에서만 사용한다(app/auth/stepup.py require_enroll_confirm).
    """
    sid = secrets.token_urlsafe(18)
    now = int(time.time())
    rec = {
        "user_id": user_id, "ip": ip, "hostname": hostname,
        "ua": ua[:300], "created": now, "last_seen": now, "ttl": ttl, "amr": list(amr or ["pwd"]),
    }
    if mfa_at:
        rec["mfa_at"] = int(mfa_at)
    if login_at:
        rec["login_at"] = int(login_at)
    try:
        r = await get_redis()
        await r.setex(_SESS + sid, ttl, json.dumps(rec))
        await r.sadd(_USESS + user_id, sid)
        await _extend_uset(r, user_id, ttl)
    except Exception as e:
        logger.warning("[sessions] create failed (fail-open): %s", e)
    return sid


async def get_session(sid: str) -> dict | None:
    """세션 레코드 조회. (None=취소/만료).  Redis 장애는 예외로 전파(호출측 fail-open 판단)."""
    r = await get_redis()
    v = await r.get(_SESS + sid)
    if not v or await r.get(_REVOKED + sid):
        return None
    return json.loads(v)


async def touch_session(sid: str, rec: dict, ip: str) -> None:
    """last_seen/ip 갱신 + TTL 슬라이딩. _TOUCH_INTERVAL 이내면 생략."""
    try:
        now = int(time.time())
        if now - int(rec.get("last_seen", 0)) < _TOUCH_INTERVAL and ip == rec.get("ip"):
            return
        rec["last_seen"] = now
        if ip:
            rec["ip"] = ip
        ttl = int(rec.get("ttl") or 86400)
        r = await get_redis()
        # 폐기·만료 뒤에는 레코드를 다시 만들지 않는다(SET XX — 키가 있을 때만 갱신)
        if await r.get(_REVOKED + sid):
            return
        if not await r.set(_SESS + sid, json.dumps(rec), ex=ttl, xx=True):
            return
        uid = rec.get("user_id")
        if uid:
            # 활동이 이어지는 세션이 sid Set 보다 오래 유지되지 않도록 Set 도 함께 연장한다
            await r.sadd(_USESS + uid, sid)
            await _extend_uset(r, uid, ttl)
    except Exception as e:
        logger.debug("[sessions] touch failed: %s", e)


async def update_session(sid: str, *, amr_add: list[str] | None = None, now: int | None = None) -> dict | None:
    """재인증 결과를 세션 레코드에 기록하고 갱신한 레코드를 반환한다.

    amr_add 가 있으면 2단계 인증(amr 추가, mfa_at 갱신), 없으면 비밀번호 재확인(reauth_at 갱신)이다.
    폐기·만료된 세션은 None 을 반환하고 레코드를 다시 만들지 않는다(SET XX). Redis 장애는 예외로 전파한다 — 재인증을
    성공으로 판정할 근거가 없다.
    """
    rec = await get_session(sid)
    if not rec:
        return None
    now = int(now or time.time())
    if amr_add:
        amr = session_amr(rec)
        rec["amr"] = amr + [a for a in dict.fromkeys(amr_add) if a not in amr]
        rec["mfa_at"] = now
    else:
        rec["reauth_at"] = now
    r = await get_redis()
    if not await r.set(_SESS + sid, json.dumps(rec), xx=True, keepttl=True):
        return None
    return rec


def session_amr(rec) -> list[str]:
    """세션 레코드의 amr. 필드가 없는 이전 레코드와 장애 표식은 ["pwd"]."""
    v = rec.get("amr") if isinstance(rec, dict) else None
    return [str(x) for x in v] if isinstance(v, list) and v else ["pwd"]


async def revoke_session(sid: str) -> bool:
    """단일 세션(기기) 원격 로그아웃."""
    try:
        r = await get_redis()
        rec = await get_session(sid)
        await r.delete(_SESS + sid)
        if rec and rec.get("user_id"):
            await r.srem(_USESS + rec["user_id"], sid)
        # 갱신 경합은 SET XX 로 차단한다. 구버전 워커에서 늦게 도착한 기록도 잠시 거부한다.
        await r.setex(_REVOKED + sid, _REVOKED_TTL, "1")
        ok = True
    except Exception as e:
        logger.warning("[sessions] revoke failed: %s", e)
        rec, ok = None, False
    # OIDC Back-Channel Logout — 해당 세션으로 로그인한 외부 RP 에도 통지한다(비동기, 실패 무시).
    await _bcl().on_session_revoked(sid, (rec or {}).get("user_id"))
    await _close_sockets(user_id=(rec or {}).get("user_id"), sid=sid)
    return ok


async def revoke_user_sessions(user_id: str) -> int:
    """해당 사용자의 레지스트리 세션 전부 삭제 (token_version 증가와 병행 사용)."""
    try:
        r = await get_redis()
        sids = await r.smembers(_USESS + user_id)
        if sids:
            await r.delete(*[_SESS + s for s in sids])
        await r.delete(_USESS + user_id)
        n = len(sids)
    except Exception as e:
        logger.warning("[sessions] revoke_user failed: %s", e)
        n = 0
    await _bcl().on_user_revoked(user_id)
    await _close_sockets(user_id=user_id)
    return n


async def revoke_all_sessions() -> int:
    """전체 레지스트리 정리 (logout-all 시 token_version 일괄 증가와 병행)."""
    try:
        r = await get_redis()
        n = 0
        async for key in r.scan_iter(match=_SESS + "*", count=500):
            await r.delete(key)
            n += 1
        async for key in r.scan_iter(match=_USESS + "*", count=500):
            await r.delete(key)
    except Exception as e:
        logger.warning("[sessions] revoke_all failed: %s", e)
        n = 0
    await _bcl().on_all_revoked()
    await _close_sockets(everyone=True)
    return n


async def list_user_sessions(user_id: str) -> list[dict]:
    """사용자의 활성 세션 목록 (IP/hostname/UA/last_seen). 만료된 sid는 set에서 정리."""
    r = await get_redis()
    sids = await r.smembers(_USESS + user_id)
    out: list[dict] = []
    stale: list[str] = []
    for sid in sids:
        rec = await get_session(sid)
        if rec:
            out.append({**rec, "sid": sid})
        else:
            stale.append(sid)
    if stale:
        await r.srem(_USESS + user_id, *stale)
    out.sort(key=lambda x: x.get("last_seen", 0), reverse=True)
    return out
