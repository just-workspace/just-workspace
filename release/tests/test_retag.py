"""태그 부여(retag) — 고정 다이제스트의 manifest 를 바이트 그대로 태그로 PUT 한다. 네트워크 없이 실행된다."""

import base64
import hashlib
import json
import urllib.error

import pytest

from jwrelease import registry
from jwrelease.cli import main
from jwrelease.compose import ComposeError

OCI_INDEX = "application/vnd.oci.image.index.v1+json"
REPO = "ghcr.io/just-workspace/just-workspace-backend"
# 일부러 키 순서·공백이 정규화되지 않은 바이트 — 다시 직렬화하면 다이제스트가 달라진다
BODY = b'{"schemaVersion":2,  "mediaType":"application/vnd.oci.image.index.v1+json","manifests":[]}\n'
DIGEST = "sha256:" + hashlib.sha256(BODY).hexdigest()


class FakeRegistry:
    """요청을 기록하고, 다이제스트 주소에는 BODY 를, PUT 에는 받은 본문의 다이제스트를 돌려준다."""

    def __init__(self, body=BODY, content_type=OCI_INDEX, answer=None):
        self.body, self.content_type, self.answer = body, content_type, answer
        self.calls: list[tuple[str, str, dict, bytes | None]] = []

    def __call__(self, method, url, headers, body):
        self.calls.append((method, url, headers, body))
        if method == "GET":
            if not url.endswith("/" + DIGEST):
                raise urllib.error.HTTPError(url, 404, "not found", None, None)
            return {"content-type": self.content_type, "docker-content-digest": DIGEST}, self.body
        digest = self.answer or "sha256:" + hashlib.sha256(body).hexdigest()
        return {"docker-content-digest": digest}, b""


def test_retag_puts_the_same_bytes_with_the_same_media_type():
    reg = FakeRegistry()
    assert registry.retag(f"{REPO}@{DIGEST}", "1.2.0", request=reg) == DIGEST
    (m1, u1, h1, b1), (m2, u2, h2, b2) = reg.calls
    assert (m1, u1, b1) == ("GET", f"https://ghcr.io/v2/just-workspace/just-workspace-backend/manifests/{DIGEST}", None)
    assert OCI_INDEX in h1["Accept"]
    assert (m2, u2) == ("PUT", "https://ghcr.io/v2/just-workspace/just-workspace-backend/manifests/1.2.0")
    assert h2 == {"Content-Type": OCI_INDEX} and b2 == BODY      # 재직렬화하지 않는다


def test_retag_uses_media_type_from_body_when_header_is_generic():
    reg = FakeRegistry(content_type="application/json")
    registry.retag(f"{REPO}@{DIGEST}", "1.2.0", request=reg)
    assert reg.calls[1][2] == {"Content-Type": OCI_INDEX}


def test_retag_plain_http_for_loopback_registry():
    reg = FakeRegistry()
    registry.retag(f"127.0.0.1:5000/jw/just-workspace-backend@{DIGEST}", "1.2.0", request=reg)
    assert reg.calls[1][1] == "http://127.0.0.1:5000/v2/jw/just-workspace-backend/manifests/1.2.0"


def test_retag_refuses_bytes_that_do_not_match_the_digest():
    reg = FakeRegistry(body=BODY + b" ")                                  # 레지스트리가 다른 바이트를 준 경우
    with pytest.raises(ComposeError, match="다이제스트가 다르다"):
        registry.retag(f"{REPO}@{DIGEST}", "1.2.0", request=reg)
    assert [c[0] for c in reg.calls] == ["GET"]                          # PUT 하지 않는다


def test_retag_refuses_when_registry_stores_another_digest():
    reg = FakeRegistry(answer="sha256:" + "0" * 64)
    with pytest.raises(ComposeError, match="다른 다이제스트로 저장"):
        registry.retag(f"{REPO}@{DIGEST}", "1.2.0", request=reg)


def test_retag_refuses_unknown_media_type():
    body = b'{"schemaVersion":2}'
    digest = "sha256:" + hashlib.sha256(body).hexdigest()

    def reg(method, url, headers, data):
        assert method == "GET"
        return {"content-type": "text/plain"}, body

    with pytest.raises(ComposeError, match="형식을 알 수 없다"):
        registry.retag(f"{REPO}@{digest}", "1.2.0", request=reg)


def test_retag_rejects_unpinned_refs_and_bad_tags():
    reg = FakeRegistry()
    with pytest.raises(ComposeError):
        registry.retag(f"{REPO}:1.2.0-beta.1", "1.2.0", request=reg)
    with pytest.raises(ComposeError):
        registry.retag(f"{REPO}@{DIGEST}", "bad tag", request=reg)
    assert reg.calls == []


def test_retag_wraps_http_errors():
    def denied(method, url, headers, body):
        if method == "PUT":
            raise urllib.error.HTTPError(url, 403, "denied", None, None)
        return {"content-type": OCI_INDEX}, BODY

    with pytest.raises(ComposeError) as e:
        registry.retag(f"{REPO}@{DIGEST}", "1.2.0", request=denied)
    assert "1.2.0" in str(e.value)


# ── 자격 증명 ───────────────────────────────────────────────


def _auth(user, password):
    return base64.b64encode(f"{user}:{password}".encode()).decode()


def test_credentials_env_first(tmp_path):
    cfg = tmp_path / "config.json"
    cfg.write_text(json.dumps({"auths": {"ghcr.io": {"auth": _auth("a", "b")}}}))
    env = {registry.USER_ENV: "ci", registry.PASSWORD_ENV: "tok"}
    assert registry.registry_credentials("ghcr.io", env=env, docker_config=cfg) == ("ci", "tok")
    assert registry.registry_credentials("ghcr.io", env={}, docker_config=cfg) == ("a", "b")


def test_credentials_from_docker_config_helpers_and_hub_key(tmp_path):
    cfg = tmp_path / "config.json"
    seen = []

    def helper(name, server):
        seen.append((name, server))
        return ("h", "s") if name == "pass" else None

    cfg.write_text(json.dumps({"credHelpers": {"registry.example.com": "pass"},
                               "auths": {"https://index.docker.io/v1/": {"auth": _auth("hub", "pw")}},
                               "credsStore": "desktop"}))
    assert registry.registry_credentials("registry.example.com", env={}, docker_config=cfg, helper=helper) == ("h", "s")
    assert registry.registry_credentials(registry.DEFAULT_REGISTRY, env={}, docker_config=cfg, helper=helper) == ("hub", "pw")
    assert registry.registry_credentials("other.example.com", env={}, docker_config=cfg, helper=helper) is None
    assert ("desktop", "other.example.com") in seen
    assert registry.registry_credentials("ghcr.io", env={}, docker_config=tmp_path / "missing.json") is None


# ── 명령 ────────────────────────────────────────────────────


def test_retag_command_calls_registry(monkeypatch, capsys):
    got = []
    monkeypatch.setattr(registry, "retag", lambda ref, tag: got.append((ref, tag)) or DIGEST)
    assert main(["retag", "--tag", "1.2.0", f"{REPO}@{DIGEST}"]) == 0
    assert got == [(f"{REPO}@{DIGEST}", "1.2.0")]
    assert f"{REPO}:1.2.0 → {DIGEST}" in capsys.readouterr().out


def test_retag_command_reports_errors(monkeypatch, capsys):
    def boom(ref, tag):
        raise ComposeError("거부")

    monkeypatch.setattr(registry, "retag", boom)
    assert main(["retag", "--tag", "1.2.0", f"{REPO}@{DIGEST}"]) == 2
    assert "거부" in capsys.readouterr().err
