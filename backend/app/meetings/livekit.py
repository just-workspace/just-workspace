"""LiveKit API client wrapper."""

import hashlib
import hmac
import logging
import secrets
from datetime import timedelta

from livekit import api

from app.config import get_settings

settings = get_settings()
logger = logging.getLogger(__name__)


def _ttl(minutes: int) -> timedelta:
    return timedelta(minutes=min(360, max(5, int(minutes))))


# 입장 토큰 유효 시간. 입장 이후에는 LiveKit 서버가 연결 중인 클라이언트의 토큰을 갱신하므로 회의 길이와 무관하다.
# 이 시간은 "토큰 수신 후 입장(또는 연결 종료 후 재입장)이 가능한 기간"이다. 자체 호스팅 LiveKit 은 발급된 토큰을
# 취소하지 못하므로(RemoveParticipant 의 revoke_token_ts 는 1.14.1 에서 효과가 없음을 확인), 내보낸 사용자가 이미 받은
# 토큰으로 재입장할 수 있는 기간이기도 하다. 로그인 사용자의 재입장은 프런트(useMeetings._tryRejoin)가 토큰을 새로
# 발급받아 수행한다(멤버십·초대 재검사). 손님은 재발급 경로가 없어 별도로 길게 유지한다.
TOKEN_TTL = _ttl(settings.livekit_token_ttl_minutes)
GUEST_TOKEN_TTL = _ttl(settings.livekit_guest_token_ttl_minutes)


def is_configured() -> bool:
    return bool(settings.livekit_api_key and settings.livekit_api_secret)


def get_ws_url() -> str:
    """브라우저가 접속할 공개 WebSocket URL."""
    if settings.livekit_ws_url:
        return settings.livekit_ws_url
    url = settings.app_url.rstrip("/")
    if url.startswith("https://"):
        return url.replace("https://", "wss://", 1) + "/livekit/"
    return url.replace("http://", "ws://", 1) + "/livekit/"


def session_identity(user_id: str) -> str:
    """로그인 사용자의 LiveKit identity — 사용자명을 노출하지 않는 불투명 값 + 세션별로 상이한 접미부.

    identity 는 다른 참가자에게 그대로 노출된다(SDK participant.identity). 사용자명을 포함하면
    회의에 참가한 외부 게스트에게 계정 이름이 노출된다. 표시 이름은 name 으로 별도 전달한다.
    접미부를 세션별로 변경하는 이유는 동일 사용자가 탭·기기 2개로 입장할 때 DUPLICATE_IDENTITY 로
    상호 퇴장시키는 것을 방지하기 위함이다(기존과 동일).
    """
    return f"{identity_prefix(user_id)}{secrets.token_hex(3)}"


def identity_prefix(user_id: str) -> str:
    """해당 사용자의 모든 세션 identity 가 공유하는 접두부 — 참가자 목록에서 사용자를 찾을 때(내보내기) 사용한다."""
    digest = hmac.new(settings.secret_key.encode(), f"lk-identity:{user_id}".encode(), hashlib.sha256)
    return f"u-{digest.hexdigest()[:12]}-"


def generate_token(room: str, identity: str, name: str = "", ttl: timedelta | None = None) -> str:
    token = (
        api.AccessToken(settings.livekit_api_key, settings.livekit_api_secret)
        .with_identity(identity)
        .with_name(name or identity)
        .with_ttl(ttl or TOKEN_TTL)
        .with_grants(
            api.VideoGrants(
                room_join=True,
                room=room,
                # 이 토큰으로는 방을 생성하거나 관리할 수 없다(서버 API 권한). 채널 통화의 방
                # 자동 생성은 입장 시 LiveKit 서버 설정(auto_create)이 수행하므로 무관하다.
                room_create=False,
                room_admin=False,
                can_publish=True,
                can_subscribe=True,
                can_publish_data=True,
            )
        )
        .to_jwt()
    )
    return token


def _get_api() -> api.LiveKitAPI:
    return api.LiveKitAPI(
        settings.livekit_url,
        api_key=settings.livekit_api_key,
        api_secret=settings.livekit_api_secret,
    )


async def create_room(
    name: str,
    empty_timeout: int = 300,
    max_participants: int = 10,
) -> dict:
    lk = _get_api()
    try:
        room = await lk.room.create_room(
            api.CreateRoomRequest(
                name=name,
                empty_timeout=empty_timeout,
                max_participants=max_participants,
            )
        )
        return {
            "name": room.name,
            "num_participants": room.num_participants,
            "max_participants": room.max_participants,
            "creation_time": room.creation_time,
        }
    finally:
        await lk.aclose()


async def list_rooms() -> list[dict]:
    lk = _get_api()
    try:
        resp = await lk.room.list_rooms(api.ListRoomsRequest())
        return [
            {
                "name": r.name,
                "num_participants": r.num_participants,
                "max_participants": r.max_participants,
                "creation_time": r.creation_time,
            }
            for r in resp.rooms
        ]
    finally:
        await lk.aclose()


async def delete_room(name: str) -> None:
    """LiveKit 방을 닫는다. 입장자가 없어 이미 존재하지 않는 방(not_found)은 삭제된 것으로 간주한다."""
    lk = _get_api()
    try:
        await lk.room.delete_room(api.DeleteRoomRequest(room=name))
    except Exception as e:  # twirp ServerError(code=not_found)
        if getattr(e, "code", None) == "not_found" or "does not exist" in str(e):
            return
        raise
    finally:
        await lk.aclose()


