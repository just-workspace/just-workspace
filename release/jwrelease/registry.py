"""레지스트리 HTTP API v2 — 태그 → 다이제스트·이미지 크기 조회(`make-manifest --resolve-digests`·`--resolve-sizes`),
고정 다이제스트에 태그 부여(`retag`, `promote --run`).

네트워크를 사용하는 유일한 모듈이다. 조회는 공개 이미지를 익명으로 수행한다(토큰 인증 방식의 레지스트리).
조회한 값은 해당 시점에 태그가 참조하던 값이다 — manifest 에 기록된 이후에는 다이제스트로만 pull 한다.
태그 부여는 쓰기 권한이 필요하므로 자격 증명을 사용한다(`registry_credentials`).

이 서버 자체의 레지스트리(호스트가 `localhost`·`127.x.x.x`·`[::1]`)에는 docker 와 동일하게 평문 http 로 접속한다. 그 외는 https.
"""

from __future__ import annotations

import base64
import hashlib
import ipaddress
import json
import os
import re
import subprocess
import urllib.error
import urllib.parse
import urllib.request

from pathlib import Path
from typing import Callable

from .compose import DIGEST, ComposeError, ImageRef

ACCEPT = ", ".join(
    [
        "application/vnd.oci.image.index.v1+json",
        "application/vnd.docker.distribution.manifest.list.v2+json",
        "application/vnd.oci.image.manifest.v1+json",
        "application/vnd.docker.distribution.manifest.v2+json",
    ]
)
INDEX_TYPES = ("application/vnd.oci.image.index.v1+json", "application/vnd.docker.distribution.manifest.list.v2+json")
DEFAULT_REGISTRY = "registry-1.docker.io"
PLATFORM = ("linux", "amd64")

# (메서드, 주소) → (응답 헤더 — 이름은 소문자, 본문). 테스트는 이를 교체하여 네트워크 없이 실행한다.
Fetch = Callable[[str, str], tuple[dict, bytes]]


def split_repository(repository: str) -> tuple[str, str]:
    """`저장소` → (레지스트리 호스트, 경로). 호스트가 없으면 Docker Hub."""
    first, _, rest = repository.partition("/")
    if rest and ("." in first or ":" in first or first == "localhost"):
        host, path = first, rest
    else:
        host, path = DEFAULT_REGISTRY, repository
    if host in ("docker.io", "index.docker.io"):
        host = DEFAULT_REGISTRY
    if host == DEFAULT_REGISTRY and "/" not in path:
        path = "library/" + path
    return host, path


def is_loopback_host(host: str) -> bool:
    """`호스트[:포트]` 가 이 서버 자체를 가리키는지 여부(`localhost`, `127.0.0.0/8`, `[::1]`)."""
    name = host
    if name.startswith("["):
        name = name[1:].split("]", 1)[0]
    elif name.count(":") == 1:
        name = name.split(":", 1)[0]
    if name == "localhost":
        return True
    try:
        return ipaddress.ip_address(name).is_loopback
    except ValueError:
        return False


def base_url(host: str) -> str:
    return ("http://" if is_loopback_host(host) else "https://") + host


def _open(method: str, url: str, token: str | None, timeout: float):
    req = urllib.request.Request(url, method=method, headers={"Accept": ACCEPT, "User-Agent": "jwrelease"})
    if token:
        req.add_header("Authorization", f"Bearer {token}")
    return urllib.request.urlopen(req, timeout=timeout)


def _basic(credentials: tuple[str, str]) -> str:
    return "Basic " + base64.b64encode(f"{credentials[0]}:{credentials[1]}".encode("utf-8")).decode("ascii")


