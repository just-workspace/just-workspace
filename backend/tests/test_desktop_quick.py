"""데스크톱 앱 — 퀵런처 답 길이 · 긴 작업 완료 알림 정보(job)."""
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from app.ai import artifacts as arts
from app.ai import router as ai_router
from app.notifications import service as notif


def test_answer_length_hint_appends_to_system():
    assert ai_router.with_answer_length(None, None) is None
    assert ai_router.with_answer_length("지침", None) == "지침"
    short = ai_router.with_answer_length("지침", "short")
    assert short.startswith("지침\n\n") and "짧게" in short
    assert "자세히" in ai_router.with_answer_length(None, "long")
    # 모르는 값은 무시
    assert ai_router.with_answer_length("지침", "huge") == "지침"


def test_chat_request_accepts_only_known_lengths():
    assert ai_router.ChatRequest(content="x").answer_length is None
    assert ai_router.ChatRequest(content="x", answer_length="short").answer_length == "short"
    with pytest.raises(Exception):
        ai_router.ChatRequest(content="x", answer_length="medium")


def test_clean_job_sanitizes():
    assert notif.clean_job(None) is None
    assert notif.clean_job("x") is None
    j = notif.clean_job({"kind": "docs", "duration_s": 134.26, "ok": True, "folder": "my/보고서"})
    assert j == {"kind": "docs", "duration_s": 134.3, "ok": True, "folder": "my/보고서"}
    j = notif.clean_job({"kind": "rm -rf", "duration_s": "nan?", "folder": "/etc"})
    assert j["kind"] == "other" and j["duration_s"] == 0.0 and "folder" not in j
    assert "folder" not in notif.clean_job({"folder": "my/../../x"})
    assert notif.clean_job({"duration_s": -5})["duration_s"] == 0.0


def test_job_meta_duration_and_folder():
    t0 = datetime(2026, 11, 27, 10, 0, 0, tzinfo=timezone.utc)
    job = SimpleNamespace(kind="files_zip", created_at=t0, finished_at=t0 + timedelta(minutes=2, seconds=14),
                          saved_folder=None)
    m = arts.job_meta(job, ok=3)
    assert m == {"kind": "files_zip", "duration_s": 134.0, "ok": True, "folder": None}
    assert arts.job_meta(job, ok=0)["ok"] is False


@pytest.mark.asyncio
async def test_create_notification_delivers_job_meta_realtime_only(monkeypatch):
    sent = []

    async def fake_deliver(d, push=True, realtime=True):
        sent.append(d)

    async def fake_pref(db, uid, t):
        return True, True, True

    class FakeDb:
        def add(self, o): self.o = o
        async def commit(self): pass
        async def refresh(self, o): o.created_at = datetime.now(timezone.utc)

    monkeypatch.setattr(notif, "_deliver", fake_deliver)
    monkeypatch.setattr(notif, "get_type_pref", fake_pref)
    d = await notif.create_notification(FakeDb(), "u1", "system", title="파일 3개를 압축했습니다", link="/ai?c=1",
                                        job={"kind": "files_zip", "duration_s": 40, "ok": True})
    # 반환값(저장된 알림)에는 없고 실시간 전달에만 포함된다
    assert "job" not in d
    assert sent[0]["job"] == {"kind": "files_zip", "duration_s": 40.0, "ok": True}
    await notif.create_notification(FakeDb(), "u1", "system", title="일반")
    assert "job" not in sent[1]
