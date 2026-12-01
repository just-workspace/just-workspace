"""소스 묶음(대응 소스) — 순수 로직. docker·네트워크를 사용하지 않는다.

배포하는 이미지에 포함된 제3자 카피레프트 바이너리의 대응 소스를 릴리스 자산으로 첨부하기 위한 목록 산출·판정·분할을 담당한다.
이미지 조회와 내려받기는 `sourcefetch` 가 수행하며, 이 모듈은 그 결과(파일 내용·크기)만 다룬다.

자산 이름(릴리스에 첨부하는 파일):
  sources-<버전>-<이미지>.tar.zst          이미지별 소스 묶음(한도 이하)
  sources-<버전>-<이미지>.tar.zst.partNN   한도를 넘는 경우의 분할본(01부터). 각 분할본은 독립된 tar.zst 이다
  sources-<버전>-index.json                전체 목록(기계 판독)
  sources-<버전>-index.md                  전체 목록(사람이 읽는 형식)
  sources-<버전>-SHA256SUMS                위 파일 전부의 sha256(`sha256sum -c` 형식)
"""

from __future__ import annotations

import hashlib
import json
import posixpath
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime
from typing import Any, Iterable, Mapping

FORMAT = 1
# GitHub 릴리스 자산의 파일당 한도(2 GiB). 분할 시 tar 머리글·압축 틀 증가분을 고려하여 여유를 둔다.
ASSET_LIMIT = 2 * 1024**3
PART_MARGIN = 64 * 1024**2

ECOSYSTEMS = ("deb", "apk", "pypi", "npm", "download")

# 소스 항목의 상태
INCLUDED = "included"          # 묶음에 포함
IN_IMAGE = "in-image"          # 이미지 안에 소스 그대로 존재(순수 파이썬·JS) — 위치만 기재
NOT_REQUIRED = "not-required"  # 카피레프트 아님 — 목록에만 기재
MISSING = "missing"            # 확보하지 못함 — 사유 기재
PENDING = "pending"            # 내려받기를 생략한 실행(--no-download)
STATUSES = (INCLUDED, IN_IMAGE, NOT_REQUIRED, MISSING, PENDING)


class SourcesError(Exception):
    pass


# ── 자산 이름 ─────────────────────────────────────────────────

_NAME = re.compile(r"[a-z0-9][a-z0-9._-]*")


def _check_name(image: str) -> str:
    if not _NAME.fullmatch(image):
        raise SourcesError(f"이미지 이름이 자산 이름에 쓸 수 없는 꼴이다: {image!r}")
    return image


def bundle_name(version: str, image: str) -> str:
    return f"sources-{version}-{_check_name(image)}.tar.zst"


def part_name(version: str, image: str, number: int, total: int) -> str:
    """분할하지 않으면(total == 1) 확장자 그대로, 분할하면 `.partNN`(01부터, 2자리 이상)."""
    base = bundle_name(version, image)
    if total == 1:
        return base
    if not 1 <= number <= total:
        raise SourcesError(f"분할 번호가 범위 밖이다: {number}/{total}")
    return f"{base}.part{number:0{max(2, len(str(total)))}d}"


def index_json_name(version: str) -> str:
    return f"sources-{version}-index.json"


def index_md_name(version: str) -> str:
    return f"sources-{version}-index.md"


def sums_name(version: str) -> str:
    return f"sources-{version}-SHA256SUMS"


def fragment_name(image: str) -> str:
    """이미지별 목록 조각(릴리스 자산이 아님 — 색인 생성의 입력)."""
    return f"inventory-{_check_name(image)}.json"


# ── 라이선스 판정 ─────────────────────────────────────────────

# (계열, 정규식). 순서가 중요하다 — LGPL·AGPL 을 GPL 보다 먼저 판정하고, 판정된 부분은 지운 뒤 다음 계열을 본다.
_FAMILIES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("AGPL", re.compile(r"\bAGPL|Affero General Public", re.I)),
    ("LGPL", re.compile(r"\bLGPL|\bLesser General Public|\bLibrary General Public|\bGNU Library\b", re.I)),
    ("GFDL", re.compile(r"\bGFDL|\bFDL-\d|Free Documentation License", re.I)),
    ("GPL", re.compile(r"\bGPL|General Public Licen[sc]e", re.I)),
    ("MPL", re.compile(r"\bMPL\b|\bMPL-|Mozilla Public Licen[sc]e", re.I)),
    ("EPL", re.compile(r"\bEPL\b|\bEPL-|Eclipse Public Licen[sc]e", re.I)),
    ("CDDL", re.compile(r"\bCDDL|Common Development and Distribution", re.I)),
    ("CPL", re.compile(r"\bCPL-1|Common Public Licen[sc]e", re.I)),
    ("IPL", re.compile(r"\bIPL-1|IBM Public Licen[sc]e", re.I)),
    ("EUPL", re.compile(r"\bEUPL|European Union Public", re.I)),
    ("OSL", re.compile(r"\bOSL-\d|Open Software Licen[sc]e", re.I)),
    ("CeCILL", re.compile(r"CeCILL", re.I)),
    ("APSL", re.compile(r"\bAPSL|Apple Public Source", re.I)),
    ("Sleepycat", re.compile(r"Sleepycat", re.I)),
    ("MS-RL", re.compile(r"\bMS-RL\b|Microsoft Reciprocal", re.I)),
    ("QPL", re.compile(r"\bQPL\b|Q Public Licen[sc]e", re.I)),
)
COPYLEFT_FAMILIES = tuple(name for name, _ in _FAMILIES)


