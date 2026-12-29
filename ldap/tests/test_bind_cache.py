"""성공한 bind 검증 결과의 단기 캐시 — 같은 계정으로 연속하여 bind 하는 장비가 backend 의 속도 제한에 도달하지 않게 한다.

실패는 캐시하지 않는다. 대입 시도는 매번 backend 의 제한·잠금을 거쳐야 한다.
"""
from __future__ import annotations

import pytest

from app import server


@pytest.fixture(autouse=True)
def _clear():
    server._ok_cache.clear()
    yield
    server._ok_cache.clear()


def _stub(monkeypatch, results):
    calls = []

    def _fake(username, password, client_ip=""):
        calls.append((username, password))
        return results(username, password)

    monkeypatch.setattr(server, "_verify_credentials", _fake)
    return calls


def test_success_is_cached(monkeypatch):
    calls = _stub(monkeypatch, lambda u, p: {"ok": True})
    for _ in range(50):
        assert server._verify_credentials_cached("alice", "pw", "10.0.0.1")["ok"]
    assert len(calls) == 1


def test_failure_is_not_cached(monkeypatch):
    calls = _stub(monkeypatch, lambda u, p: {"ok": False, "reason": "invalid_credentials"})
    for _ in range(5):
        assert not server._verify_credentials_cached("alice", "bad")["ok"]
    assert len(calls) == 5


def test_other_password_is_not_served_from_cache(monkeypatch):
    calls = _stub(monkeypatch, lambda u, p: {"ok": p == "pw"})
    assert server._verify_credentials_cached("alice", "pw")["ok"]
    assert not server._verify_credentials_cached("alice", "wrong")["ok"]
    assert server._verify_credentials_cached("bob", "pw")["ok"]
    assert len(calls) == 3


def test_success_is_not_shared_between_addresses(monkeypatch):
    """한 장비의 성공이 다른 주소에서 온 bind 의 IP 차단·계정 잠금 판정을 생략시키지 않는다."""
    calls = _stub(monkeypatch, lambda u, p: {"ok": True})
    server._verify_credentials_cached("alice", "pw", "10.0.0.1")
    server._verify_credentials_cached("alice", "pw", "10.0.0.2")
    assert len(calls) == 2


def test_expired_entry_rechecks(monkeypatch):
    calls = _stub(monkeypatch, lambda u, p: {"ok": True})
    t = [1000.0]
    monkeypatch.setattr(server.time, "monotonic", lambda: t[0])
    server._verify_credentials_cached("alice", "pw")
    t[0] += server._OK_TTL + 1
    server._verify_credentials_cached("alice", "pw")
    assert len(calls) == 2


def test_cache_does_not_hold_password(monkeypatch):
    _stub(monkeypatch, lambda u, p: {"ok": True})
    server._verify_credentials_cached("alice", "s3cret-pw")
    blob = b"".join(server._ok_cache.keys())
    assert b"s3cret-pw" not in blob and b"alice" not in blob


def test_upn_of_own_domain_maps_to_username(monkeypatch):
    monkeypatch.setattr(server.settings, "domain", "example.com")
    fn = server.WorkspaceLDAPServer._dn_to_username
    assert fn(None, "alice@example.com") == "alice"
    assert fn(None, "Alice@EXAMPLE.com") == "Alice"
    assert fn(None, "alice@other.org") == "alice@other.org"
    assert fn(None, "alice") == "alice"
    assert fn(None, "uid=alice,ou=users,dc=example,dc=com") == "alice"
