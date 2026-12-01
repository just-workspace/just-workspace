"""소스 묶음 — 이미지 조회·소스 내려받기·묶음 작성(docker·네트워크 사용). 판정·병합·분할 로직은 `sources`.

이미지 조회: `docker create` 로 만든 임시 컨테이너(실행하지 않음)를 `docker export` 하여 필요한 파일만 읽는다 —
셸·패키지 관리자가 없는 이미지(distroless)와 비루트 이미지도 같은 방법으로 처리한다. dpkg 상태 파일은 `dpkg-query` 가 읽는
원본과 같다.

소스 내려받기:
  deb       같은 배포판의 데비안 컨테이너에서 deb-src 를 활성화하고 `apt-get source --download-only 소스=버전`.
            저장소에 해당 버전이 없으면 snapshot.debian.org 의 해시 주소에서 받는다(sha1 확인).
  apk       같은 배포판의 알파인 컨테이너에서 aports 의 APKBUILD(패키지의 커밋, 없으면 배포판 태그. gitlab.alpinelinux.org →
            공식 GitHub 미러 순)를 받고 source= 의 파일을
            받는다(원 주소 → distfiles.alpinelinux.org 순, APKBUILD 의 sha512sums 로 확인).
  pypi      바이너리 휠은 PyPI 의 sdist(휠의 소스가 다른 배포물이면 extras 의 pypi_sdist_map).
  npm       레지스트리의 패키지 묶음 + extras 의 npm_extra_sources.
  download  extras 의 downloads(이미지 빌드 시 curl·wget 으로 받는 구성 요소)의 source_urls.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from datetime import datetime
from io import BytesIO
from pathlib import Path
from typing import Any, Callable, Iterable

from . import sources as S

PLATFORM = "linux/amd64"
ZSTD_LEVEL = 3
USER_AGENT = "jwrelease-sources"
SAFE = re.compile(r"[^A-Za-z0-9.+~_-]")


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)


def safe_dir(name: str, version: str) -> str:
    return SAFE.sub("_", f"{name.replace('/', '+')}_{version}")


# ── docker ────────────────────────────────────────────────────


class Docker:
    def __init__(self, exe: str = "docker"):
        self.exe = exe

    def _run(self, args: list[str], **kw) -> subprocess.CompletedProcess:
        return subprocess.run([self.exe, *args], check=True, **kw)

    def pull(self, ref: str) -> None:
        self._run(["pull", "-q", "--platform", PLATFORM, ref], stdout=subprocess.DEVNULL)

    def remove_image(self, ref: str) -> None:
        subprocess.run([self.exe, "image", "rm", ref], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)

    def export(self, ref: str, want: Callable[[str], bool],
               mark: Callable[[str], bool] = lambda p: False) -> tuple[dict[str, bytes], dict[str, str], list[str]]:
        """이미지 파일 시스템에서 want 가 참인 정규 파일의 내용과 심볼릭 링크(경로 → 대상), mark 가 참인 경로(내용 없음)를 읽는다."""
        cid = self._run(["create", "--platform", PLATFORM, "--entrypoint", "/jw-not-run", ref],
                        capture_output=True, text=True).stdout.strip()
        files: dict[str, bytes] = {}
        links: dict[str, str] = {}
        marks: list[str] = []
        try:
            proc = subprocess.Popen([self.exe, "export", cid], stdout=subprocess.PIPE)
            assert proc.stdout is not None
            with tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                for m in tar:
                    path = m.name.lstrip("./").lstrip("/")
                    if m.isfile() and mark(path):
                        marks.append(path)
                    if not want(path):
                        continue
                    if m.issym():
                        links[path] = m.linkname
                    elif m.islnk():
                        links[path] = "/" + m.linkname.lstrip("./").lstrip("/")
                    elif m.isfile():
                        f = tar.extractfile(m)
                        if f is not None:
                            files[path] = f.read()
            if proc.wait() != 0:
                raise subprocess.CalledProcessError(proc.returncode, [self.exe, "export", cid])
        finally:
            subprocess.run([self.exe, "rm", "-f", cid], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
        return files, links, marks

    def run_script(self, image: str, script: str, mount: Path, env: dict[str, str]) -> int:
        """임시 컨테이너에서 sh 스크립트를 실행한다(--rm). mount 는 컨테이너의 /out."""
        args = ["run", "--rm", "--platform", PLATFORM, "-v", f"{mount.resolve()}:/out"]
        for k, v in env.items():
            args += ["-e", f"{k}={v}"]
        args += ["--entrypoint", "sh", image, "-c", script]
        return subprocess.run([self.exe, *args], check=False).returncode


# ── HTTP ──────────────────────────────────────────────────────


class Http:
    def __init__(self, retries: int = 3, timeout: int = 120):
        self.retries = retries
        self.timeout = timeout

    def _open(self, url: str):
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
        return urllib.request.urlopen(req, timeout=self.timeout)

    def get_json(self, url: str) -> Any:
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                with self._open(url) as r:
                    return json.loads(r.read())
            except urllib.error.HTTPError as e:
                if e.code in (403, 404, 410):
                    raise
                last = e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
            time.sleep(2 * (attempt + 1))
        raise last or RuntimeError(url)

    def download(self, url: str, dest: Path) -> tuple[int, str, str, str]:
        """dest 에 저장하고 (크기, sha256, sha1, sha512 base64) 를 돌려준다."""
        last: Exception | None = None
        for attempt in range(self.retries):
            try:
                h256, h1, h512 = hashlib.sha256(), hashlib.sha1(), hashlib.sha512()
                size = 0
                tmp = dest.with_name(dest.name + ".part-dl")
                with self._open(url) as r, open(tmp, "wb") as f:
                    while chunk := r.read(1 << 20):
                        f.write(chunk)
                        size += len(chunk)
                        h256.update(chunk)
                        h1.update(chunk)
                        h512.update(chunk)
                tmp.replace(dest)
                return size, h256.hexdigest(), h1.hexdigest(), base64.b64encode(h512.digest()).decode()
            except urllib.error.HTTPError as e:
                if e.code in (403, 404, 410):
                    raise
                last = e
            except (urllib.error.URLError, TimeoutError, OSError) as e:
                last = e
            time.sleep(2 * (attempt + 1))
        raise last or RuntimeError(url)


# ── 이미지 조회 ───────────────────────────────────────────────


@dataclass
class ImageScan:
    os: dict[str, str]
    os_packages: list[S.OsPackage]
    language_packages: list[S.LangPackage]
    notes: list[str] = field(default_factory=list)


def scan_files(files: dict[str, bytes], links: dict[str, str], markers: Iterable[str] = ()) -> ImageScan:
    """export 결과(파일·링크) → 운영체제·패키지 목록. docker 없이 시험할 수 있도록 분리한다."""
    text = lambda p: files[p].decode("utf-8", "replace")  # noqa: E731
    osr = {}
    for p in ("etc/os-release", "usr/lib/os-release"):
        if p in files:
            osr = S.parse_os_release(text(p))
            break
    notes: list[str] = []
    pkgs: list[S.OsPackage] = []
    status_parts = []
    if "var/lib/dpkg/status" in files:
        status_parts.append(text("var/lib/dpkg/status"))
    status_parts += [text(p) for p in sorted(files) if p.startswith("var/lib/dpkg/status.d/")]
    if status_parts:
        pkgs += S.parse_dpkg_status("\n\n".join(status_parts))
        for p in pkgs:
            path = S.resolve_doc_path(p.name, files, links)
            S.apply_debian_copyright(p, text(path) if path else None)
    for p in ("lib/apk/db/installed", "usr/lib/apk/db/installed"):
        if p in files:
            pkgs += S.parse_apk_installed(text(p))
            break
    if not pkgs:
        notes.append("운영체제 패키지 데이터베이스(dpkg·apk)가 없다")
    langs: list[S.LangPackage] = []
    for d in S.python_dist_dirs(files):
        meta = files.get(f"{d}/METADATA")
        if meta is None:
            continue
        get = lambda n: files[f"{d}/{n}"].decode("utf-8", "replace") if f"{d}/{n}" in files else None  # noqa: E731
        lp = S.parse_python_metadata(meta.decode("utf-8", "replace"), get("WHEEL"), get("RECORD"), "/" + d.rsplit("/", 1)[0])
        if lp:
            langs.append(lp)
    for d in S.npm_package_dirs(files):
        versions = files.get(f"{d}/versions.json")
        lp = S.parse_npm_package(text(f"{d}/package.json"), "/" + d, versions.decode("utf-8", "replace") if versions else None)
        if lp and lp.pure and S.has_native_files(d, markers):
            lp.pure = False
        if lp:
            langs.append(lp)
    seen = set()
    uniq = []
    for lp in sorted(langs, key=lambda x: (x.ecosystem, x.name.lower(), x.version, x.path)):
        k = (lp.ecosystem, lp.name.lower(), lp.version)
        if k not in seen:
            seen.add(k)
            uniq.append(lp)
    return ImageScan(osr, pkgs, uniq, notes)


# ── 소스 내려받기 ─────────────────────────────────────────────

DEB_SCRIPT = r"""
set -u
TAB="$(printf '\t')"
. /etc/os-release
C="${VERSION_CODENAME:?}"
rm -f /etc/apt/sources.list /etc/apt/sources.list.d/*
cat > /etc/apt/sources.list.d/jw-src.sources <<EOF
Types: deb-src
URIs: http://deb.debian.org/debian
Suites: $C $C-updates $C-backports
Components: main contrib non-free non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg

Types: deb-src
URIs: http://deb.debian.org/debian-security
Suites: $C-security
Components: main contrib non-free non-free-firmware
Signed-By: /usr/share/keyrings/debian-archive-keyring.gpg
EOF
apt-get update -qq >/out/.apt-update.log 2>&1 || { cat /out/.apt-update.log; exit 3; }
cd /out
while IFS="$TAB" read -r dir src ver; do
  [ -n "$dir" ] || continue
  [ -f "$dir/.complete" ] && continue
  mkdir -p "$dir"
  if (cd "$dir" && apt-get source --download-only -qq "$src=$ver") >"$dir/.log" 2>&1; then
    rm -f "$dir/.fail" "$dir/.log"; : > "$dir/.complete"
  else
    : > "$dir/.fail"
  fi
done < /out/.request
[ -n "${HOST_UID:-}" ] && chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" /out
exit 0
"""

APK_SCRIPT = r"""
set -u
TAB="$(printf '\t')"
. /etc/os-release
MAJMIN="$(echo "$VERSION_ID" | cut -d. -f1,2)"
AP=https://gitlab.alpinelinux.org/alpine/aports/-/raw
# 공식 GitHub 미러 — 일부 실행 환경(공용 CI 러너 등)에서는 gitlab.alpinelinux.org 의 접근이 차단된다
APM=https://raw.githubusercontent.com/alpinelinux/aports
cd /out
while IFS="$TAB" read -r dir origin ver commit; do
  [ -n "$dir" ] || continue
  [ -f "$dir/.complete" ] && continue
  mkdir -p "$dir"; cd "/out/$dir"; rm -f .fail .reason
  found=""
  for ref in $commit "v$VERSION_ID" "$MAJMIN-stable"; do
    for repo in main community; do
      if wget -q -O APKBUILD "$AP/$ref/$repo/$origin/APKBUILD" 2>/dev/null          || wget -q -O APKBUILD "$APM/$ref/$repo/$origin/APKBUILD" 2>/dev/null; then found="$ref $repo"; break 2; fi
    done
  done
  if [ -z "$found" ]; then rm -f APKBUILD; echo "aports 에서 APKBUILD 를 찾지 못함" > .reason; : > .fail; cd /out; continue; fi
  set -- $found; ref="$1"; repo="$2"
  echo "$ref $repo" > .aports-ref
  rm -f .sources .sha512 .apk-version
  ( set +u; CARCH=x86_64; CBUILD=x86_64-alpine-linux-musl; CHOST="$CBUILD"; CTARGET="$CBUILD"; CTARGET_ARCH=x86_64
    srcdir=/tmp/src; builddir=/tmp/src; startdir="$PWD"
    . ./APKBUILD >/dev/null 2>&1
    echo "$pkgver-r$pkgrel" > .apk-version
    printf '%s\n' $source > .sources
    printf '%s\n' "${sha512sums:-}" | grep -v '^[[:space:]]*$' > .sha512 || true ) || true
  if [ ! -s .sources ]; then echo "APKBUILD 의 source= 를 해석하지 못함 — aports $ref" >> .reason; : > .fail; cd /out; continue; fi
  [ "$(cat .apk-version 2>/dev/null)" = "$ver" ] || echo "APKBUILD 판($(cat .apk-version 2>/dev/null))이 설치판($ver)과 다름 — aports $ref" >> .reason
  bad=""
  while read -r e; do
    [ -n "$e" ] || continue
    case "$e" in
      *::*) name="${e%%::*}"; url="${e#*::}" ;;
      *://*) name="${e##*/}"; url="$e" ;;
      *) name="$e"; url="$AP/$ref/$repo/$origin/$e" ;;
    esac
    alt=""; case "$url" in "$AP/"*) alt="$APM/${url#"$AP/"}" ;; esac
    wget -q -O "$name" "$url" 2>/dev/null || { [ -n "$alt" ] && wget -q -O "$name" "$alt" 2>/dev/null; } \
      || wget -q -O "$name" "https://distfiles.alpinelinux.org/distfiles/v$MAJMIN/$name" 2>/dev/null \
      || { rm -f "$name"; echo "받지 못함: $name ($url)" >> .reason; bad=1; }
  done < .sources
  if [ -s .sha512 ] && [ -z "$bad" ]; then sha512sum -c -s .sha512 || { echo "sha512 불일치" >> .reason; bad=1; }; fi
  if [ -z "$bad" ]; then : > .complete; else : > .fail; fi
  cd /out
