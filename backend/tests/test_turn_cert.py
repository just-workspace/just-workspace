"""회의 서버의 TURN/TLS 인증서 반영(app/meetings/turn_cert.py) — 판정, 회의가 있을 때의 보류, 설정 API."""

from __future__ import annotations

import contextlib
import io
import tarfile
from datetime import datetime, timedelta, timezone

import pytest
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

from app.meetings import turn_cert as tc
from tests.duo_fakes import clear_settings, duo_env, make_user, web  # noqa: F401 — duo_env 는 fixture
from tests.test_duo_mfa import _login

NOW = datetime.now(timezone.utc).replace(microsecond=0)

YAML = b"""port: 7880
turn:
  enabled: true
  domain: turn.example.com
  tls_port: 443
  udp_port: 3478
  cert_file: /etc/letsencrypt/live/turn.example.com/fullchain.pem
"""


def _pair(days: float) -> tuple[bytes, bytes]:
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "turn.example.com")])
    cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(NOW - timedelta(days=9)).not_valid_after(NOW + timedelta(days=days))
            .sign(key, hashes.SHA256()))
    return cert.public_bytes(serialization.Encoding.PEM), key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())


def _pem(days: float) -> bytes:
    return _pair(days)[0]


def test_parse_cert_takes_the_first_of_a_chain():
    assert (tc.parse_cert(_pem(10) + _pem(90)).not_after - NOW).days == 10


def test_decide():
    c = tc.parse_cert
    served, disk = c(_pem(10)), c(_pem(90))
    assert tc.decide(served, served, 0, 3, NOW) == "none"
    assert tc.decide(served, disk, 0, 3, NOW) == "restart"
    assert tc.decide(served, disk, 2, 3, NOW) == "defer"
    assert tc.decide(c(_pem(2)), disk, 2, 3, NOW) == "restart"
    # 유효 기간이 긴 임시 인증서를 만료가 더 빠른 공인 인증서로 교체한 경우에도 반영한다. 만료된 파일은 반영하지 않는다
    assert tc.decide(c(_pem(3650)), disk, 0, 3, NOW) == "restart"
    assert tc.decide(served, c(_pem(0)), 0, 3, NOW) == "none"


def test_config_decides_whether_turn_is_used():
    cfg = tc.parse_config(YAML)
    assert (cfg.domain, cfg.port, cfg.cert_file) == (
        "turn.example.com", 443, "/etc/letsencrypt/live/turn.example.com/fullchain.pem")
    assert tc.parse_config(b"port: 7880\nturn:\n  enabled: false\n") is None
    assert tc.parse_config(b"port: 7880\n") is None
    assert tc.parse_config(YAML + b"  external_tls: true\n") is None      # 앞단 장비가 TLS 를 종단한다


@pytest.fixture()
def cycle(monkeypatch):
    """docker CLI 와 회의 서버 접속을 대체한다."""
    state = {"restarted": 0, "auto": True, "active": 0, "yaml": YAML, "served": _pem(10), "disk": _pem(90),
             "running": b"true\n", "restart_error": None, "alerts": [], "paths": []}

    async def docker(*args, timeout=30):
        if args[0] == "inspect":
            return state["running"]
        if args[0] == "restart":
            if state["restart_error"]:
                raise RuntimeError(state["restart_error"])
            state["restarted"] += 1
            return b""
        assert args[:2] == ("cp", "-L") and args[2].startswith("ws-livekit:") and args[3] == "-"
        state["paths"].append(args[2].partition(":")[2])
        data = state["yaml"] if args[2].endswith(".yaml") else state["disk"]
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w") as tf:
            ti = tarfile.TarInfo("f")
            ti.size = len(data)
            tf.addfile(ti, io.BytesIO(data))
        return buf.getvalue()

    async def served(_cfg):
        return tc.parse_cert(state["served"])

    async def active():
        if isinstance(state["active"], Exception):
            raise state["active"]
        return state["active"]

    async def flags(_db):
        return state["auto"], 3

    async def alert(body):
        state["alerts"].append(body)

    monkeypatch.setattr(tc, "_docker", docker)
    monkeypatch.setattr(tc, "served_cert", served)
    monkeypatch.setattr(tc, "_active_rooms", active)
    monkeypatch.setattr(tc, "load_flags", flags)
    monkeypatch.setattr(tc, "_alert", alert)
    return state


