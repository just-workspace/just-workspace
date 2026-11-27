"""초대 링크로 들어온 호스트·초대 대상 — 진입 경로와 무관하게 게스트 참가 신청 절차를 적용하지 않는다.

1.0.0 에서는 호스트가 참가 링크(/meetings/join/{token})로 들어오면 게스트와 동일하게 참가 신청·대기실·비밀번호 절차가
적용되었다. 목록의 [참여]는 토큰 발급(/token)으로 즉시 입장한다. 현재 판정 기준은 create_token 과 동일하다.

- 방 정보 조회(get_join_info)가 member_access("host" | "invited")를 반환한다 — 입장 화면은 회의 화면으로 전환한다
- 참가 신청(submit_join_request)은 신청을 만들지 않고 status "member" 를 반환한다(호스트 알림·대기 없음)
- 초대받지 않은 로그인 사용자·손님은 기존 절차 그대로(대기실·비밀번호)
"""

from app.meetings import router as mr
from app.meetings import store
from app.meetings.schemas import JoinRequestCreate, TokenRequest
from tests.test_meetings_store_db import _create, _u, env  # noqa: F401  (픽스처 재사용)


async def test_join_info_marks_host_and_invitee(env):
    info = await _create(env, password="4454")
    assert (await mr.get_join_info(info.share_token, link_uid="alice")).member_access == "host"
    assert (await mr.get_join_info(info.share_token, link_uid="bob")).member_access == "invited"
    assert (await mr.get_join_info(info.share_token, link_uid="carol")).member_access is None
    assert (await mr.get_join_info(info.share_token, link_uid=None)).member_access is None
    # 라우터 밖 직접 호출(Depends 객체 전달) — 손님으로 간주
    assert (await mr.get_join_info(info.share_token)).member_access is None


async def test_host_request_via_link_skips_waiting_room_and_password(env):
    info = await _create(env, password="4454")              # 대기실 활성 + 비밀번호
    res = await mr.submit_join_request(info.share_token, JoinRequestCreate(nickname="Alice"), link_uid="alice")
    assert res.status == "member" and res.room == "kickoff" and res.token is None
    assert await store.get_pending_requests("kickoff") == []
    # 이후 회의 화면의 토큰 발급은 목록 [참여]와 동일하게 호스트로 성립
    tok = await mr.create_token(TokenRequest(room="kickoff"), user=await _u(env, "alice"), db=env["db"])
    assert tok.is_host and tok.token


async def test_invitee_request_via_link_skips_guest_flow(env):
    info = await _create(env)
    res = await mr.submit_join_request(info.share_token, JoinRequestCreate(nickname="Bob"), link_uid="bob")
    assert res.status == "member" and res.room == "kickoff"
    assert await store.get_pending_requests("kickoff") == []


async def test_uninvited_and_anonymous_keep_guest_flow(env):
    info = await _create(env)
    carol = await mr.submit_join_request(info.share_token, JoinRequestCreate(nickname="Carol"), link_uid="carol")
    assert carol.status == "pending" and carol.request_id
    guest = await mr.submit_join_request(info.share_token, JoinRequestCreate(nickname="손님"))
    assert guest.status == "pending"
    assert len(await store.get_pending_requests("kickoff")) == 2


async def test_inactive_host_account_is_not_member(env):
    info = await _create(env)
    alice = await _u(env, "alice")
    alice.is_active = False
    await env["db"].commit()
    assert (await mr.get_join_info(info.share_token, link_uid="alice")).member_access is None


async def test_closed_meeting_invitee_is_not_member(env):
    from app.db.models import MeetingDB

    info = await _create(env)
    row = await env["db"].get(MeetingDB, info.meeting_id)
    row.status = "cancelled"
    await env["db"].commit()
    # 메타(Redis)는 잔존 — 초대 대상 판정은 create_token 과 동일하게 유효한 회의에만 성립
    assert (await mr.get_join_info(info.share_token, link_uid="bob")).member_access is None