async def list_participants(room: str) -> list[dict]:
    lk = _get_api()
    try:
        resp = await lk.room.list_participants(
            api.ListParticipantsRequest(room=room)
        )
        return [
            {
                "identity": p.identity,
                "name": p.name,
                "joined_at": p.joined_at,
                # 마이크 트랙의 음소거 여부(음성 채널 presence 의 fallback — 클라이언트 보고가 없는 경우)
                "mic_muted": _mic_muted(p),
            }
            for p in resp.participants
        ]
    finally:
        await lk.aclose()


def _not_found(e: Exception) -> bool:
    return getattr(e, "code", None) == "not_found" or "not found" in str(e).lower() or "does not exist" in str(e)


async def remove_participant(room: str, identity: str) -> bool:
    """참가자 1명을 방에서 내보낸다(연결 종료). 이미 없으면 False."""
    lk = _get_api()
    try:
        await lk.room.remove_participant(api.RoomParticipantIdentity(room=room, identity=identity))
        return True
    except Exception as e:
        if _not_found(e):
            return False
        raise
    finally:
        await lk.aclose()


async def kick_user(room: str, user_id: str) -> int:
    """해당 방에서 이 사용자의 모든 세션(탭·기기)을 내보내고 그 수를 반환한다. 방이 없으면 0.
    예외를 발생시키지 않는다 — 호출하는 처리(멤버 제거·정지)는 이미 완료된 상태이다."""
    if not is_configured():
        return 0
    prefix = identity_prefix(user_id)
    try:
        parts = await list_participants(room)
    except Exception as e:  # noqa: BLE001
        if not _not_found(e):
            logger.warning("통화 참가자 조회 실패 — 내보내기를 생략합니다(%s): %s", room, e)
        return 0
    n = 0
    for p in parts:
        ident = str(p.get("identity") or "")
        if not ident.startswith(prefix):
            continue
        try:
            n += bool(await remove_participant(room, ident))
        except Exception as e:  # noqa: BLE001
            logger.warning("통화 참가자 내보내기 실패(%s): %s", room, e)
    return n


async def kick_user_everywhere(user_id: str) -> int:
    """모든 방에서 이 사용자를 내보내고 그 수를 반환한다(계정 정지·삭제). 실패는 기록만 한다."""
    if not is_configured():
        return 0
    try:
        rooms = await list_rooms()
    except Exception as e:  # noqa: BLE001
        logger.warning("통화 목록 조회 실패 — 정지된 사용자의 내보내기를 생략합니다: %s", e)
        return 0
    n = 0
    for r in rooms:
        # 참가자 수는 LiveKit 이 지연 갱신한다 — 방금 입장한 방이 0 으로 집계될 수 있으므로 모든 방을 확인한다
        n += await kick_user(r["name"], user_id)
    return n


_bg_tasks: set = set()


def kick_user_everywhere_soon(user_id: str) -> None:
    """요청을 지연시키지 않도록 kick_user_everywhere 를 백그라운드에서 실행한다(이벤트 루프가 없으면 생략)."""
    import asyncio

    if not is_configured():
        return

    async def _run():
        try:
            n = await kick_user_everywhere(user_id)
            if n:
                logger.info("정지·삭제된 사용자 %s 를 통화에서 내보냈습니다(연결 %d건)", user_id, n)
        except Exception as e:  # noqa: BLE001
            logger.warning("통화 내보내기 실패(%s): %s", user_id, e)

    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    # 이벤트 루프는 태스크를 약한 참조로만 보유하므로 완료될 때까지 강한 참조를 유지한다
    task = loop.create_task(_run())
    _bg_tasks.add(task)
    task.add_done_callback(_bg_tasks.discard)


def _mic_muted(p) -> bool:
    """참가자의 마이크(source MICROPHONE) 오디오 트랙이 전부 음소거인지 여부. 마이크 트랙이 없으면 True(오디오 미송신)."""
    # livekit.protocol.models.TrackSource: UNKNOWN 0 · CAMERA 1 · MICROPHONE 2 · SCREEN_SHARE 3 · SCREEN_SHARE_AUDIO 4
    mic_source = int(getattr(getattr(api, "TrackSource", None), "MICROPHONE", 2))
    try:
        mics = [t for t in getattr(p, "tracks", []) if int(getattr(t, "source", 0)) == mic_source]
    except Exception:
        return False
    if not mics:
        return True
    return all(bool(getattr(t, "muted", False)) for t in mics)


# ─── Egress (회의 녹화) — egress 컨테이너가 /out 볼륨에 mp4 저장 ───

async def start_recording(room: str) -> dict:
    """룸 컴포지트 녹화 시작. egress 컨테이너의 /out(=egress-out 볼륨)에 mp4 저장."""
    import time as _t
    ts = _t.strftime("%Y%m%d-%H%M%S")
    filename = f"{room}_{ts}.mp4"
    lk = _get_api()
    try:
        info = await lk.egress.start_room_composite_egress(
            api.RoomCompositeEgressRequest(
                room_name=room,
                layout="grid",
                file_outputs=[api.EncodedFileOutput(filepath=f"/out/{filename}")],
            )
        )
        return {"egress_id": info.egress_id, "filename": filename}
    finally:
        await lk.aclose()


async def stop_recording(egress_id: str) -> dict:
    lk = _get_api()
    try:
        info = await lk.egress.stop_egress(api.StopEgressRequest(egress_id=egress_id))
        return {"egress_id": egress_id, "status": int(info.status)}
    finally:
        await lk.aclose()