def _token(challenge: str, timeout: float, credentials: tuple[str, str] | None = None) -> str:
    params = dict(re.findall(r'(\w+)="([^"]*)"', challenge))
    realm = params.pop("realm", None)
    if not challenge.lower().startswith("bearer") or not realm:
        raise ComposeError(f"레지스트리 인증 방식을 모른다: {challenge!r}")
    url = realm + "?" + urllib.parse.urlencode({k: v for k, v in params.items() if k in ("service", "scope")})
    req = urllib.request.Request(url, headers={"User-Agent": "jwrelease"})
    if credentials:
        req.add_header("Authorization", _basic(credentials))
    with urllib.request.urlopen(req, timeout=timeout) as r:
        body = json.loads(r.read().decode("utf-8"))
    token = body.get("token") or body.get("access_token")
    if not token:
        raise ComposeError("레지스트리 토큰을 받지 못했다")
    return token


def http_fetch(timeout: float = 20.0) -> Fetch:
    """실제 조회 — 익명으로 요청하고, 401 이면 안내된 위치에서 토큰을 발급받아 1회 재요청한다."""

    def fetch(method: str, url: str) -> tuple[dict, bytes]:
        try:
            resp = _open(method, url, None, timeout)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            resp = _open(method, url, _token(e.headers.get("WWW-Authenticate", ""), timeout), timeout)
        with resp:
            return {k.lower(): v for k, v in resp.headers.items()}, resp.read()

    return fetch


def resolve_digest(ref: ImageRef, timeout: float = 20.0, fetch: Fetch | None = None) -> str:
    """`저장소:태그` 가 현재 참조하는 다이제스트(`sha256:…`, 다중 아키텍처면 색인의 값)."""
    host, path = split_repository(ref.repository)
    url = f"{base_url(host)}/v2/{path}/manifests/{ref.tag or 'latest'}"
    try:
        headers, _ = (fetch or http_fetch(timeout))("HEAD", url)
    except (urllib.error.URLError, OSError) as e:
        raise ComposeError(f"{ref.by_tag()}: 다이제스트를 조회하지 못했다({e})") from None
    digest = headers.get("docker-content-digest", "")
    if not DIGEST.fullmatch(digest):
        raise ComposeError(f"{ref.by_tag()}: 레지스트리가 다이제스트를 주지 않았다")
    return digest


def image_size(repository: str, digest: str, timeout: float = 20.0, fetch: Fetch | None = None) -> int:
    """`저장소@다이제스트` 를 pull 할 때의 압축 크기(바이트) — linux/amd64 의 config + 계층 크기의 합.

    다이제스트가 다중 아키텍처 색인을 참조하면 linux/amd64 항목을 따른다.
    조회 실패 또는 해당 플랫폼 부재 시 ComposeError.
    """
    host, path = split_repository(repository)
    fetch = fetch or http_fetch(timeout)
    label = f"{repository}@{digest}"

    def get(reference: str) -> dict:
        try:
            _, body = fetch("GET", f"{base_url(host)}/v2/{path}/manifests/{reference}")
            doc = json.loads(body.decode("utf-8"))
        except (urllib.error.URLError, OSError, ValueError) as e:
            raise ComposeError(f"{label}: 크기를 조회하지 못했다({e})") from None
        if not isinstance(doc, dict):
            raise ComposeError(f"{label}: 레지스트리의 답이 manifest 가 아니다")
        return doc

    doc = get(digest)
    if doc.get("mediaType") in INDEX_TYPES or "manifests" in doc:
        chosen = None
        for item in doc.get("manifests") or []:
            platform = (item.get("platform") or {}) if isinstance(item, dict) else {}
            if (platform.get("os"), platform.get("architecture")) == PLATFORM:
                chosen = item.get("digest")
                break
        if not isinstance(chosen, str) or not DIGEST.fullmatch(chosen):
            raise ComposeError(f"{label}: {'/'.join(PLATFORM)} 이미지가 없다")
        doc = get(chosen)
    layers = doc.get("layers")
    parts = [doc.get("config"), *layers] if isinstance(layers, list) and layers else []
    sizes = [p.get("size") if isinstance(p, dict) else None for p in parts]
    if not sizes or any(isinstance(n, bool) or not isinstance(n, int) or n < 0 for n in sizes):
        raise ComposeError(f"{label}: manifest 에 크기가 없다")
    return sum(sizes)