def copyleft_families(*texts: str) -> list[str]:
    """라이선스 표기·본문에서 카피레프트 계열을 찾는다(정렬된 고유 목록). 허용적 라이선스만 있으면 빈 목록."""
    found: set[str] = set()
    for text in texts:
        rest = text or ""
        for name, pattern in _FAMILIES:
            if pattern.search(rest):
                found.add(name)
                rest = pattern.sub(" ", rest)
    return sorted(found)


def license_verdict(licenses: Iterable[str], basis_text: str = "") -> bool | None:
    """True = 카피레프트 포함, False = 없음, None = 판정 근거 없음(라이선스 정보가 비어 있음)."""
    items = [x for x in licenses if x and x.strip()]
    if not items and not basis_text.strip():
        return None
    return bool(copyleft_families(*items, basis_text))


def summarize_licenses(licenses: Iterable[str], limit: int = 6) -> str:
    seen: list[str] = []
    for item in licenses:
        item = " ".join(item.split())
        if item and item not in seen:
            seen.append(item)
    if not seen:
        return "확인 불가"
    text = ", ".join(seen[:limit])
    return text + (f" 외 {len(seen) - limit}건" if len(seen) > limit else "")


# ── 데비안 ───────────────────────────────────────────────────


def parse_control_stanzas(text: str) -> list[dict[str, str]]:
    """deb822(dpkg status, DEP-5 copyright) 문단 → 필드 사전 목록. 이어지는 줄은 줄바꿈으로 연결한다(이름은 소문자)."""
    stanzas: list[dict[str, str]] = []
    cur: dict[str, str] = {}
    last: str | None = None
    for raw in text.replace("\r\n", "\n").split("\n"):
        if not raw.strip():
            if cur:
                stanzas.append(cur)
            cur, last = {}, None
            continue
        if raw[0] in " \t":
            if last is not None:
                cur[last] += "\n" + raw.strip()
            continue
        if raw.startswith("#"):
            continue
        name, sep, value = raw.partition(":")
        if not sep:
            continue
        last = name.strip().lower()
        cur[last] = value.strip()
    if cur:
        stanzas.append(cur)
    return stanzas


@dataclass
class OsPackage:
    ecosystem: str          # deb | apk
    name: str
    version: str
    source: str
    source_version: str
    arch: str = ""
    licenses: list[str] = field(default_factory=list)
    license_basis: str = ""   # 판정 근거(copyright 파일의 형식, apk 의 L: 등)
    copyleft: bool | None = None
    families: list[str] = field(default_factory=list)
    commit: str = ""          # apk 의 aports 커밋(c:)
    built_using: list[list[str]] = field(default_factory=list)   # 정적 링크한 소스 [[소스, 버전]] (Built-Using·Static-Built-Using)


_SOURCE_FIELD = re.compile(r"^(\S+)(?:\s+\(([^)]+)\))?$")


def parse_dpkg_status(text: str) -> list[OsPackage]:
    """`/var/lib/dpkg/status`(또는 distroless 의 status.d 파일들을 이은 것) → 설치된 패키지.

    `dpkg-query -W -f '${source:Package} ${source:Version}'` 와 같은 규칙: Source 필드가 없으면 패키지 이름·버전,
    버전 없는 Source 는 패키지 버전(binNMU 가 아닌 경우)을 쓴다.
    """
    out: list[OsPackage] = []
    for st in parse_control_stanzas(text):
        name, version = st.get("package"), st.get("version")
        if not name or not version:
            continue
        status = st.get("status")
        if status is not None and not status.endswith(" installed"):
            continue
        src, src_ver = name, version
        if st.get("source"):
            m = _SOURCE_FIELD.match(st["source"])
            if m:
                src = m.group(1)
                src_ver = m.group(2) or version
        pkg = OsPackage("deb", name, version, src, src_ver, st.get("architecture", ""))
        pkg.built_using = parse_built_using(st.get("built-using", ""), st.get("static-built-using", ""))
        out.append(pkg)
    return sorted(out, key=lambda p: (p.name, p.arch))


_BUILT_USING = re.compile(r"^\s*([a-z0-9][a-z0-9+.-]*)\s*\(\s*=\s*([^)\s]+)\s*\)\s*$")


def parse_built_using(*fields: str) -> list[list[str]]:
    """`Built-Using: a (= 1.0), b (= 2:3-1)` → [[a, 1.0], [b, 2:3-1]]. 정적 링크된 라이브러리의 소스 패키지."""
    out: list[list[str]] = []
    for value in fields:
        for part in " ".join(value.split()).split(","):
            m = _BUILT_USING.match(part)
            if m and [m.group(1), m.group(2)] not in out:
                out.append([m.group(1), m.group(2)])
    return out


