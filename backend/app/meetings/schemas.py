import re
from email.utils import getaddresses
from typing import Literal

from pydantic import BaseModel, Field, field_validator

# 시스템이 사용하는 방 이름 접두 — 채널·DM 통화(chan-<채널id>)·음성 채널(voice-<채널id>, app/chat/voice.py).
# 사용자가 생성하는 회의에는 사용할 수 없다. voice- 가 누락되어 있던 기간에는 해당 이름으로 회의를 생성하여 호스트가 되면
# 멤버가 아닌 음성 채널 방의 토큰을 발급받을 수 있었다.
CHANNEL_CALL_PREFIX = "chan-"
RESERVED_ROOM_PREFIXES = (CHANNEL_CALL_PREFIX, "voice-")


def is_reserved_room_name(name: str | None) -> bool:
    n = (name or "").strip().lower()
    return any(n.startswith(p) for p in RESERVED_ROOM_PREFIXES)


def is_channel_call_room(name: str | None) -> bool:
    """채널·DM 통화 방(chan-<채널id>) 여부 — 예약 이름 중 회의 API 가 멤버에게 허용하는 것은 이것뿐이다."""
    return (name or "").startswith(CHANNEL_CALL_PREFIX)


def validate_room_name(name: str) -> str:
    n = (name or "").strip()
    if not n or len(n) > 100:
        raise ValueError("회의 이름은 1~100자여야 합니다")
    if any(ord(c) < 32 or ord(c) == 127 for c in n) or any(c in n for c in "/\\"):
        raise ValueError("회의 이름에 사용할 수 없는 문자가 있습니다")
    if n in (".", "..") or is_reserved_room_name(n):
        raise ValueError("이 이름은 회의 이름으로 사용할 수 없습니다")
    return n


# ─── 참가자 초대 ───

# 요청당 초대 대상 수 상한. 시스템 발신 주소로 대량 메일을 발송하는 수단이 되지 않도록 한다.
# 하루 단위 외부 초대 메일 상한은 system_settings 'meetings.invite_external_daily_limit'(router 참고).
MAX_INVITEES_PER_REQUEST = 100

# 초대 주소 — 수신자가 하나인 주소(local@domain)만 허용한다. 쉼표·세미콜론·꺾쇠·따옴표·공백·제어문자를 거부하여
# To 머리글 하나에 여러 수신자를 지정하는 주입(요청당·하루 상한 우회)을 차단한다.
_INVITE_EMAIL_RE = re.compile(r"^[^\s@,;<>()\[\]\\:\"]{1,64}@[^\s@,;<>()\[\]\\:\"]{1,190}$")


def validate_invite_email(v: str | None) -> str | None:
    """초대 주소가 단일 주소인지 검사. 빈 값은 None."""
    if v is None:
        return None
    s = v.strip()
    if not s:
        return None
    if len(s) > 254 or any(ord(c) < 32 or ord(c) == 127 for c in s) or not _INVITE_EMAIL_RE.match(s):
        raise ValueError("초대 주소 형식이 올바르지 않습니다(주소 하나만 입력할 수 있습니다)")
    parsed = getaddresses([s])
    if len(parsed) != 1 or parsed[0][1] != s:
        raise ValueError("초대 주소 형식이 올바르지 않습니다(주소 하나만 입력할 수 있습니다)")
    return s


class InviteeItem(BaseModel):
    type: Literal["internal", "external"]
    user_id: str | None = Field(default=None, max_length=36)
    username: str | None = Field(default=None, max_length=150)
    display_name: str | None = Field(default=None, max_length=255)
    email: str | None = None  # external 인 경우

    @field_validator("email")
    @classmethod
    def _email_single(cls, v: str | None) -> str | None:
        return validate_invite_email(v)


# ─── 인증 사용자 (로비) ───

class RoomCreate(BaseModel):
    name: str

    @field_validator("name")
    @classmethod
    def _name_ok(cls, v: str) -> str:
        return validate_room_name(v)
    max_participants: int = 10
    # 설정하면 게스트가 비밀번호로 호스트 승인 없이 즉시 입장한다
    password: str | None = Field(default=None, min_length=1, max_length=64)
    invitees: list[InviteeItem] = Field(default_factory=list, max_length=MAX_INVITEES_PER_REQUEST)
    scheduled_at: str | None = None  # ISO 8601 (없으면 즉시)
    duration_minutes: int = 60
    # 대기실 — 비활성화하면 비밀번호 없는 방은 링크만으로 즉시 입장(기본 활성화 = 기존 동작)
    waiting_room: bool = True
    description: str | None = Field(default=None, max_length=5000)
    # 예약 시각이 있으면 호스트 캘린더에도 일정을 생성한다
    add_to_calendar: bool = True
    # 채널 연결(채널 탭 "회의"). 본인이 멤버인 채널만 가능
    channel_id: str | None = None