done < /out/.request
[ -n "${HOST_UID:-}" ] && chown -R "$HOST_UID:${HOST_GID:-$HOST_UID}" /out
exit 0
"""


def _owner_env() -> dict[str, str]:
    if hasattr(os, "getuid"):
        return {"HOST_UID": str(os.getuid()), "HOST_GID": str(os.getgid())}
    return {}


def _listing(d: Path) -> list[Path]:
    return sorted(p for p in d.iterdir() if p.is_file() and not p.name.startswith("."))


class Fetcher:
    def __init__(self, cache: Path, docker: Docker, http: Http, extras: S.Extras):
        self.cache = cache
        self.docker = docker
        self.http = http
        self.extras = extras
        self.dirs: dict[tuple[str, str, str], Path] = {}   # 소스 항목 → 받은 파일이 있는 디렉터리

    def _dir(self, eco: str, name: str, version: str) -> Path:
        d = self.cache / eco / safe_dir(name, version)
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _done(self, item: S.SourceItem, d: Path, origin: str) -> None:
        item.status, item.origin = S.INCLUDED, origin
        self.dirs[item.key()] = d

    def deb(self, items: list[S.SourceItem], os_info: dict[str, str]) -> None:
        if not items:
            return
        codename = S.debian_codename(os_info)
        base = self.cache / "deb"
        base.mkdir(parents=True, exist_ok=True)
        if codename:
            todo = [it for it in items if not (base / safe_dir(it.name, it.version) / ".complete").exists()]
            if todo:
                (base / ".request").write_text(
                    "".join(f"{safe_dir(i.name, i.version)}\t{i.name}\t{i.version}\n" for i in todo), encoding="utf-8")
                log(f"  deb: apt-get source {len(todo)}건 (debian:{codename})")
                rc = self.docker.run_script(f"debian:{codename}-slim", DEB_SCRIPT, base, _owner_env())
                if rc != 0:
                    log(f"  deb: 소스 컨테이너 실패({rc}) — snapshot.debian.org 로 대체")
        for it in items:
            d = base / safe_dir(it.name, it.version)
            it.location = f"https://snapshot.debian.org/package/{it.name}/{urllib.parse.quote(it.version)}/"
            if (d / ".complete").exists():
                self._done(it, d, "apt-get source")
                continue
            d.mkdir(parents=True, exist_ok=True)
            for leftover in d.iterdir():          # apt-get source 가 남긴 일부 파일
                if leftover.is_file():
                    leftover.unlink()
            try:
                self._snapshot(it.name, it.version, d)
                (d / ".complete").touch()
                self._done(it, d, "snapshot.debian.org")
            except Exception as e:  # noqa: BLE001 — 사유를 목록에 남긴다
                it.status, it.origin = S.MISSING, ""
                it.reason = f"데비안 저장소·snapshot.debian.org 에서 해당 버전의 소스를 찾지 못함({_short(e)}) — 데비안 외 저장소의 패키지일 수 있음"

    def _snapshot(self, src: str, ver: str, dest: Path) -> None:
        q = urllib.parse.quote
        info = self.http.get_json(f"https://snapshot.debian.org/mr/package/{q(src)}/{q(ver)}/srcfiles?fileinfo=1")
        results = info.get("result") or []
        if not results:
            raise S.SourcesError("snapshot 에 파일 없음")
        for r in results:
            h = r["hash"]
            names = sorted({fi["name"] for fi in info.get("fileinfo", {}).get(h, [])})
            if not names:
                raise S.SourcesError(f"snapshot 파일 이름 없음 {h}")
            name = next((n for n in names if n.startswith(src)), names[0])
            if "/" in name or name.startswith("."):
                raise S.SourcesError(f"이상한 파일 이름 {name!r}")
            _, _, sha1, _ = self.http.download(f"https://snapshot.debian.org/file/{h}", dest / name)
            if sha1 != h:
                (dest / name).unlink(missing_ok=True)
                raise S.SourcesError(f"sha1 불일치 {name}")

    def apk(self, items: list[S.SourceItem], pkgs: list[S.OsPackage], os_info: dict[str, str]) -> None:
        if not items:
            return
        ver = os_info.get("version_id", "")
        majmin = ".".join(ver.split(".")[:2])
        commits = {(p.source, p.source_version): p.commit for p in pkgs if p.ecosystem == "apk"}
        base = self.cache / "apk"
        base.mkdir(parents=True, exist_ok=True)
        todo = [it for it in items if not (base / safe_dir(it.name, it.version) / ".complete").exists()]
        if todo and majmin:
            (base / ".request").write_text("".join(
                f"{safe_dir(i.name, i.version)}\t{i.name}\t{i.version}\t{commits.get((i.name, i.version), '')}\n" for i in todo),
                encoding="utf-8")
            log(f"  apk: aports 소스 {len(todo)}건 (alpine:{majmin})")
            self.docker.run_script(f"alpine:{majmin}", APK_SCRIPT, base, _owner_env())
        for it in items:
            d = base / safe_dir(it.name, it.version)
            commit = commits.get((it.name, it.version), "")
            ref = (d / ".aports-ref").read_text().split() if (d / ".aports-ref").exists() else [commit or f"v{ver}", "main"]
            it.location = f"https://gitlab.alpinelinux.org/alpine/aports/-/tree/{ref[0]}/{ref[1]}/{it.name}"
            reason = (d / ".reason").read_text(encoding="utf-8").strip() if (d / ".reason").exists() else ""
            if (d / ".complete").exists():
                self._done(it, d, "aports")
                it.reason = reason.replace("\n", "; ")
            else:
                it.status = S.MISSING
                it.reason = (reason or "알파인 소스 컨테이너를 실행하지 못함").replace("\n", "; ")

    def pypi(self, it: S.SourceItem) -> None:
        name = self.extras.sdist_map.get(S.normalize_pypi_name(it.name), it.name)
        try:
            data = self.http.get_json(f"https://pypi.org/pypi/{urllib.parse.quote(name)}/{urllib.parse.quote(it.version)}/json")
            sdists = [u for u in data.get("urls", []) if u.get("packagetype") == "sdist"]
            if not sdists:
                raise S.SourcesError(f"{name} {it.version} 의 sdist 가 PyPI 에 없음")
            u = sdists[0]
            d = self._dir("pypi", name, it.version)
            dest = d / u["filename"]
            if not dest.exists():
                _, sha, _, _ = self.http.download(u["url"], dest)
                if sha != u["digests"]["sha256"]:
                    dest.unlink()
                    raise S.SourcesError("sha256 불일치")
            self._done(it, d, "pypi sdist")
            it.location = u["url"]
        except Exception as e:  # noqa: BLE001
            it.status, it.reason = S.MISSING, f"sdist 를 받지 못함: {_short(e)}"

    def npm(self, it: S.SourceItem, lp: S.LangPackage | None) -> None:
        d = self._dir("npm", it.name, it.version)
        problems = []
        try:
            meta = self.http.get_json(f"https://registry.npmjs.org/{it.name.replace('/', '%2f')}/{urllib.parse.quote(it.version)}")
            dist = meta["dist"]
            dest = d / dist["tarball"].rsplit("/", 1)[-1]
            if not dest.exists():
                _, _, _, sha512 = self.http.download(dist["tarball"], dest)
                integ = dist.get("integrity", "")
                if integ.startswith("sha512-") and integ[7:] != sha512:
                    dest.unlink()
                    raise S.SourcesError("integrity 불일치")
        except Exception as e:  # noqa: BLE001
            problems.append(f"npm 묶음: {_short(e)}")
        versions = (lp.extra.get("versions") if lp else None) or {}
        for tmpl in self.extras.npm_sources.get(it.name, []):
            try:
                url = S.format_source_url(tmpl, it.version, versions)
                self._fetch_url(url, d, it.name)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{tmpl}: {_short(e)}")
        if _listing(d) and not problems:
            self._done(it, d, "npm")
        elif _listing(d):
            self._done(it, d, "npm")
            it.reason = (it.reason + "; " if it.reason else "") + "일부 받지 못함 — " + "; ".join(problems)
        else:
            it.status, it.reason = S.MISSING, "; ".join(problems)

    def _fetch_url(self, url: str, d: Path, name: str) -> None:
        dest = d / source_filename(url, name)
        if not dest.exists():
            self.http.download(url, dest)

    def download(self, it: S.SourceItem, urls: list[str], eco: str = "download") -> None:
        d = self._dir(eco, it.name, it.version)
        problems = []
        for url in urls:
            try:
                self._fetch_url(url, d, it.name)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{url}: {_short(e)}")
        if problems:
            it.status, it.reason = S.MISSING, "; ".join(problems)
        else:
            self._done(it, d, "url")


def source_filename(url: str, name: str) -> str:
    """받은 파일의 이름. 주소의 마지막 경로가 버전만으로 된 이름(GitHub 태그 묶음 등)이면 저장소 이름을 앞에 붙인다."""
    parsed = urllib.parse.urlparse(url)
    base = parsed.path.rsplit("/", 1)[-1] or "download"
    if re.match(r"v?\d", base):
        parts = [x for x in parsed.path.split("/") if x]
        prefix = parts[1] if parsed.netloc == "github.com" and len(parts) > 1 else name.rsplit("/", 1)[-1]
        base = f"{prefix}-{base}"
    return SAFE.sub("_", base)


def _short(e: Exception) -> str:
    text = f"{type(e).__name__}: {e}"
    return text if len(text) < 200 else text[:200] + "…"


# ── 묶음 작성 ─────────────────────────────────────────────────


class _ZstdSink:
    """tar 스트림을 zstd 로 압축하여 파일에 쓴다. Python 3.14 의 compression.zstd, 없으면 zstd 명령."""

    def __init__(self, path: Path):
        self.proc = None
        try:
            from compression import zstd  # type: ignore[import-not-found]

            self.f = zstd.ZstdFile(path, "w", level=ZSTD_LEVEL)
        except ImportError:
            if not shutil.which("zstd"):
                raise S.SourcesError("zstd 압축이 필요하다 — Python 3.14 이상 또는 zstd 명령") from None
            self.out = open(path, "wb")
            self.proc = subprocess.Popen(["zstd", "-q", "-T0", f"-{ZSTD_LEVEL}", "-c"], stdin=subprocess.PIPE, stdout=self.out)
            self.f = self.proc.stdin

    def write(self, data) -> int:
        return self.f.write(data)

    def close(self) -> None:
        self.f.close()
        if self.proc is not None:
            if self.proc.wait() != 0:
                raise S.SourcesError("zstd 실패")
            self.out.close()


def _tarinfo(name: str, size: int) -> tarfile.TarInfo:
    ti = tarfile.TarInfo(name)
    ti.size, ti.mode, ti.mtime, ti.uid, ti.gid, ti.uname, ti.gname = size, 0o644, 0, 0, 0, "", ""
    return ti


def write_parts(version: str, image: str, entries: list[tuple[str, Path | bytes]], out_dir: Path,
                limit: int = S.ASSET_LIMIT, margin: int = S.PART_MARGIN) -> list[dict[str, Any]]:
    """(묶음 안 경로, 파일 또는 내용) → 분할본 파일들. 각 분할본의 이름·크기·sha256 을 돌려준다."""
    sizes = [(arc, len(src) if isinstance(src, bytes) else src.stat().st_size) for arc, src in entries]
    parts = S.plan_parts(sizes, limit, margin)
    by_arc = dict(entries)
    assets = []
    for n, arcs in enumerate(parts, 1):
        name = S.part_name(version, image, n, len(parts))
        path = out_dir / name
        sink = _ZstdSink(path)
        try:
            with tarfile.open(fileobj=sink, mode="w|", format=tarfile.PAX_FORMAT) as tar:  # type: ignore[arg-type]
                for arc in arcs:
                    src = by_arc[arc]
                    if isinstance(src, bytes):
                        tar.addfile(_tarinfo(arc, len(src)), BytesIO(src))
                    else:
                        with open(src, "rb") as f:
                            tar.addfile(_tarinfo(arc, src.stat().st_size), f)
        finally:
            sink.close()
        h = hashlib.sha256()
        with open(path, "rb") as f:
            while chunk := f.read(1 << 20):
                h.update(chunk)
        assets.append({"name": name, "size": path.stat().st_size, "sha256": h.hexdigest(), "image": image, "part": n,
                       "parts": len(parts)})
    S.check_part_sizes({a["name"]: a["size"] for a in assets}, limit)
    return assets


def _file_sha(p: Path) -> str:
    h = hashlib.sha256()
    with open(p, "rb") as f:
        while chunk := f.read(1 << 20):
            h.update(chunk)
    return h.hexdigest()


# ── 이미지 하나 처리 ──────────────────────────────────────────


@dataclass
class Job:
    image: str
    reference: str          # 저장소@sha256:…
    dockerfile: Path | None = None


def collect_image(job: Job, version: str, out_dir: Path, cache: Path, extras: S.Extras, *, docker: Docker, http: Http,
                  download: bool = True, keep_image: bool = False, limit: int = S.ASSET_LIMIT) -> dict[str, Any]:
    log(f"[{job.image}] {job.reference}")
    docker.pull(job.reference)
    files, links, markers = docker.export(job.reference, S.wanted_member, S.native_marker)
    scan = scan_files(files, links, markers)
    del files, links
    S.apply_os_overrides(scan.os_packages, extras.os_overrides)
    log(f"  운영체제 패키지 {len(scan.os_packages)}개, 언어 패키지 {len(scan.language_packages)}개")

    os_items = S.group_os_sources(scan.os_packages)
    lang_items = S.lang_source_items(scan.language_packages, extras.sdist_map)
    dl_items: list[tuple[S.SourceItem, list[str]]] = []
    notes = list(scan.notes)
    entries = extras.downloads_for(job.image)
    dockerfile_text = job.dockerfile.read_text(encoding="utf-8") if job.dockerfile and job.dockerfile.is_file() else ""
    if dockerfile_text:
        for url in S.uncovered_downloads(dockerfile_text, job.image, extras):
            notes.append(f"Dockerfile 이 내려받는 주소가 sources-extras.json 에 없다(목록에 반영되지 않음): {url}")
    else:
        notes.append("이 이미지의 Dockerfile 을 찾지 못해 빌드 시 다운로드 대조를 생략했다")
    for entry in entries:
        try:
            dl_items.append(S.download_item(entry, dockerfile_text))
        except S.SourcesError as e:
            notes.append(f"{entry['name']}: {e}")

    for it in os_items:
        if it.needs_source:
            it.status = S.PENDING
    fetcher = Fetcher(cache, docker, http, extras)
    if download:
        direct = {}
        for i in os_items:
            if i.needs_source:
                urls = S.override_sources(i, extras.os_overrides)
                if urls is not None:
                    direct[i.key()] = urls
                    fetcher.download(i, urls, i.ecosystem)
                    if i.status == S.INCLUDED:
                        i.reason = (i.reason + "; " if i.reason else "") + "배포판 외 저장소의 패키지 — sources-extras.json 의 원 소스"
        fetcher.deb([i for i in os_items if i.ecosystem == "deb" and i.needs_source and i.key() not in direct], scan.os)
        fetcher.apk([i for i in os_items if i.ecosystem == "apk" and i.needs_source and i.key() not in direct],
                    scan.os_packages, scan.os)
        by_name = {(lp.ecosystem, lp.name, lp.version): lp for lp in scan.language_packages}
        for it in lang_items:
            if it.status != S.PENDING:
                continue
            if it.ecosystem == "pypi":
                fetcher.pypi(it)
            else:
                fetcher.npm(it, by_name.get(it.key()))
        for it, urls in dl_items:
            if it.status == S.PENDING:
                fetcher.download(it, urls)
    else:
        notes.append("내려받기를 생략한 실행(--no-download) — 소스 파일이 묶음에 없다")

    # 묶음 안 파일 배치: <이미지>/<구분>/<소스 디렉터리>/<파일>
    all_items = os_items + lang_items + [i for i, _ in dl_items]
    payload: list[tuple[str, Path | bytes]] = []
    for it in all_items:
        d = fetcher.dirs.get(it.key())
        if it.status != S.INCLUDED or d is None:
            continue
        for f in _listing(d):
            arc = f"{job.image}/{it.ecosystem}/{d.name}/{f.name}"
            it.files.append({"path": arc, "size": f.stat().st_size, "sha256": _file_sha(f)})
            payload.append((arc, f))

    fragment = {
        "format": S.FORMAT,
        "version": version,
        "image": job.image,
        "reference": job.reference,
        "os": {k: scan.os[k] for k in ("id", "version_id", "version_codename", "pretty_name") if k in scan.os},
        "os_packages": [S.os_package_dict(p) for p in scan.os_packages],
        "language_packages": [S.lang_package_dict(p) for p in scan.language_packages],
        "sources": [S.item_dict(i) for i in all_items],
        "notes": notes,
    }
    inner_index = {"version": version, "assets": [], "images": {job.image: fragment}}
    head: list[tuple[str, Path | bytes]] = [
        (f"{job.image}/inventory.json", _json_bytes(fragment)),
        (f"{job.image}/inventory.md", S.render_markdown(inner_index, per_image=job.image).encode("utf-8")),
    ]
    assets = write_parts(version, job.image, head + payload, out_dir, limit)
    fragment["assets"] = assets
    (out_dir / S.fragment_name(job.image)).write_bytes(_json_bytes(fragment))
    if not keep_image:
        docker.remove_image(job.reference)
    total = sum(a["size"] for a in assets)
    missing = [i for i in all_items if i.status == S.MISSING]
    log(f"  묶음 {len(assets)}개, {total}바이트; 포함 {sum(1 for i in all_items if i.status == S.INCLUDED)}, "
        f"확보 못 함 {len(missing)}")
    return fragment


def _json_bytes(obj: Any) -> bytes:
    return (json.dumps(obj, ensure_ascii=False, indent=2, sort_keys=True) + "\n").encode("utf-8")


def write_index(version: str, fragments: Iterable[dict[str, Any]], out_dir: Path, now: datetime) -> list[Path]:
    """색인 두 개와 SHA256SUMS 를 쓴다. SHA256SUMS 에는 분할본 전부와 색인 두 개가 들어간다."""
    index = S.merge_index(version, fragments, now)
    jpath, mpath = out_dir / S.index_json_name(version), out_dir / S.index_md_name(version)
    jdata = _json_bytes(index)
    mdata = S.render_markdown(index).encode("utf-8")
    jpath.write_bytes(jdata)
    mpath.write_bytes(mdata)
    entries = [(a["name"], a["sha256"]) for a in index["assets"]]
    entries += [(jpath.name, S.sha256_hex(jdata)), (mpath.name, S.sha256_hex(mdata))]
    spath = out_dir / S.sums_name(version)
    spath.write_text(S.sha256sums(entries), encoding="utf-8", newline="\n")
    return [jpath, mpath, spath]