@dataclass
class CopyrightInfo:
    machine_readable: bool
    licenses: list[str]           # 바이너리에 해당하는 라이선스(패키징 파일 debian/* 만 대상인 문단 제외)
    packaging_only: list[str]     # debian/* 에만 적용되는 라이선스(참고)


def _license_name(value: str) -> str:
    return value.split("\n", 1)[0].strip()


def parse_debian_copyright(text: str) -> CopyrightInfo:
    """`/usr/share/doc/<패키지>/copyright` 를 해석한다.

    DEP-5(기계 판독) 형식이면 문단별 `License:` 의 첫 줄을 모은다. `Files:` 가 전부 `debian/` 아래인 문단은 패키징에만 해당하므로
    바이너리 라이선스에서 뺀다. 자유 형식이면 본문 전체를 판정 근거로 쓴다(이 경우 licenses 는 본문에서 찾은 계열 이름).
    """
    head = text.lstrip()[:400]
    if re.match(r"(?i)format(-specification)?:\s*\S*(dep-?5|copyright-format)", head) or "copyright-format/1.0" in head:
        binary: list[str] = []
        packaging: list[str] = []
        stanzas = parse_control_stanzas(text)
        for st in stanzas[1:] if stanzas and "format" in stanzas[0] else stanzas:
            lic = st.get("license")
            if not lic or "files" not in st:
                continue
            files = st["files"].split()
            name = _license_name(lic)
            if files and all(f == "debian" or f.startswith("debian/") for f in files):
                packaging.append(name)
            else:
                binary.append(name)
        if binary or packaging:
            return CopyrightInfo(True, _uniq(binary), _uniq(packaging))
    return CopyrightInfo(False, copyleft_families(text) or (["허용적 또는 기타(본문 기준)"] if text.strip() else []), [])


def _uniq(items: Iterable[str]) -> list[str]:
    out: list[str] = []
    for i in items:
        if i and i not in out:
            out.append(i)
    return out


def apply_debian_copyright(pkg: OsPackage, text: str | None) -> None:
    if text is None:
        pkg.licenses, pkg.license_basis, pkg.copyleft, pkg.families = [], "copyright 파일 없음", None, []
        return
    info = parse_debian_copyright(text)
    pkg.licenses = info.licenses
    if info.machine_readable:
        pkg.license_basis = "copyright(DEP-5)"
        pkg.families = copyleft_families(*info.licenses)
        pkg.copyleft = bool(pkg.families) if info.licenses else (None if not info.packaging_only else False)
    else:
        pkg.license_basis = "copyright(자유 형식 본문)"
        pkg.families = copyleft_families(text)
        pkg.copyleft = bool(pkg.families) if text.strip() else None


def _link_target(link_path: str, target: str) -> str:
    if target.startswith("/"):
        return posixpath.normpath(target).lstrip("/")
    return posixpath.normpath(posixpath.join(posixpath.dirname(link_path), target))


def resolve_doc_path(name: str, files: Mapping[str, bytes], links: Mapping[str, str]) -> str | None:
    """패키지의 copyright 파일 경로. `/usr/share/doc/<이름>` 또는 그 안의 copyright 가 링크이면 따라간다."""
    cur = f"usr/share/doc/{name}"
    for _ in range(8):
        path = f"{cur}/copyright"
        seen = set()
        while path in links and path not in files and path not in seen:
            seen.add(path)
            path = _link_target(path, links[path])
        if path in files:
            return path
        if cur in links:
            cur = _link_target(cur, links[cur])
            continue
        return None
    return None


# ── 알파인 ───────────────────────────────────────────────────


def parse_apk_installed(text: str) -> list[OsPackage]:
    """`/lib/apk/db/installed` → 설치된 패키지. 라이선스는 L:(SPDX 식), 소스 패키지는 o:(origin), 커밋은 c:."""
    out: list[OsPackage] = []
    cur: dict[str, str] = {}

    def flush():
        if cur.get("P") and cur.get("V"):
            lic = cur.get("L", "")
            fam = copyleft_families(lic)
            out.append(OsPackage(
                "apk", cur["P"], cur["V"], cur.get("o") or cur["P"], cur["V"], cur.get("A", ""),
                [lic] if lic else [], "apk L:", (bool(fam) if lic else None), fam, cur.get("c", ""),
            ))

    for line in text.replace("\r\n", "\n").split("\n"):
        if not line.strip():
            flush()
            cur = {}
            continue
        key, sep, value = line.partition(":")
        if sep and len(key) == 1 and key not in cur:
            cur[key] = value
    flush()
    return sorted(out, key=lambda p: p.name)