async def test_restarts_when_no_meeting(cycle):
    assert await tc.check_once() == "restart" and cycle["restarted"] == 1
    assert cycle["paths"] == ["/etc/livekit.yaml", "/etc/letsencrypt/live/turn.example.com/fullchain.pem"]
    cycle["served"] = cycle["disk"]
    assert await tc.check_once() == "none" and cycle["restarted"] == 1


async def test_defers_during_a_meeting_until_near_expiry(cycle):
    cycle["active"] = 1
    assert await tc.check_once() == "defer" and cycle["restarted"] == 0
    # 회의 목록을 조회할 수 없으면 회의가 있는 것으로 판정한다
    cycle["active"] = RuntimeError("down")
    assert await tc.check_once() == "defer" and cycle["restarted"] == 0
    cycle["served"] = _pem(2)
    assert await tc.check_once() == "restart" and cycle["restarted"] == 1


async def test_disabled_setting_never_restarts_but_alerts_near_expiry(cycle):
    cycle["auto"] = False
    assert await tc.check_once() == "disabled" and cycle["alerts"] == []
    cycle["served"] = _pem(2)
    assert await tc.check_once() == "disabled" and len(cycle["alerts"]) == 1
    assert cycle["restarted"] == 0


async def test_failed_restart_is_reported_and_retried(cycle):
    cycle["restart_error"] = "no such container"
    assert await tc.check_once() == "error" and len(cycle["alerts"]) == 1
    cycle["restart_error"] = None
    assert await tc.check_once() == "restart"


async def test_skips_without_meeting_server_or_turn(cycle):
    cycle["yaml"] = b"turn:\n  enabled: false\n"
    assert await tc.check_once() == "skip"
    cycle["running"] = b"false\n"
    assert await tc.check_once() == "skip"


def test_served_cert_is_read_from_a_real_tls_server(tmp_path):
    """만료되었거나 이름이 다른 인증서도 읽는다."""
    import socket
    import ssl
    import threading

    pem, key = _pair(-1)
    (tmp_path / "c.pem").write_bytes(pem + key)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(tmp_path / "c.pem")
    srv = socket.create_server(("127.0.0.1", 0))

    def serve():
        conn, _ = srv.accept()
        with contextlib.suppress(OSError):
            ctx.wrap_socket(conn, server_side=True).close()

    t = threading.Thread(target=serve, daemon=True)
    t.start()
    der = tc._fetch_served_der("127.0.0.1", srv.getsockname()[1], "another.example.com")
    t.join(5)
    srv.close()
    assert tc.parse_cert(der).fingerprint == tc.parse_cert(pem).fingerprint


def test_flags_defaults_and_clamp():
    assert tc.flags_from({}) == (True, 3)
    assert tc.flags_from({tc.KEY_AUTORELOAD: "false", tc.KEY_FORCE_DAYS: "0"}) == (False, 0)
    assert tc.flags_from({tc.KEY_FORCE_DAYS: "999"}) == (True, tc.FORCE_DAYS_MAX)
    assert tc.flags_from({tc.KEY_FORCE_DAYS: "abc"}) == (True, 3)


async def test_admin_api(client, duo_env):
    url = "/api/admin/ops/livekit-cert"
    await _login(client, await make_user())
    assert (await client.get(url)).status_code == 403
    client.cookies.clear()
    await _login(client, await make_user(is_admin=True))
    try:
        assert (await client.get(url)).json() == {"autoreload": True, "force_days": 3, "force_days_max": 60}
        r = await client.put(url, json={"autoreload": False, "force_days": 7}, headers=web())
        assert r.json()["autoreload"] is False and r.json()["force_days"] == 7
        assert (await client.put(url, json={"force_days": 61}, headers=web())).status_code == 400
        assert (await client.get(url)).json()["force_days"] == 7
    finally:
        await clear_settings(("ops.",))