# ── 태그 부여(재포장 없음) ─────────────────────────────────────
#
# `docker buildx imagetools create --tag <태그> <저장소@다이제스트>` 는 원본을 그대로 복사하지 않고 새 색인(index)을 생성하여
# 올리므로, 태그가 가리키는 다이제스트가 원본과 달라진다. 승격은 "Beta 시점의 다이제스트에 Stable 태그만 부여"해야 하므로,
# 고정 다이제스트의 manifest 를 바이트 그대로 받아 같은 형식(Content-Type)으로 `PUT /v2/<저장소>/manifests/<태그>` 한다.

USER_ENV = "JWRELEASE_REGISTRY_USER"
PASSWORD_ENV = "JWRELEASE_REGISTRY_PASSWORD"
MANIFEST_TYPES = (
    "application/vnd.oci.image.index.v1+json",
    "application/vnd.docker.distribution.manifest.list.v2+json",
    "application/vnd.oci.image.manifest.v1+json",
    "application/vnd.docker.distribution.manifest.v2+json",
)
_DOCKER_HUB_KEY = "https://index.docker.io/v1/"
_TAG = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}")

# (메서드, 주소, 요청 헤더, 본문) → (응답 헤더 — 이름은 소문자, 본문). 테스트는 이를 교체하여 네트워크 없이 실행한다.
Request = Callable[[str, str, dict, "bytes | None"], tuple[dict, bytes]]