def parse_os_release(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in text.splitlines():
        key, sep, value = line.partition("=")
        if sep and key.strip() and not key.startswith("#"):
            out[key.strip().lower()] = value.strip().strip('"').strip("'")
    return out


_DEBIAN_CODENAMES = {"10": "buster", "11": "bullseye", "12": "bookworm", "13": "trixie", "14": "forky", "15": "duke"}


def debian_codename(os_info: Mapping[str, str]) -> str | None:
    """os-release 의 배포판 이름. distroless 처럼 VERSION_CODENAME 이 없으면 VERSION_ID 로 정한다."""
    if os_info.get("version_codename"):
        return os_info["version_codename"]
    if os_info.get("id") == "debian":
        return _DEBIAN_CODENAMES.get(os_info.get("version_id", "").split(".")[0])
    return None


# ── 언어 패키지 ───────────────────────────────────────────────


@dataclass
class LangPackage:
    ecosystem: str        # pypi | npm
    name: str
    version: str
    licenses: list[str]
    copyleft: bool | None
    families: list[str]
    pure: bool            # 이미지 안의 파일이 곧 소스인가(순수 파이썬·JS, 네이티브 바이너리 없음)
    path: str             # 이미지 안의 위치
    extra: dict[str, Any] = field(default_factory=dict)


def _email_headers(text: str) -> list[tuple[str, str]]:
    """METADATA(RFC 822 꼴) 머리글만 해석한다 — 본문(설명)은 무시."""
    out: list[tuple[str, str]] = []
    for line in text.replace("\r\n", "\n").split("\n"):
        if not line:
            break
        if line[0] in " \t" and out:
            out[-1] = (out[-1][0], out[-1][1] + "\n" + line.strip())
            continue
        k, sep, v = line.partition(":")
        if sep:
            out.append((k.strip().lower(), v.strip()))
    return out


def normalize_pypi_name(name: str) -> str:
    return re.sub(r"[-_.]+", "-", name).lower()


def parse_python_metadata(metadata: str, wheel: str | None, record: str | None, path: str) -> LangPackage | None:
    headers = _email_headers(metadata)
    get = lambda k: next((v for n, v in headers if n == k), "")  # noqa: E731
    name, version = get("name"), get("version")
    if not name or not version:
        return None
    licenses: list[str] = []
    expr = get("license-expression")
    if expr:
        licenses.append(expr)
    classifiers = [v.split("::")[-1].strip() for n, v in headers if n == "classifier" and v.startswith("License ::")]
    licenses += [c for c in classifiers if c not in ("OSI Approved",)]
    lic = get("license")
    if lic and not expr:
        first = lic.strip().split("\n", 1)[0].strip()
        licenses.append(first[:120] if len(lic) < 200 else first[:120] + " (본문 일부)")
        basis = lic
    else:
        basis = ""
    licenses = _uniq(licenses)
    fam = copyleft_families(*licenses, basis)
    pure = True
    if wheel is not None and re.search(r"(?im)^Root-Is-Purelib:\s*false", wheel):
        pure = False
    if record is not None and re.search(r"(?m)\.(so(\.\d+)*|pyd|dylib)(,|$)", record):
        pure = False
    return LangPackage("pypi", name, version, licenses, (bool(fam) if (licenses or basis) else None), fam, pure, path)


def parse_npm_package(text: str, path: str, versions_json: str | None = None) -> LangPackage | None:
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict):
        return None
    name, version = data.get("name"), data.get("version")
    if not isinstance(name, str) or not isinstance(version, str) or not name or not version:
        return None
    lic = data.get("license")
    licenses: list[str] = []
    if isinstance(lic, str):
        licenses.append(lic)
    elif isinstance(lic, dict) and isinstance(lic.get("type"), str):
        licenses.append(lic["type"])
    for item in data.get("licenses") or []:
        if isinstance(item, dict) and isinstance(item.get("type"), str):
            licenses.append(item["type"])
    licenses = _uniq(licenses)
    fam = copyleft_families(*licenses)
    # 네이티브 바이너리 동봉 패키지 표시: os/cpu 제한 또는 binary 필드(prebuild) — 판정은 보수적으로
    pure = not (data.get("os") or data.get("cpu") or data.get("binary") or data.get("gypfile"))
    extra: dict[str, Any] = {}
    repo = data.get("repository")
    if isinstance(repo, dict):
        repo = repo.get("url")
    if isinstance(repo, str):
        extra["repository"] = repo
    if versions_json:
        try:
            v = json.loads(versions_json)
            if isinstance(v, dict):
                extra["versions"] = {str(k): str(x) for k, x in v.items()}
        except ValueError:
            pass
    return LangPackage("npm", name, version, licenses, (bool(fam) if licenses else None), fam, pure, path, extra)


_DIST_INFO = re.compile(r"(^|/)(site-packages|dist-packages)/([^/]+)\.dist-info/(METADATA|WHEEL|RECORD)$")
_NPM_PKG = re.compile(r"(^|/)node_modules/((?:@[^/]+/)?[^/@][^/]*)/(package\.json|versions\.json)$")


_NATIVE = re.compile(r"(^|/)node_modules/.+\.(node|wasm|so(\.\d+)*)$")


def native_marker(path: str) -> bool:
    """npm 패키지 안의 네이티브 바이너리(.node·.wasm·.so) — 내용은 읽지 않고 경로만 기록하여 순수 JS 여부를 판정한다."""
    return bool(_NATIVE.search(path))


def has_native_files(package_dir: str, markers: Iterable[str]) -> bool:
    """패키지 디렉터리(중첩 node_modules 제외)에 네이티브 바이너리가 있는가."""
    prefix, nested = package_dir + "/", package_dir + "/node_modules/"
    return any(m.startswith(prefix) and not m.startswith(nested) for m in markers)


