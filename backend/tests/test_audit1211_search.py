"""감사 1211 — 통합 검색의 권한 경계(#105 #107 #108) 재발 방지 테스트."""
from __future__ import annotations

import pytest

from app.db.models import Board, Post, SystemSetting, TaskDB, WikiPage, WikiSpace
from app.groups.models import Group, GroupMember, ModuleGrant
from app.search.router import global_search
from tests.chat22_fixtures import db, events, u  # noqa: F401


@pytest.mark.asyncio
async def test_owned_private_space_is_searchable(db, events):
    """위키 화면과 동일한 기준 — 소유한 비공개 스페이스는 멤버 행이 없어도 검색된다. 타인의 비공개는 제외한다."""
    db.add(WikiSpace(id="sp-o", name="팀", slug="team", owner_id="alice", visibility="private"))
    await db.commit()
    db.add(WikiPage(id="w-o", space_id="sp-o", title="방화벽 절차", slug="fw", content="정책 설치", author_id="alice"))
    await db.commit()
    assert (await global_search(q="방화벽", modules="wiki", user=await u(db, "alice"), db=db))["total"] == 1
    assert (await global_search(q="방화벽", modules="wiki", user=await u(db, "bob"), db=db))["total"] == 0


@pytest.mark.asyncio
async def test_assigned_task_is_searchable(db, events):
    db.add_all([TaskDB(id="t-own", user_id="alice", title="라우터 교체", status="todo"),
                TaskDB(id="t-asg", user_id="carol", assignee_id="alice", title="라우터 점검", status="todo"),
                TaskDB(id="t-oth", user_id="carol", title="라우터 폐기", status="todo")])
    await db.commit()
    out = await global_search(q="라우터", modules="tasks", user=await u(db, "alice"), db=db)
    assert {r["id"] for r in out["results"]} == {"t-own", "t-asg"}


@pytest.mark.asyncio
async def test_search_respects_group_restriction(db, events):
    db.add(Board(id="b1", name="공지", slug="notice"))
    await db.commit()
    db.add(Post(id="p1", board_id="b1", author_id="alice", title="점검 공지", content="야간 점검"))
    db.add(Group(id="g2", name="staff"))
    await db.commit()
    bob, root = await u(db, "bob"), await u(db, "root")

    async def total(user):
        return (await global_search(q="점검", modules="board", user=user, db=db))["total"]

    assert await total(bob) == 1
    db.add(ModuleGrant(group_id="g2", module_id="board"))
    await db.commit()
    assert await total(bob) == 0 and await total(root) == 1
    db.add(GroupMember(group_id="g2", user_id="bob"))
    await db.commit()
    assert await total(bob) == 1
    # 허용 그룹이 없는 제한 상태(#65)도 동일하게 적용한다
    from sqlalchemy import delete
    await db.execute(delete(ModuleGrant))
    db.add(SystemSetting(key="module.board.restricted", value="true"))
    await db.commit()
    assert await total(bob) == 0 and await total(root) == 1
