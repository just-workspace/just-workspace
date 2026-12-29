"""초안의 답장 원문과 발신 계정 — 다시 열어 발송해도 같은 대화와 같은 계정을 사용한다."""

import pytest

from app.mail import router as mail_router
from app.mail.schemas import DraftSave
from tests.test_mail_threads_filters import _seed_user, mail_env  # noqa: F401 (픽스처 재사용)


@pytest.mark.asyncio
async def test_draft_keeps_reply_source_and_account(db_session):
    user = await _seed_user(db_session)
    res = await mail_router.save_draft(
        body=DraftSave(account_id="acc-1", subject="Re: 견적", body_text="네",
                       reply_message_id="<abc@ex.com>", reply_mailbox_id="INBOX", reply_mode="replyAll"),
        user=user, db=db_session,
    )
    assert res.account_id == "acc-1" and res.reply_message_id == "<abc@ex.com>"
    assert res.reply_mailbox_id == "INBOX" and res.reply_mode == "replyAll"
    # 원문 항목 없이 저장해도(구버전 화면) 연결을 유지한다
    res2 = await mail_router.save_draft(body=DraftSave(id=res.id, subject="Re: 견적", body_text="네, 확인"),
                                        user=user, db=db_session)
    assert res2.reply_message_id == "<abc@ex.com>" and res2.reply_mode == "replyAll"
    got = await mail_router.get_draft(draft_id=res.id, user=user, db=db_session)
    assert got.reply_message_id == "<abc@ex.com>" and got.reply_mailbox_id == "INBOX"
    # 빈 값을 전송하면 삭제한다
    res3 = await mail_router.save_draft(body=DraftSave(id=res.id, reply_message_id=None, reply_mode=None),
                                        user=user, db=db_session)
    assert res3.reply_message_id is None and res3.reply_mode is None