def python_dist_dirs(paths: Iterable[str]) -> list[str]:
    """`…/site-packages/<이름>.dist-info` 디렉터리 목록. 데비안 패키지가 설치한 dist-packages 는 deb 목록이 담당하므로 제외."""
    dirs = set()
    for p in paths:
        m = _DIST_INFO.search(p)
        if m and m.group(2) == "site-packages":
            dirs.add(p.rsplit("/", 1)[0])
    return sorted(dirs)


def npm_package_dirs(paths: Iterable[str]) -> list[str]:
    dirs = set()
    for p in paths:
        m = _NPM_PKG.search(p)
        if m and m.group(3) == "package.json":
            dirs.add(p.rsplit("/", 1)[0])
    return sorted(dirs)


def wanted_member(path: str) -> bool:
    """이미지 파일 시스템에서 목록 산출에 필요한 파일인가(`docker export` 의 경로, 앞의 `/` 없음)."""
    if path in ("etc/os-release", "usr/lib/os-release", "var/lib/dpkg/status", "lib/apk/db/installed", "usr/lib/apk/db/installed"):
        return True
    if path.startswith("var/lib/dpkg/status.d/") and not path.endswith(".md5sums"):
        return True
    if path.startswith("usr/share/doc/"):
        parts = path.split("/")
        return len(parts) == 4 or (len(parts) == 5 and parts[4] == "copyright")
    return bool(_DIST_INFO.search(path) or _NPM_PKG.search(path))


# ── 소스 항목(목록의 단위) ────────────────────────────────────


@dataclass
class SourceItem:
    ecosystem: str
    name: str
    version: str
    binaries: list[str]
    licenses: list[str]
    families: list[str]
    copyleft: bool | None
    status: str = NOT_REQUIRED
    origin: str = ""                  # 확보 경로(apt, snapshot.debian.org, aports, pypi, npm, url)
    location: str = ""                # 공개 위치(주소)
    reason: str = ""                  # 상태의 사유
    files: list[dict[str, Any]] = field(default_factory=list)   # 묶음 안의 파일: path, size, sha256

    @property
    def needs_source(self) -> bool:
        """카피레프트이거나 판정할 수 없으면 소스를 확보한다(판정 불가는 보수적으로 포함)."""
        return self.copyleft is not False

    def key(self) -> tuple[str, str, str]:
        return (self.ecosystem, self.name, self.version)


def group_os_sources(packages: Iterable[OsPackage]) -> list[SourceItem]:
    """바이너리 패키지 → 소스 패키지(같은 소스·버전끼리 병합). 라이선스·카피레프트는 바이너리들의 합집합으로 판정한다."""
    groups: dict[tuple[str, str, str], SourceItem] = {}
    packages_list = list(packages)
    for p in packages_list:
        k = (p.ecosystem, p.source, p.source_version)
        item = groups.get(k)
        if item is None:
            item = groups[k] = SourceItem(p.ecosystem, p.source, p.source_version, [], [], [], p.copyleft)
        item.binaries = sorted(set(item.binaries) | {p.name})
        item.licenses = _uniq(item.licenses + p.licenses)
        item.families = sorted(set(item.families) | set(p.families))
        item.copyleft = _merge_verdict(item.copyleft, p.copyleft)
    # 정적 링크한 라이브러리의 소스(Built-Using). 해당 라이브러리의 copyright 파일은 이미지에 없으므로 판정 불가 → 소스 확보 대상
    for p in packages_list:
        for src, ver in p.built_using:
            k = (p.ecosystem, src, ver)
            item = groups.get(k)
            if item is None:
                item = groups[k] = SourceItem(p.ecosystem, src, ver, [], [], [], None,
                                              reason="정적 링크(Built-Using)된 라이브러리의 소스")
            item.binaries = sorted(set(item.binaries) | {f"{p.name} (Built-Using)"})
    return sorted(groups.values(), key=SourceItem.key)


def _merge_verdict(a: bool | None, b: bool | None) -> bool | None:
    if a is True or b is True:
        return True
    if a is None or b is None:
        return None
    return False


def lang_source_items(packages: Iterable[LangPackage], sdist_map: Mapping[str, str]) -> list[SourceItem]:
    out: dict[tuple[str, str, str], SourceItem] = {}
    for p in packages:
        item = SourceItem(p.ecosystem, p.name, p.version, [p.name], p.licenses, p.families, p.copyleft)
        if p.ecosystem == "pypi":
            item.location = f"https://pypi.org/project/{normalize_pypi_name(p.name)}/{p.version}/"
            src = sdist_map.get(normalize_pypi_name(p.name))
            if src:
                item.reason = f"바이너리 휠 — 소스는 {src} {p.version} 의 sdist"
        else:
            item.location = f"https://www.npmjs.com/package/{p.name}/v/{p.version}"
            if p.extra.get("repository"):
                item.reason = f"저장소 {p.extra['repository']}"
        if not item.needs_source:
            item.status = NOT_REQUIRED
        elif p.pure:
            item.status = IN_IMAGE
            kind = "순수 파이썬" if p.ecosystem == "pypi" else "JavaScript"
            item.reason = f"{kind} — 이미지의 {p.path} 에 소스가 그대로 포함됨"
        else:
            item.status = PENDING
        out.setdefault(item.key(), item)
    return sorted(out.values(), key=SourceItem.key)


