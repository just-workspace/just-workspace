"""위키 공동 편집의 접속 거부 — 수락한 후 닫힘 코드를 전달한다.

수락하기 전에 닫으면 브라우저에는 1006 으로 전달되어, 권한이 없는 사용자의 화면이 재접속을 반복한다.
"""
import pytest

from app.wiki import collab


class _Ws:
    headers: dict = {}
    query_params: dict = {}

    def __init__(self):
        self.log = []

    async def accept(self, subprotocol=None):
        self.log.append("accept")

    async def close(self, code=1000, reason=""):
        self.log.append(code)


@pytest.mark.parametrize("auth,code", [(None, 4001), (("user", "identity"), 4003)])
async def test_rejected_with_a_visible_close_code(monkeypatch, auth, code):
    async def _auth(_ws):
        return auth

    async def _access(_user, _page):
        return None

    monkeypatch.setattr(collab, "_auth_ws", _auth)
    monkeypatch.setattr(collab, "_page_access", _access)
    ws = _Ws()
    await collab.wiki_collab_ws(ws, page_id="p")
    assert ws.log == ["accept", code]
