"""받은 메일 필터 규칙 — 조건 판정과 적용 대상 규칙 조회.

규칙은 두 경로에서 적용된다.
- 자동 적용: 메일 폴러(app/mail/poller.py)가 받은편지함에 새로 도착한 메일에 폴링 주기마다 적용한다.
- 수동 적용: 설정 화면의 '지금 적용'(POST /api/mail/filters/apply)이 받은편지함 최근 메일에 적용한다.

규칙의 account_id 가 비어 있으면 그 사용자의 모든 계정에, 값이 있으면 그 계정에만 적용한다.
"""
from __future__ import annotations

from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models import MailFilterRule


def _addr_texts(addrs) -> list[str]:
    out = []
    for a in addrs or []:
        if isinstance(a, dict):
            out.append((a.get("email") or "").lower() + " " + (a.get("name") or "").lower())
    return out


def match_rule(rule: MailFilterRule, msg: dict) -> bool:
    """메일 요약(dict)이 규칙 조건에 해당하는지 판정한다."""
    val = (rule.value or "").lower()
    if not val:
        return False
    from_addrs = msg.get("from_") or msg.get("from") or []
    to_addrs = msg.get("to") or []
    targets: list[str] = []
    if rule.field == "from":
        targets = _addr_texts(from_addrs)
    elif rule.field == "to":
        targets = _addr_texts(to_addrs)
    elif rule.field == "subject":
        targets = [(msg.get("subject") or "").lower()]
    elif rule.field == "any":
        targets = [*_addr_texts(from_addrs), *_addr_texts(to_addrs), (msg.get("subject") or "").lower()]

    for t in targets:
        if rule.match_type == "contains" and val in t:
            return True
        if rule.match_type == "equals" and val == t.strip():
            return True
        if rule.match_type == "starts_with" and t.strip().startswith(val):
            return True
    return False


async def active_rules(db: AsyncSession, user_id: str, account_id: str | None) -> list[MailFilterRule]:
    """이 계정에 적용할 활성 규칙(우선순위 순). 계정을 지정한 규칙은 그 계정에만 적용한다."""
    cond = [MailFilterRule.user_id == user_id, MailFilterRule.is_active == True]  # noqa: E712
    if account_id:
        cond.append(or_(MailFilterRule.account_id.is_(None), MailFilterRule.account_id == "",
                        MailFilterRule.account_id == account_id))
    else:
        cond.append(or_(MailFilterRule.account_id.is_(None), MailFilterRule.account_id == ""))
    res = await db.execute(
        select(MailFilterRule).where(*cond).order_by(MailFilterRule.priority, MailFilterRule.created_at)
    )
    return list(res.scalars().all())


def first_match(rules: list[MailFilterRule], msg: dict) -> MailFilterRule | None:
    """조건에 해당하는 첫 규칙(우선순위 순)."""
    for rule in rules:
        if (rule.action or "move") == "move" and rule.target_folder and match_rule(rule, msg):
            return rule
    return None