# ── 묶음 분할 ─────────────────────────────────────────────────


def plan_parts(sizes: list[tuple[str, int]], limit: int = ASSET_LIMIT, margin: int = PART_MARGIN) -> list[list[str]]:
    """묶음에 넣을 (경로, 크기) 를 순서대로 분할본에 배정한다(파일 경계에서만 자른다).

    한 분할본의 원본 크기 합이 `limit - margin` 을 넘지 않게 한다. 소스 파일은 대부분 이미 압축되어 있어 zstd 결과가
    원본보다 크게 줄지 않으므로 원본 크기 기준으로 계획하고, 압축 후 실제 크기를 다시 확인한다(`check_part_sizes`).
    같은 디렉터리(소스 패키지)의 파일은 가능하면 같은 분할본에 둔다 — 디렉터리 단위로 먼저 묶어 배정한다.
    """
    budget = limit - margin
    if budget <= 0:
        raise SourcesError("분할 한도가 여유분보다 작다")
    groups: list[tuple[str, list[tuple[str, int]]]] = []
    for path, size in sizes:
        if size > budget:
            raise SourcesError(f"한 파일이 분할 한도를 넘는다: {path} ({size}바이트 > {budget}바이트)")
        d = path.rsplit("/", 1)[0] if "/" in path else ""
        if groups and groups[-1][0] == d:
            groups[-1][1].append((path, size))
        else:
            groups.append((d, [(path, size)]))
    parts: list[list[str]] = [[]]
    used = 0
    for _, files in groups:
        total = sum(s for _, s in files)
        if total <= budget and used + total > budget and parts[-1]:
            parts.append([])
            used = 0
        for path, size in files:
            if used + size > budget and parts[-1]:
                parts.append([])
                used = 0
            parts[-1].append(path)
            used += size
    return parts


def check_part_sizes(sizes: Mapping[str, int], limit: int = ASSET_LIMIT) -> None:
    over = {n: s for n, s in sizes.items() if s > limit}
    if over:
        raise SourcesError("압축 후에도 자산 한도를 넘는 분할본: " + ", ".join(f"{n}({s})" for n, s in sorted(over.items())))


# ── Dockerfile 다운로드 대조 ───────────────────────────────────

_ARG = re.compile(r"^\s*ARG\s+([A-Za-z_][A-Za-z0-9_]*)=(\S*)\s*$", re.M)
_URL = re.compile(r"https?://[^\s\"'<>|;)]+")


def dockerfile_args(text: str) -> dict[str, str]:
    return {k: v.strip('"').strip("'") for k, v in _ARG.findall(text)}


def dockerfile_downloads(text: str) -> list[str]:
    """RUN 단계에서 curl·wget 으로 내려받는 주소(ARG 기본값 치환 전 원문). 줄 이음(\\)을 합쳐 명령 단위로 본다."""
    joined = re.sub(r"\\\r?\n", " ", text)
    urls: list[str] = []
    for line in joined.splitlines():
        if not re.match(r"\s*RUN\b", line):
            continue
        for cmd in re.split(r"&&|\|\||;", line):
            if re.search(r"\b(curl|wget)\b", cmd):
                for u in _URL.findall(cmd):
                    u = u.rstrip("\\").rstrip("\"'")
                    if u not in urls:
                        urls.append(u)
    return urls


def expand_args(text: str, args: Mapping[str, str]) -> str:
    def sub(m):
        name = m.group(1) or m.group(2)
        return args.get(name, m.group(0))
    return re.sub(r"\$\{([A-Za-z_][A-Za-z0-9_]*)\}|\$([A-Za-z_][A-Za-z0-9_]*)", sub, text)


@dataclass
class Extras:
    """`release/sources-extras.json` — 패키지 관리자 밖에서 이미지에 들어가는 구성 요소와 보조 규칙."""

    downloads: list[dict[str, Any]]
    ignore_urls: list[dict[str, Any]]
    sdist_map: dict[str, str]
    npm_sources: dict[str, list[str]]
    os_overrides: dict[str, dict[str, Any]] = field(default_factory=dict)

    @classmethod
    def from_bytes(cls, data: bytes) -> "Extras":
        d = json.loads(data)
        if d.get("format") != 1:
            raise SourcesError(f"sources-extras.json: 모르는 형식 버전 {d.get('format')!r}")
        downloads = d.get("downloads") or []
        for item in downloads:
            for k in ("image", "dockerfile", "name", "url", "license", "location", "source_urls"):
                if k not in item:
                    raise SourcesError(f"sources-extras.json: downloads 항목에 {k} 가 없다: {item.get('name')!r}")
        return cls(
            downloads,
            d.get("ignore_urls") or [],
            {normalize_pypi_name(k): v for k, v in (d.get("pypi_sdist_map") or {}).items()},
            dict(d.get("npm_extra_sources") or {}),
            dict(d.get("os_overrides") or {}),
        )

    def downloads_for(self, image: str) -> list[dict[str, Any]]:
        return [x for x in self.downloads if x["image"] == image]