def _credential_helper(name: str, server: str) -> tuple[str, str] | None:
    """docker 자격 증명 도우미(`docker-credential-<이름> get`) 조회. 없거나 실패하면 None."""
    try:
        r = subprocess.run([f"docker-credential-{name}", "get"], input=server.encode("utf-8"),
                           capture_output=True, timeout=20, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    try:
        doc = json.loads(r.stdout.decode("utf-8"))
    except ValueError:
        return None
    if not isinstance(doc, dict):
        return None
    user, secret = doc.get("Username"), doc.get("Secret")
    return (user, secret) if isinstance(user, str) and isinstance(secret, str) and secret else None


def registry_credentials(
    host: str,
    env: dict[str, str] | None = None,
    docker_config: Path | None = None,
    helper: Callable[[str, str], tuple[str, str] | None] = _credential_helper,
) -> tuple[str, str] | None:
    """레지스트리 쓰기용 자격 증명 (사용자, 비밀번호·토큰). 없으면 None(익명).

    순서: 환경변수 `JWRELEASE_REGISTRY_USER`·`JWRELEASE_REGISTRY_PASSWORD` → docker 설정(`docker login` 결과 —
    `credHelpers` 의 도우미, `auths` 의 auth 값, `credsStore` 의 도우미). docker 설정은 `$DOCKER_CONFIG/config.json`,
    지정되지 않았으면 `~/.docker/config.json`.
    """
    env = os.environ if env is None else env
    if env.get(USER_ENV) and env.get(PASSWORD_ENV):
        return env[USER_ENV], env[PASSWORD_ENV]
    if docker_config is None:
        base = env.get("DOCKER_CONFIG")
        docker_config = (Path(base) if base else Path.home() / ".docker") / "config.json"
    try:
        cfg = json.loads(docker_config.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(cfg, dict):
        return None
    if host == DEFAULT_REGISTRY:
        keys = [_DOCKER_HUB_KEY, "docker.io", "index.docker.io"]
    else:
        keys = [host, f"https://{host}", f"http://{host}"]
    helpers = cfg.get("credHelpers") if isinstance(cfg.get("credHelpers"), dict) else {}
    for key in keys:
        if isinstance(helpers.get(key), str):
            return helper(helpers[key], key)
    auths = cfg.get("auths") if isinstance(cfg.get("auths"), dict) else {}
    for key in keys:
        entry = auths.get(key)
        if isinstance(entry, dict) and isinstance(entry.get("auth"), str) and entry["auth"]:
            try:
                user, _, password = base64.b64decode(entry["auth"]).decode("utf-8").partition(":")
            except ValueError:
                continue
            if user and password:
                return user, password
    if isinstance(cfg.get("credsStore"), str):
        for key in keys:
            found = helper(cfg["credsStore"], key)
            if found:
                return found
    return None


def http_request(credentials: tuple[str, str] | None, timeout: float = 60.0) -> Request:
    """실제 요청 — 먼저 인증 없이 전송하고, 401 이면 응답의 안내(Bearer 토큰 발급 또는 Basic)에 따라 1회 재요청한다.

    토큰의 범위(scope)는 레지스트리가 요청마다 안내한 값을 사용한다(GET 은 pull, PUT 은 pull,push).
    """

    def send(method: str, url: str, headers: dict, body: bytes | None, auth: str | None):
        req = urllib.request.Request(url, data=body, method=method, headers={"User-Agent": "jwrelease", **headers})
        if auth:
            req.add_header("Authorization", auth)
        return urllib.request.urlopen(req, timeout=timeout)

    def request(method: str, url: str, headers: dict, body: bytes | None) -> tuple[dict, bytes]:
        try:
            resp = send(method, url, headers, body, None)
        except urllib.error.HTTPError as e:
            if e.code != 401:
                raise
            challenge = e.headers.get("WWW-Authenticate", "")
            if challenge.lower().startswith("basic"):
                if not credentials:
                    raise ComposeError(f"레지스트리가 자격 증명을 요구한다({USER_ENV}·{PASSWORD_ENV} 또는 docker login)") from None
                auth = _basic(credentials)
            else:
                auth = "Bearer " + _token(challenge, timeout, credentials)
            resp = send(method, url, headers, body, auth)
        with resp:
            return {k.lower(): v for k, v in resp.headers.items()}, resp.read()

    return request


def retag(ref: str, tag: str, timeout: float = 60.0, request: Request | None = None) -> str:
    """`저장소@다이제스트` 의 manifest 를 바이트 그대로(같은 형식) `저장소:태그` 로 PUT 한다. 반환값은 다이제스트.

    받은 바이트의 sha256 이 다이제스트와 다르거나 레지스트리가 응답한 다이제스트가 다르면 ComposeError —
    태그가 원본과 다른 다이제스트를 가리키는 결과를 허용하지 않는다.
    """
    parsed = ImageRef.parse(ref)
    if not parsed.digest:
        raise ComposeError(f"{ref}: 다이제스트로 고정된 이미지가 아니다")
    if not _TAG.fullmatch(tag):
        raise ComposeError(f"태그 꼴이 아니다: {tag!r}")
    host, path = split_repository(parsed.repository)
    if request is None:
        request = http_request(registry_credentials(host), timeout)
    base = f"{base_url(host)}/v2/{path}/manifests"
    label = f"{parsed.repository}@{parsed.digest}"
    try:
        headers, body = request("GET", f"{base}/{parsed.digest}", {"Accept": ACCEPT}, None)
    except (urllib.error.URLError, OSError) as e:
        raise ComposeError(f"{label}: manifest 를 받지 못했다({e})") from None
    actual = "sha256:" + hashlib.sha256(body).hexdigest()
    if actual != parsed.digest:
        raise ComposeError(f"{label}: 받은 manifest 의 다이제스트가 다르다({actual})")
    media_type = (headers.get("content-type") or "").split(";", 1)[0].strip()
    if media_type not in MANIFEST_TYPES:
        try:
            doc = json.loads(body.decode("utf-8"))
            media_type = (doc.get("mediaType") or "") if isinstance(doc, dict) else ""
        except ValueError:
            media_type = ""
    if media_type not in MANIFEST_TYPES:
        raise ComposeError(f"{label}: manifest 형식을 알 수 없다({media_type or '없음'})")
    try:
        put_headers, _ = request("PUT", f"{base}/{tag}", {"Content-Type": media_type}, body)
    except (urllib.error.URLError, OSError) as e:
        raise ComposeError(f"{parsed.repository}:{tag}: 태그를 올리지 못했다({e})") from None
    answered = put_headers.get("docker-content-digest")
    if answered and answered != parsed.digest:
        raise ComposeError(f"{parsed.repository}:{tag}: 레지스트리가 다른 다이제스트로 저장했다({answered})")
    return parsed.digest
