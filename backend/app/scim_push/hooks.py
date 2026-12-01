"""사용자·그룹 변경 → SCIM 즉시 동기화 표시.

사용자 생성·수정·정지·삭제와 그룹·구성원 변경은 관리 API·가입 승인·LDAP 동기화·일괄 처리 등 여러 곳에서
일어난다. 호출부마다 훅을 심는 대신 SQLAlchemy 세션 이벤트 한 곳에서 잡는다.

  * before_flush — 새로 추가·삭제된 User·Group·GroupMember, 또는 SCIM 에 나가는 열
    (username·email·display_name·is_active·suspended_at, 그룹 name)이 바뀐 객체가 있으면 세션에 표시한다.
    마지막 로그인 시각 같은 무관한 변경은 무시한다.
  * do_orm_execute — ORM update()/delete() 문이 위 모델을 대상으로 하면 표시한다(일괄 정지·삭제).
  * after_commit — 표시가 있으면 Redis 에 scim:dirty 를 남긴다. 주기 루프가 20초 안에 집어 실행한다.
  * 롤백 때 표시를 버리지 않는다. 표시가 남아 불필요한 동기화가 한 번 돌아도 해시 비교로 전송은 생략된다.

text() 로 직접 쓴 SQL 은 잡지 못한다. 그런 변경은 15분 주기 대조가 맞춘다.
훅 실패는 본 동작에 영향을 주지 않는다(로그만 남긴다).
"""
from __future__ import annotations

import asyncio
import logging

from sqlalchemy import event, inspect
from sqlalchemy.orm import Session

from app.db.models import User
from app.groups.models import Group, GroupMember

logger = logging.getLogger(__name__)

_FLAG = "scim_dirty"
_USER_ATTRS = ("username", "email", "display_name", "is_active", "suspended_at")
_installed = False
_pending: set[asyncio.Task] = set()


def _changed(obj, attrs) -> bool:
    try:
        st = inspect(obj)
        return any(st.attrs[a].history.has_changes() for a in attrs)
    except Exception:  # noqa: BLE001
        return True


def _relevant_dirty(obj) -> bool:
    if isinstance(obj, User):
        return _changed(obj, _USER_ATTRS)
    if isinstance(obj, Group):
        return _changed(obj, ("name",))
    if isinstance(obj, GroupMember):
        return _changed(obj, ("group_id", "user_id"))
    return False


def _before_flush(session: Session, _ctx, _instances) -> None:
    if session.info.get(_FLAG):
        return
    for obj in session.new:
        if isinstance(obj, (User, Group, GroupMember)):
            session.info[_FLAG] = True
            return
    for obj in session.deleted:
        if isinstance(obj, (User, Group, GroupMember)):
            session.info[_FLAG] = True
            return
    for obj in session.dirty:
        if _relevant_dirty(obj):
            session.info[_FLAG] = True
            return


def _do_orm_execute(state) -> None:
    try:
        if not (state.is_update or state.is_delete):
            return
        for mapper in state.all_mappers:
            if mapper.class_ in (User, Group, GroupMember):
                state.session.info[_FLAG] = True
                return
    except Exception:  # noqa: BLE001
        pass


async def _mark() -> None:
    try:
        from app.scim_push.engine import request_sync
        await request_sync(None)
    except Exception as e:  # noqa: BLE001
        logger.debug("[scim] 변경 표시 실패: %s", e)


def _after_commit(session: Session) -> None:
    if not session.info.pop(_FLAG, False):
        return
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        return
    task = loop.create_task(_mark())
    _pending.add(task)
    task.add_done_callback(_pending.discard)


def install() -> None:
    """주기 루프(engine.run_scim_loop)가 기동 시 한 번 호출한다. 테스트는 lifespan 을 거치지 않으므로 기본으로 설치되지 않는다."""
    global _installed
    if _installed:
        return
    event.listen(Session, "before_flush", _before_flush)
    event.listen(Session, "do_orm_execute", _do_orm_execute)
    event.listen(Session, "after_commit", _after_commit)
    _installed = True


def uninstall() -> None:
    global _installed
    if not _installed:
        return
    event.remove(Session, "before_flush", _before_flush)
    event.remove(Session, "do_orm_execute", _do_orm_execute)
    event.remove(Session, "after_commit", _after_commit)
    _installed = False