class RoomInfo(BaseModel):
    name: str
    num_participants: int
    max_participants: int
    creation_time: int
    share_token: str = ""
    is_host: bool = False
    pending_count: int = 0
    has_password: bool = False
    # 목록 "호스트 이름"·예정/진행 중/지난 분류용. 예약 없이 생성한 방은 scheduled_at 이 없다.
    host_name: str = ""
    scheduled_at: str | None = None
    duration_minutes: int | None = None
    # ── DB 회의 저장소(예약 회의) — 기존 Redis 전용 방은 meeting_id 가 없다 ──
    meeting_id: str | None = None
    # live(진행 중, LiveKit 에 방이 있음) | scheduled(예정) | ended(지난) | cancelled
    status: str = "live"
    title: str = ""
    description: str | None = None
    waiting_room: bool = True
    # 초대 대상으로서의 본인 응답(pending/accepted/declined/tentative). 호스트·비초대 대상이면 None
    my_response: str | None = None
    invitee_count: int = 0
    accepted_count: int = 0
    started_at: str | None = None
    ended_at: str | None = None


class RoomListResponse(BaseModel):
    rooms: list[RoomInfo]


class TokenRequest(BaseModel):
    room: str


class TokenResponse(BaseModel):
    token: str
    livekit_url: str
    is_host: bool = False   # 발급 경로가 호스트 직접 참여였는지 여부 — 프런트가 녹화/대기실 UI 판정에 사용


class ParticipantInfo(BaseModel):
    identity: str
    name: str
    joined_at: int


# ─── 공유링크 (외부인) ───

class JoinRoomInfo(BaseModel):
    name: str
    host_name: str
    num_participants: int
    max_participants: int
    requires_password: bool = False
    # 초대 입장 화면 "오늘 15:00–16:00"
    scheduled_at: str | None = None
    duration_minutes: int | None = None
    # 대기실이 비활성화되어 있으면 승인 없이 즉시 입장한다(입장 화면 문구용)
    waiting_room: bool = True
    # 회의에 묶인 채팅 채널 이름(회의 종료 화면 "공유된 파일과 채팅은 #채널에 남아 있습니다") — 없으면 None
    channel_name: str | None = None
    # 로그인 사용자가 이 회의의 호스트·초대 대상이면 "host" | "invited" — 게스트 절차 없이 회의 화면으로 입장한다
    member_access: str | None = None


class JoinNotifyHost(BaseModel):
    """만료된 초대 링크 화면의 "호스트에게 알리기" — 게스트 이름(선택)."""
    nickname: str | None = None


class JoinRequestCreate(BaseModel):
    nickname: str
    password: str | None = None


class JoinRequestResponse(BaseModel):
    request_id: str
    # 비밀번호가 일치하면 승인 대기 없이 이 응답에 토큰이 즉시 포함된다
    status: str = "pending"
    token: str | None = None
    livekit_url: str | None = None
    # status "member"(호스트·초대 대상) — 신청을 만들지 않고 이 방의 회의 화면으로 전환한다
    room: str | None = None


class JoinRequestStatus(BaseModel):
    status: str  # pending | approved | denied
    token: str | None = None
    livekit_url: str | None = None


# ─── 호스트 — 참가 신청 관리 ───

class PendingRequest(BaseModel):
    id: str
    nickname: str
    created_at: float


class MeetingSummary(BaseModel):
    """회의 종료 화면 "이번 회의" 카드의 서버 측 값.

    참가자 수·채팅 수는 서버에 참석 기록이 없어 회의를 표시한 화면에서 집계한다 — 여기는 회의 자체의 정보만 포함한다.
    """
    name: str
    title: str
    host_name: str = ""
    is_host: bool = False
    # 회의에 연결된 채팅 채널(채널 통화·채널에서 예약한 회의) — [회의 채팅 보기]. DM 이면 이름은 비워 둔다
    chat_channel_id: str | None = None
    channel_name: str | None = None
    # 호스트 캘린더 일정 id — 호스트에게만 [캘린더 일정] 표시
    calendar_event_id: str | None = None
    scheduled_at: str | None = None
    started_at: str | None = None
    ended_at: str | None = None


# ─── 회의 저장소 — 수정·참석 응답·상세 ───

class RoomUpdate(BaseModel):
    """호스트의 회의 수정. 전송한 필드만 변경된다."""
    title: str | None = Field(default=None, max_length=255)
    description: str | None = Field(default=None, max_length=5000)
    scheduled_at: str | None = None
    duration_minutes: int | None = Field(default=None, ge=1, le=24 * 60)
    # 빈 문자열이면 비밀번호 해제
    password: str | None = Field(default=None, max_length=64)
    waiting_room: bool | None = None
    max_participants: int | None = Field(default=None, ge=1, le=500)
    add_invitees: list[InviteeItem] = Field(default_factory=list, max_length=MAX_INVITEES_PER_REQUEST)
    remove_invitee_ids: list[str] = []


class RsvpRequest(BaseModel):
    response: str  # accepted | declined | tentative


class InviteeInfo(BaseModel):
    id: str
    user_id: str | None = None
    email: str | None = None
    display_name: str = ""
    response: str = "pending"
    responded_at: str | None = None


class MeetingDetail(RoomInfo):
    invitees: list[InviteeInfo] = []
    join_url: str = ""