def apply_os_overrides(packages: Iterable[OsPackage], overrides: Mapping[str, Mapping[str, Any]]) -> None:
    """copyright 파일이 없는 외부 저장소 패키지 등의 라이선스를 extras 의 값으로 채운다. 키는 `<구분>:<소스 패키지>`."""
    for p in packages:
        o = overrides.get(f"{p.ecosystem}:{p.source}")
        if not o:
            continue
        p.licenses = [o["license"]]
        p.families = copyleft_families(o["license"])
        p.copyleft = bool(p.families)
        p.license_basis = "sources-extras.json" + (f" — {o['note']}" if o.get("note") else "")


def upstream_version(version: str) -> str:
    """데비안 버전 → 원 버전(에포크·데비안 개정 제거). `2:1.2.3-4` → `1.2.3`."""
    v = version.split(":", 1)[1] if ":" in version else version
    return v.rsplit("-", 1)[0] if "-" in v else v


def override_sources(item: "SourceItem", overrides: Mapping[str, Mapping[str, Any]]) -> list[str] | None:
    """os_overrides 에 source_urls 가 있으면 그 주소들({version}, {upstream} 치환). 없으면 None(배포판 경로로 받는다)."""
    o = overrides.get(f"{item.ecosystem}:{item.name}")
    if not o or not o.get("source_urls"):
        return None
    if o.get("location"):
        item.location = o["location"]
    return [u.format(version=item.version, upstream=upstream_version(item.version)) for u in o["source_urls"]]


def format_source_url(template: str, version: str, versions: Mapping[str, str]) -> str:
    """extras 주소 틀: {version}, {versions[키]}, {majmin[키]}(키 버전의 앞 두 자리)."""
    majmin = {k: ".".join(v.split(".")[:2]) for k, v in versions.items()}
    return template.format(version=version, versions=versions, majmin=majmin)


def uncovered_downloads(dockerfile_text: str, image: str, extras: Extras) -> list[str]:
    """Dockerfile 의 curl·wget 주소 중 extras 에 구성 요소(downloads)나 제외 사유(ignore_urls)로 기재되지 않은 것."""
    known = {x["url"] for x in extras.downloads_for(image)} | {x["url"] for x in extras.ignore_urls}
    return [u for u in dockerfile_downloads(dockerfile_text) if u not in known]


def download_item(entry: Mapping[str, Any], dockerfile_text: str) -> tuple[SourceItem, list[str]]:
    """extras 의 downloads 항목 → (소스 항목, 내려받을 소스 주소들). 버전은 Dockerfile 의 ARG 기본값."""
    args = dockerfile_args(dockerfile_text)
    version = args.get(entry.get("version_arg", ""), entry.get("version", ""))
    if not version:
        raise SourcesError(f"{entry['name']}: 버전을 정할 수 없다(version_arg 의 ARG 기본값 또는 version)")
    lic = entry["license"]
    fam = copyleft_families(lic)
    item = SourceItem("download", entry["name"], version, [expand_args(entry["url"], args)], [lic], fam, bool(fam))
    item.location = entry["location"]
    item.reason = entry.get("note", "")
    urls = [u.format(version=version) for u in entry["source_urls"]]
    item.status = PENDING if item.needs_source else NOT_REQUIRED
    return item, urls


# ── 목록 조각·색인 ────────────────────────────────────────────


def item_dict(item: SourceItem) -> dict[str, Any]:
    d = asdict(item)
    d["needs_source"] = item.needs_source
    return d


def os_package_dict(p: OsPackage) -> dict[str, Any]:
    return asdict(p)


def lang_package_dict(p: LangPackage) -> dict[str, Any]:
    return asdict(p)


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def merge_index(version: str, fragments: Iterable[Mapping[str, Any]], generated: datetime) -> dict[str, Any]:
    images: dict[str, Any] = {}
    assets: list[dict[str, Any]] = []
    for frag in fragments:
        if frag.get("format") != FORMAT:
            raise SourcesError(f"목록 조각의 형식 버전이 다르다: {frag.get('format')!r}")
        name = frag["image"]
        if frag.get("version") != version:
            raise SourcesError(f"{name}: 목록 조각의 버전({frag.get('version')})이 {version} 과 다르다")
        if name in images:
            raise SourcesError(f"같은 이미지의 목록 조각이 두 번 있다: {name}")
        images[name] = {k: v for k, v in frag.items() if k not in ("format", "version", "image")}
        assets.extend(frag.get("assets") or [])
    if not images:
        raise SourcesError("목록 조각이 하나도 없다")
    names = [a["name"] for a in assets]
    if len(names) != len(set(names)):
        raise SourcesError("자산 이름이 겹친다")
    totals = {s: 0 for s in STATUSES}
    for img in images.values():
        for it in img.get("sources", []):
            totals[it["status"]] = totals.get(it["status"], 0) + 1
    return {
        "format": FORMAT,
        "version": version,
        "generated": generated.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "assets": sorted(assets, key=lambda a: a["name"]),
        "totals": {"bytes": sum(a["size"] for a in assets), "sources_by_status": totals},
        "images": dict(sorted(images.items())),
    }


def sha256sums(entries: Iterable[tuple[str, str]]) -> str:
    """(이름, sha256) → `sha256sum -c` 가 읽는 형식(이름 정렬, LF)."""
    lines = [f"{sha}  {name}" for name, sha in sorted(entries)]
    for name, sha in sorted(entries):
        if not re.fullmatch(r"[0-9a-f]{64}", sha) or "/" in name or "\n" in name:
            raise SourcesError(f"SHA256SUMS 에 넣을 수 없는 항목: {name!r}")
    return "\n".join(lines) + "\n"


