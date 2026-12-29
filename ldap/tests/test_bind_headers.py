"""backend 의 verify-credentials 호출에 LDAP 클라이언트 주소와 로그인 이름을 헤더로 전달하는지 확인한다.

backend 는 이 헤더로 속도 제한·계정 잠금을 집계한다(backend/app/auth/protocol_guard.py).
"""
from __future__ import annotations

import io
import json

from app import server


class _Resp(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_verify_credentials_sends_client_ip_and_login(monkeypatch):
    seen = {}

    def _urlopen(req, timeout=0):
        seen["headers"] = {k.lower(): v for k, v in req.header_items()}
        seen["body"] = json.loads(req.data.decode())
        return _Resp(json.dumps({"ok": True}).encode())

    monkeypatch.setattr(server.urllib.request, "urlopen", _urlopen)
    assert server._verify_credentials("alice", "pw", "10.1.2.3") == {"ok": True}
    assert seen["headers"]["x-auth-client-ip"] == "10.1.2.3"
    assert seen["headers"]["x-auth-login"] == "alice"
    assert seen["body"] == {"username": "alice", "password": "pw"}

    server._verify_credentials("bob", "pw")
    assert "x-auth-client-ip" not in seen["headers"]