_STATUS_KO = {
    INCLUDED: "묶음에 포함",
    IN_IMAGE: "이미지에 소스 포함",
    NOT_REQUIRED: "해당 없음",
    MISSING: "확보 못 함",
    PENDING: "미수집",
}


def _cell(text: Any) -> str:
    return str(text if text not in (None, "") else "—").replace("|", "\\|").replace("\n", " ")


def _verdict(v: bool | None) -> str:
    return {True: "예", False: "아니오", None: "판정 불가"}[v]


def render_markdown(index: Mapping[str, Any], *, per_image: str | None = None) -> str:
    """사람이 읽는 목록. per_image 를 주면 해당 이미지만(묶음 안에 넣는 판)."""
    version = index["version"]
    lines = [f"# 소스 묶음 목록 — {version}", ""]
    lines += [
        "이 목록은 릴리스의 컨테이너 이미지에 포함된 제3자 구성 요소와, 카피레프트 라이선스 구성 요소의 대응 소스 위치를 기재한다.",
        "카피레프트 판정은 데비안 copyright 파일·알파인 패키지의 라이선스 필드·파이썬 배포 메타데이터·npm 의 license 필드를 기준으로 한다.",
        "판정할 수 없는 항목은 카피레프트로 간주하여 소스를 확보한다.",
        "",
    ]
    if per_image is None:
        lines += ["## 자산", "", "| 파일 | 크기(바이트) | SHA-256 |", "|---|---:|---|"]
        for a in index["assets"]:
            lines.append(f"| `{a['name']}` | {a['size']} | `{a['sha256']}` |")
        lines += ["", "분할본(`.partNN`)은 각각 독립된 tar.zst 이다. 하나씩 풀거나 `cat <이름>.part* | zstd -d | tar -xi` 로 한 번에 푼다.", ""]
    for name, img in index["images"].items():
        if per_image is not None and name != per_image:
            continue
        os_ = img.get("os") or {}
        lines += [f"## {name}", "", f"- 이미지: `{img['reference']}`",
                  f"- 운영체제: {os_.get('pretty_name') or os_.get('id') or '확인 불가'}"]
        srcs = img.get("sources", [])
        counts = {s: sum(1 for x in srcs if x["status"] == s) for s in STATUSES}
        lines.append("- 소스 항목: " + ", ".join(f"{_STATUS_KO[s]} {counts[s]}" for s in STATUSES if counts[s]))
        lines.append("")
        lines += ["### 카피레프트·판정 불가 구성 요소의 소스", "",
                  "| 구분 | 이름 | 버전 | 라이선스 | 상태 | 위치·사유 |", "|---|---|---|---|---|---|"]
        for it in srcs:
            if not it.get("needs_source"):
                continue
            where = it.get("reason") or ""
            if it.get("location"):
                where = (where + " · " if where else "") + it["location"]
            lines.append("| " + " | ".join(_cell(x) for x in (
                it["ecosystem"], it["name"], it["version"], summarize_licenses(it["licenses"]),
                _STATUS_KO[it["status"]], where)) + " |")
        lines += ["", "### 운영체제 패키지 전체", "",
                  "| 패키지 | 버전 | 소스 패키지 | 소스 버전 | 라이선스 | 카피레프트 |", "|---|---|---|---|---|---|"]
        for p in img.get("os_packages", []):
            lines.append("| " + " | ".join(_cell(x) for x in (
                p["name"], p["version"], p["source"], p["source_version"], summarize_licenses(p["licenses"]),
                _verdict(p["copyleft"]))) + " |")
        langs = img.get("language_packages", [])
        if langs:
            lines += ["", "### 언어 패키지(pip·npm)", "",
                      "| 구분 | 이름 | 버전 | 라이선스 | 카피레프트 | 이미지 안의 형태 |", "|---|---|---|---|---|---|"]
            for p in langs:
                lines.append("| " + " | ".join(_cell(x) for x in (
                    p["ecosystem"], p["name"], p["version"], summarize_licenses(p["licenses"]), _verdict(p["copyleft"]),
                    "소스 그대로" if p["pure"] else "바이너리 포함")) + " |")
        notes = img.get("notes") or []
        if notes:
            lines += ["", "### 참고", ""] + [f"- {n}" for n in notes]
        lines.append("")
    return "\n".join(lines)


def matrix_dockerfiles(workflow_text: str) -> dict[str, str]:
    """빌드 워크플로(build-images.yml)의 매트릭스에서 이미지 이름 → Dockerfile 경로. YAML 라이브러리 없이 읽는다."""
    out: dict[str, str] = {}
    current: str | None = None
    for line in workflow_text.splitlines():
        m = re.match(r"\s*-\s+name:\s*([A-Za-z0-9._-]+)\s*$", line)
        if m:
            current = m.group(1)
            continue
        m = re.match(r"\s+dockerfile:\s*(\S+)\s*$", line)
        if m and current and current not in out:
            out[current] = m.group(1)
    return out
