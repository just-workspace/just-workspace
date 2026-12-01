"""소스 묶음 — 라이선스 판정·목록 해석·병합·분할(docker·네트워크 없이)."""

import hashlib
import json
import shutil
import tarfile
from datetime import datetime, timezone
from io import BytesIO
from pathlib import Path

import pytest

from jwrelease import cli, sourcefetch
from jwrelease import sources as S

from conftest import REPO_ROOT

V = "1.2.0-beta.1"
T = datetime(2026, 12, 1, 0, 0, 0, tzinfo=timezone.utc)
EXTRAS = REPO_ROOT / "release" / "sources-extras.json"
WORKFLOW = REPO_ROOT / ".github" / "workflows" / "build-images.yml"


def _zstd_available() -> bool:
    try:
        import compression.zstd  # noqa: F401

        return True
    except ImportError:
        return shutil.which("zstd") is not None


needs_zstd = pytest.mark.skipif(not _zstd_available(), reason="zstd(Python 3.14 compression.zstd 또는 zstd 명령) 없음")


# ── 자산 이름 ─────────────────────────────────────────────────


def test_asset_names_follow_the_published_convention():
    assert S.bundle_name(V, "docconv") == "sources-1.2.0-beta.1-docconv.tar.zst"
    assert S.part_name(V, "docconv", 1, 1) == "sources-1.2.0-beta.1-docconv.tar.zst"
    assert S.part_name(V, "docconv", 1, 3) == "sources-1.2.0-beta.1-docconv.tar.zst.part01"
    assert S.part_name(V, "docconv", 3, 3) == "sources-1.2.0-beta.1-docconv.tar.zst.part03"
    assert S.part_name(V, "x", 7, 120) == "sources-1.2.0-beta.1-x.tar.zst.part007"
    assert S.index_json_name(V) == "sources-1.2.0-beta.1-index.json"
    assert S.index_md_name(V) == "sources-1.2.0-beta.1-index.md"
    assert S.sums_name(V) == "sources-1.2.0-beta.1-SHA256SUMS"
    with pytest.raises(S.SourcesError):
        S.bundle_name(V, "../etc")
    with pytest.raises(S.SourcesError):
        S.part_name(V, "x", 4, 3)


# ── 라이선스 판정 ─────────────────────────────────────────────


@pytest.mark.parametrize("text,families", [
    ("GPL-2+", ["GPL"]),
    ("LGPL-2.1+", ["LGPL"]),                                    # LGPL 은 GPL 로 중복 집계하지 않는다
    ("GNU Lesser General Public License v3 (LGPLv3)", ["LGPL"]),
    ("GPL-3.0-only", ["GPL"]),
    ("AGPL-3.0-or-later", ["AGPL"]),
    ("MPL-2.0", ["MPL"]),
    ("Mozilla Public License 2.0 (MPL 2.0)", ["MPL"]),
    ("EPL-2.0", ["EPL"]),
    ("CDDL-1.0", ["CDDL"]),
    ("GFDL-NIV-1.3+", ["GFDL"]),
    ("IPL-1.0 or EPL-2.0", ["EPL", "IPL"]),
    ("GPL-1+ or Artistic", ["GPL"]),                             # 택일이라도 보수적으로 카피레프트로 본다
    ("GPL-2+ and LGPL-2.1+", ["GPL", "LGPL"]),
    ("BSD-3-clause", []),
    ("Expat", []),
    ("Apache-2.0", []),
    ("public-domain", []),
    ("MIT AND BSD-2-Clause", []),
    ("OFL-1.1", []),
])
def test_copyleft_families(text, families):
    assert S.copyleft_families(text) == families


def test_license_verdict_is_none_without_information():
    assert S.license_verdict([]) is None
    assert S.license_verdict(["MIT"]) is False
    assert S.license_verdict(["MIT", "LGPL-3.0"]) is True


# ── 데비안 ───────────────────────────────────────────────────

STATUS = """\
Package: bash
Status: install ok installed
Architecture: amd64
Source: bash (5.2.37-2)
Version: 5.2.37-2+b10

Package: libc6
Status: install ok installed
Architecture: amd64
Source: glibc
Version: 2.41-12+deb13u5
Description: GNU C Library
 continuation line

Package: removed-pkg
Status: deinstall ok config-files
Version: 1.0

Package: tzdata
Status: install ok installed
Architecture: all
Version: 2026a-0+deb13u1
"""


def test_dpkg_status_source_fields_match_dpkg_query_rules():
    pkgs = {p.name: p for p in S.parse_dpkg_status(STATUS)}
    assert set(pkgs) == {"bash", "libc6", "tzdata"}                     # 설치되지 않은 패키지 제외
    assert (pkgs["bash"].source, pkgs["bash"].source_version) == ("bash", "5.2.37-2")          # binNMU
    assert (pkgs["libc6"].source, pkgs["libc6"].source_version) == ("glibc", "2.41-12+deb13u5")  # 버전 없는 Source
    assert (pkgs["tzdata"].source, pkgs["tzdata"].source_version) == ("tzdata", "2026a-0+deb13u1")


def test_distroless_status_d_without_status_field():
    text = "Package: base-files\nVersion: 13.8\nArchitecture: amd64\n"
    [p] = S.parse_dpkg_status(text)
    assert (p.name, p.source, p.source_version) == ("base-files", "base-files", "13.8")


DEP5 = """\
Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/
Upstream-Name: foo

Files: *
Copyright: 2020 Someone
License: Expat
 Permission is hereby granted...

Files: debian/*
Copyright: 2021 Debian
License: GPL-2+
 This program is free software

License: GPL-2+
 standalone license paragraph
"""


def test_dep5_excludes_packaging_only_paragraphs():
    info = S.parse_debian_copyright(DEP5)
    assert info.machine_readable
    assert info.licenses == ["Expat"]
    assert info.packaging_only == ["GPL-2+"]
    pkg = S.OsPackage("deb", "foo", "1", "foo", "1")
    S.apply_debian_copyright(pkg, DEP5)
    assert pkg.copyleft is False and pkg.license_basis == "copyright(DEP-5)"


def test_free_form_copyright_uses_the_text():
    pkg = S.OsPackage("deb", "x", "1", "x", "1")
    S.apply_debian_copyright(pkg, "This package is under the GNU General Public License, see /usr/share/common-licenses/GPL-2")
    assert pkg.copyleft is True and pkg.families == ["GPL"]
    S.apply_debian_copyright(pkg, "Permission to use, copy, modify ... (BSD)")
    assert pkg.copyleft is False
    S.apply_debian_copyright(pkg, None)
    assert pkg.copyleft is None and pkg.license_basis == "copyright 파일 없음"


def test_doc_dir_symlinks_are_followed():
    files = {"usr/share/doc/foo/copyright": b"x", "usr/share/doc/bar/copyright": b"y"}
    links = {"usr/share/doc/libfoo1": "foo", "usr/share/doc/baz/copyright": "../bar/copyright",
             "usr/share/doc/loop": "loop"}
    assert S.resolve_doc_path("foo", files, links) == "usr/share/doc/foo/copyright"
    assert S.resolve_doc_path("libfoo1", files, links) == "usr/share/doc/foo/copyright"
    assert S.resolve_doc_path("baz", files, links) == "usr/share/doc/bar/copyright"
    assert S.resolve_doc_path("none", files, links) is None
    assert S.resolve_doc_path("loop", files, links) is None


# ── 알파인 ───────────────────────────────────────────────────

APK_DB = """\
C:Q1abc=
P:busybox
V:1.37.0-r31
A:x86_64
L:GPL-2.0-only
o:busybox
c:c3ef5d10e6ef6528852c51f0564963e2f8c1be19

P:musl
V:1.2.6-r2
A:x86_64
L:MIT
o:musl

P:libcrypto3
V:3.6.1-r0
L:Apache-2.0
o:openssl
"""


def test_apk_installed_database():
    pkgs = {p.name: p for p in S.parse_apk_installed(APK_DB)}
    assert pkgs["busybox"].copyleft is True and pkgs["busybox"].commit.startswith("c3ef5d")
    assert pkgs["musl"].copyleft is False
    assert (pkgs["libcrypto3"].source, pkgs["libcrypto3"].source_version) == ("openssl", "3.6.1-r0")
    srcs = S.group_os_sources(pkgs.values())
    assert [s.name for s in srcs if s.needs_source] == ["busybox"]


def test_os_release():
    osr = S.parse_os_release('ID=debian\nVERSION_ID="13"\nVERSION_CODENAME=trixie\n# c\n')
    assert osr == {"id": "debian", "version_id": "13", "version_codename": "trixie"}
    assert S.debian_codename(osr) == "trixie"
    assert S.debian_codename({"id": "debian", "version_id": "13", "pretty_name": "Distroless"}) == "trixie"
    assert S.debian_codename({"id": "alpine", "version_id": "3.24.1"}) is None


# ── 언어 패키지 ───────────────────────────────────────────────


def test_python_metadata_pure_and_binary():
    meta = "Metadata-Version: 2.4\nName: aioimaplib\nVersion: 2.0.3\nLicense-Expression: GPL-3.0-only\n\nbody GPL text ignored\n"
    lp = S.parse_python_metadata(meta, "Root-Is-Purelib: true\n", "aioimaplib/__init__.py,sha256=x,1\n", "/site")
    assert lp.copyleft is True and lp.pure and lp.licenses == ["GPL-3.0-only"]

    meta = ("Metadata-Version: 2.1\nName: psycopg-binary\nVersion: 3.3.9\nLicense: GNU Lesser General Public License v3 (LGPLv3)\n"
            "Classifier: License :: OSI Approved :: GNU Lesser General Public License v3 (LGPLv3)\n")
    lp = S.parse_python_metadata(meta, "Root-Is-Purelib: false\n", "psycopg_binary/_psycopg.cpython-314-x86_64-linux-gnu.so,sha256=x,1\n", "/s")
    assert lp.copyleft is True and not lp.pure

    meta = "Name: requests\nVersion: 2.33.0\nLicense: Apache-2.0\n"
    assert S.parse_python_metadata(meta, None, None, "/s").copyleft is False
    meta = "Name: nolicense\nVersion: 1\n"
    assert S.parse_python_metadata(meta, None, None, "/s").copyleft is None
    assert S.parse_python_metadata("Version: 1\n", None, None, "/s") is None


def test_npm_package_native_detection_and_versions():
    pkg = json.dumps({"name": "@img/sharp-libvips-linux-x64", "version": "1.3.4", "license": "LGPL-3.0-or-later",
                      "os": ["linux"], "cpu": ["x64"], "repository": {"url": "git+https://github.com/lovell/sharp-libvips.git"}})
    lp = S.parse_npm_package(pkg, "/opt/node_modules/@img/sharp-libvips-linux-x64", '{"vips": "8.18.7", "glib": "2.90.0"}')
    assert lp.copyleft is True and not lp.pure and lp.extra["versions"]["vips"] == "8.18.7"
    lp = S.parse_npm_package('{"name":"left-pad","version":"1.0.0","license":"MIT"}', "/x")
    assert lp.copyleft is False and lp.pure
    assert S.parse_npm_package("not json", "/x") is None


def test_member_selection_and_dirs():
    paths = [
        "usr/local/lib/python3.14/site-packages/aioimaplib-2.0.3.dist-info/METADATA",
        "usr/local/lib/python3.14/site-packages/aioimaplib-2.0.3.dist-info/WHEEL",
        "usr/lib/python3/dist-packages/apt_pkg-3.0.dist-info/METADATA",       # 데비안 패키지 몫
        "opt/mirror/node_modules/@img/sharp-libvips-linux-x64/package.json",
        "opt/mirror/node_modules/@img/sharp-libvips-linux-x64/versions.json",
        "opt/mirror/node_modules/sharp/package.json",
        "opt/mirror/node_modules/sharp/lib/package.json",                    # 패키지 안의 하위 파일 — 패키지가 아님
    ]
    assert S.python_dist_dirs(paths) == ["usr/local/lib/python3.14/site-packages/aioimaplib-2.0.3.dist-info"]
    assert S.npm_package_dirs(paths) == ["opt/mirror/node_modules/@img/sharp-libvips-linux-x64", "opt/mirror/node_modules/sharp"]
    want = [p for p in paths if S.wanted_member(p)]
    assert "opt/mirror/node_modules/sharp/lib/package.json" not in want
    for p in ("var/lib/dpkg/status", "var/lib/dpkg/status.d/base-files", "usr/share/doc/bash/copyright",
              "usr/share/doc/libfoo", "lib/apk/db/installed", "etc/os-release"):
        assert S.wanted_member(p), p
    for p in ("var/lib/dpkg/status.d/base-files.md5sums", "usr/share/doc/bash/README", "usr/bin/bash"):
        assert not S.wanted_member(p), p


def test_scan_files_end_to_end():
    files = {
        "etc/os-release": b'ID=debian\nVERSION_CODENAME=trixie\nPRETTY_NAME="Debian GNU/Linux 13 (trixie)"\n',
        "var/lib/dpkg/status": STATUS.encode(),
        "usr/share/doc/bash/copyright": b"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n\n"
                                        b"Files: *\nCopyright: x\nLicense: GPL-3+\n",
        "usr/share/doc/tzdata/copyright": b"Format: https://www.debian.org/doc/packaging-manuals/copyright-format/1.0/\n\n"
                                          b"Files: *\nCopyright: x\nLicense: public-domain\n",
        "usr/local/lib/python3.14/site-packages/certifi-2026.11.20.dist-info/METADATA":
            b"Name: certifi\nVersion: 2026.11.20\nLicense: MPL-2.0\n",
    }
    scan = sourcefetch.scan_files(files, {"usr/share/doc/libc6": "glibc-missing"})
    assert scan.os["version_codename"] == "trixie"
    by = {p.name: p for p in scan.os_packages}
    assert by["bash"].copyleft is True and by["tzdata"].copyleft is False
    assert by["libc6"].copyleft is None                                  # copyright 없음 → 판정 불가 → 소스 확보 대상
    items = {i.name: i for i in S.group_os_sources(scan.os_packages)}
    assert items["glibc"].needs_source and items["bash"].needs_source and not items["tzdata"].needs_source
    [lp] = scan.language_packages
    [it] = S.lang_source_items([lp], {})
    assert it.status == S.IN_IMAGE and "소스가 그대로" in it.reason


def test_os_overrides_for_packages_without_copyright():
    pkg = S.OsPackage("deb", "docker-ce-cli", "5:29.0.0-1", "docker-ce-cli", "5:29.0.0-1")
    S.apply_debian_copyright(pkg, None)
    extras = S.Extras.from_bytes(EXTRAS.read_bytes())
    S.apply_os_overrides([pkg], extras.os_overrides)
    assert pkg.copyleft is False and pkg.licenses == ["Apache-2.0"]


def test_group_merges_binaries_and_verdicts():
    a = S.OsPackage("deb", "libsystemd0", "257", "systemd", "257", licenses=["LGPL-2.1+"], copyleft=True, families=["LGPL"])
    b = S.OsPackage("deb", "libudev1", "257", "systemd", "257", licenses=["LGPL-2.1+"], copyleft=True, families=["LGPL"])
    c = S.OsPackage("deb", "zlib1g", "1", "zlib", "1", licenses=["Zlib"], copyleft=False)
    d = S.OsPackage("deb", "zlib-extra", "1", "zlib", "1", copyleft=None)
    items = {i.name: i for i in S.group_os_sources([a, b, c, d])}
    assert items["systemd"].binaries == ["libsystemd0", "libudev1"]
    assert items["zlib"].copyleft is None and items["zlib"].needs_source


def test_lang_items_statuses_and_sdist_map():
    pure = S.LangPackage("pypi", "aioimaplib", "2.0.3", ["GPL-3.0-only"], True, ["GPL"], True, "/site")
    binary = S.LangPackage("pypi", "psycopg-binary", "3.3.9", ["LGPL-3.0-only"], True, ["LGPL"], False, "/site")
    permissive = S.LangPackage("pypi", "httpx", "0.28.1", ["BSD-3-Clause"], False, [], True, "/site")
    items = {i.name: i for i in S.lang_source_items([pure, binary, permissive], {"psycopg-binary": "psycopg-c"})}
    assert items["aioimaplib"].status == S.IN_IMAGE
    assert items["psycopg-binary"].status == S.PENDING and "psycopg-c" in items["psycopg-binary"].reason
    assert items["httpx"].status == S.NOT_REQUIRED
    assert items["aioimaplib"].location == "https://pypi.org/project/aioimaplib/2.0.3/"


# ── 분할 ─────────────────────────────────────────────────────


def test_plan_parts_single_and_split():
    sizes = [("img/inventory.json", 10), ("img/deb/a_1/a.dsc", 5), ("img/deb/a_1/a.orig.tar.xz", 40),
             ("img/deb/b_1/b.dsc", 5), ("img/deb/b_1/b.orig.tar.xz", 60)]
    assert S.plan_parts(sizes, limit=1000, margin=0) == [[p for p, _ in sizes]]
    parts = S.plan_parts(sizes, limit=70, margin=0)
    assert sum(parts, []) == [p for p, _ in sizes]                     # 순서 보존, 누락·중복 없음
    for part in parts:
        assert sum(dict(sizes)[p] for p in part) <= 70
    # 같은 소스 패키지(디렉터리)는 한도 안이면 한 분할본에 둔다
    assert ["img/deb/b_1/b.dsc", "img/deb/b_1/b.orig.tar.xz"] in parts


def test_plan_parts_splits_large_directories_and_rejects_huge_files():
    sizes = [("i/deb/x/1", 30), ("i/deb/x/2", 30), ("i/deb/x/3", 30)]
    parts = S.plan_parts(sizes, limit=70, margin=0)
    assert parts == [["i/deb/x/1", "i/deb/x/2"], ["i/deb/x/3"]]
    with pytest.raises(S.SourcesError, match="한 파일이"):
        S.plan_parts([("i/huge", 100)], limit=70, margin=0)
    with pytest.raises(S.SourcesError):
        S.plan_parts([("i/a", 1)], limit=10, margin=10)


def test_default_limit_is_github_asset_limit():
    assert S.ASSET_LIMIT == 2 * 1024**3
    S.check_part_sizes({"a": S.ASSET_LIMIT})
    with pytest.raises(S.SourcesError):
        S.check_part_sizes({"a": S.ASSET_LIMIT + 1})


@needs_zstd
def test_write_parts_produces_independent_tar_zst_parts(tmp_path):
    blobs = [(f"img/deb/p{i}_1/p{i}.tar.xz", hashlib.sha256(str(i).encode()).digest() * 40) for i in range(5)]   # 1280B each
    src = tmp_path / "src"
    src.mkdir()
    entries = [("img/inventory.json", b"{}\n")]
    for arc, data in blobs:
        f = src / arc.replace("/", "_")
        f.write_bytes(data)
        entries.append((arc, f))
    out = tmp_path / "out"
    out.mkdir()
    assets = sourcefetch.write_parts(V, "img", entries, out, limit=3000, margin=0)
    assert [a["name"] for a in assets] == [S.part_name(V, "img", n, len(assets)) for n in range(1, len(assets) + 1)]
    assert len(assets) >= 2
    seen = []
    for a in assets:
        path = out / a["name"]
        assert hashlib.sha256(path.read_bytes()).hexdigest() == a["sha256"] and path.stat().st_size == a["size"]
        for name, data in _read_tar_zst(path):
            seen.append(name)
            if name != "img/inventory.json":
                assert data == dict(blobs)[name]
    assert seen == [arc for arc, _ in entries]


def _read_tar_zst(path: Path):
    try:
        from compression import zstd

        raw = zstd.decompress(path.read_bytes())
    except ImportError:
        import subprocess

        raw = subprocess.run(["zstd", "-dc", str(path)], check=True, capture_output=True).stdout
    with tarfile.open(fileobj=BytesIO(raw), mode="r:") as tar:
        for m in tar:
            yield m.name, tar.extractfile(m).read()


# ── Dockerfile 다운로드 대조 ───────────────────────────────────


def test_dockerfile_downloads_parser():
    text = (
        "ARG TOOL_VERSION=v1.2\n"
        "RUN apt-get update && apt-get install -y curl \\\n"
        "    && curl -fsSL -o /tmp/t.oxt \\\n"
        "      \"https://example.org/releases/${TOOL_VERSION}/t.oxt\"; \\\n"
        "    echo 'deb https://repo.example.org/debian stable main' > /etc/apt/sources.list.d/x.list\n"
        "COPY https://not-a-run.example.org/x /x\n"
        "RUN wget -q https://example.org/other.tar.gz\n"
    )
    assert S.dockerfile_downloads(text) == ["https://example.org/releases/${TOOL_VERSION}/t.oxt", "https://example.org/other.tar.gz"]
    assert S.expand_args("https://e/${TOOL_VERSION}/$TOOL_VERSION", S.dockerfile_args(text)) == "https://e/v1.2/v1.2"


def test_matrix_dockerfiles_matches_the_workflow():
    yaml = pytest.importorskip("yaml")
    wf = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    expected = {i["name"]: i["dockerfile"] for i in wf["jobs"]["build"]["strategy"]["matrix"]["include"]}
    assert S.matrix_dockerfiles(WORKFLOW.read_text(encoding="utf-8")) == expected


def test_every_dockerfile_download_is_listed_in_extras():
    """이미지 빌드 시 curl·wget 으로 받는 구성 요소는 sources-extras.json 에 구성 요소 또는 제외 사유로 기재되어 있어야 한다."""
    extras = S.Extras.from_bytes(EXTRAS.read_bytes())
    matrix = S.matrix_dockerfiles(WORKFLOW.read_text(encoding="utf-8"))
    for image, dockerfile in matrix.items():
        text = (REPO_ROOT / dockerfile).read_text(encoding="utf-8")
        assert S.uncovered_downloads(text, image, extras) == [], image
    for entry in extras.downloads:
        assert matrix.get(entry["image"]) == entry["dockerfile"], entry["name"]
        text = (REPO_ROOT / entry["dockerfile"]).read_text(encoding="utf-8")
        assert entry["url"] in S.dockerfile_downloads(text), entry["name"]


def test_h2orestart_is_a_copyleft_download_with_source_urls():
    extras = S.Extras.from_bytes(EXTRAS.read_bytes())
    [entry] = extras.downloads_for("docconv")
    text = (REPO_ROOT / "docconv" / "Dockerfile").read_text(encoding="utf-8")
    item, urls = S.download_item(entry, text)
    version = S.dockerfile_args(text)["H2ORESTART_VERSION"]
    assert item.name == "H2Orestart" and item.version == version and item.copyleft and item.status == S.PENDING
    assert item.binaries == [f"https://github.com/ebandal/H2Orestart/releases/download/{version}/H2Orestart.oxt"]
    assert urls == [f"https://github.com/ebandal/H2Orestart/archive/refs/tags/{version}.tar.gz"]


def test_extras_templates_and_maps():
    extras = S.Extras.from_bytes(EXTRAS.read_bytes())
    assert extras.sdist_map["psycopg-binary"] == "psycopg-c"
    versions = {k: "1.2.3" for k in ("vips", "glib", "pango", "rsvg", "cairo", "fribidi", "exif", "heif", "proxy-libintl")}
    for name in ("@img/sharp-libvips-linux-x64", "@img/sharp-wasm32"):
        for tmpl in extras.npm_sources[name]:
            url = S.format_source_url(tmpl, "1.3.4", versions)
            assert url.startswith("https://") and "{" not in url
    assert S.format_source_url("https://x/{majmin[glib]}/glib-{versions[glib]}.tar.xz", "1", {"glib": "2.90.0"}) == \
        "https://x/2.90/glib-2.90.0.tar.xz"
    with pytest.raises(S.SourcesError):
        S.Extras.from_bytes(b'{"format": 2}')


def test_source_filenames():
    assert sourcefetch.source_filename("https://github.com/ebandal/H2Orestart/archive/refs/tags/v0.8.0.tar.gz", "H2Orestart") == \
        "H2Orestart-v0.8.0.tar.gz"
    assert sourcefetch.source_filename("https://github.com/frida/proxy-libintl/archive/0.5.tar.gz", "@img/x") == "proxy-libintl-0.5.tar.gz"
    assert sourcefetch.source_filename("https://download.gnome.org/sources/glib/2.90/glib-2.90.0.tar.xz", "@img/x") == "glib-2.90.0.tar.xz"
    assert sourcefetch.safe_dir("attr", "1:2.5.2-3") == "attr_1_2.5.2-3"
    assert sourcefetch.safe_dir("@img/sharp-libvips-linux-x64", "1.3.4") == "_img+sharp-libvips-linux-x64_1.3.4"


# ── 색인 ─────────────────────────────────────────────────────


def _fragment(image, assets, sources=()):
    return {"format": 1, "version": V, "image": image, "reference": f"r/{image}@sha256:" + "0" * 64,
            "os": {"pretty_name": "Debian"}, "os_packages": [], "language_packages": [], "notes": [],
            "sources": list(sources), "assets": assets}


def _asset(name, data=b"x"):
    return {"name": name, "size": len(data), "sha256": hashlib.sha256(data).hexdigest()}


def test_merge_index_and_sums():
    src = S.item_dict(S.SourceItem("deb", "bash", "5.2", ["bash"], ["GPL-3+"], ["GPL"], True, status=S.INCLUDED))
    frags = [_fragment("sso", [_asset(S.bundle_name(V, "sso"))], [src]),
             _fragment("docconv", [_asset(S.part_name(V, "docconv", 1, 2), b"a"), _asset(S.part_name(V, "docconv", 2, 2), b"b")])]
    index = S.merge_index(V, frags, T)
    assert list(index["images"]) == ["docconv", "sso"]
    assert [a["name"] for a in index["assets"]] == sorted(a["name"] for f in frags for a in f["assets"])
    assert index["totals"]["sources_by_status"][S.INCLUDED] == 1
    sums = S.sha256sums([(a["name"], a["sha256"]) for a in index["assets"]])
    assert sums.endswith("\n") and all("  sources-" in line for line in sums.splitlines())
    md = S.render_markdown(index)
    assert "| deb | bash | 5.2 |" in md and S.part_name(V, "docconv", 2, 2) in md
    with pytest.raises(S.SourcesError):
        S.merge_index(V, frags + [frags[0]], T)
    with pytest.raises(S.SourcesError):
        S.merge_index("9.9.9", frags, T)
    with pytest.raises(S.SourcesError):
        S.sha256sums([("a/b", "0" * 64)])


def test_cli_images_and_index(tmp_path, capsys, settings):
    from conftest import digests_doc

    digests = tmp_path / "digests.json"
    digests.write_text(json.dumps(digests_doc(V, settings)), encoding="utf-8")
    assert cli.main(["sources", "images", "--digests", str(digests)]) == 0
    names = json.loads(capsys.readouterr().out)
    assert "docconv" in names and "installer" in names and names == sorted(names)

    frags = tmp_path / "frags"
    frags.mkdir()
    for image in ("sso", "ldap"):
        (frags / S.fragment_name(image)).write_text(json.dumps(_fragment(image, [_asset(S.bundle_name(V, image))])), encoding="utf-8")
    out = tmp_path / "out"
    assert cli.main(["sources", "index", "--version", V, "--out", str(out), "--fragments-dir", str(frags), "--now", "2026-12-01T00:00:00Z"]) == 0
    names = sorted(p.name for p in out.iterdir())
    assert names == [S.sums_name(V), S.index_json_name(V), S.index_md_name(V)]
    sums = (out / S.sums_name(V)).read_text(encoding="utf-8").splitlines()
    listed = {line.split("  ", 1)[1] for line in sums}
    assert listed == {S.bundle_name(V, "sso"), S.bundle_name(V, "ldap"), S.index_json_name(V), S.index_md_name(V)}
    for line in sums:
        sha, name = line.split("  ", 1)
        if name.startswith("sources-") and (out / name).exists():
            assert hashlib.sha256((out / name).read_bytes()).hexdigest() == sha


def test_cli_collect_rejects_unpinned_images(tmp_path, capsys):
    rc = cli.main(["sources", "collect", "--image", "sso=ghcr.io/x/sso:1.0", "--version", V, "--out", str(tmp_path)])
    assert rc == 2 and "sha256" in capsys.readouterr().err


def test_built_using_sources_are_collected():
    text = ("Package: pandoc\nStatus: install ok installed\nVersion: 3.1.11.1+ds-2\n"
            "Built-Using: haskell-aeson (= 2.1.2.1-1), ghc (= 9.6.6-4)\n"
            "Static-Built-Using: haskell-text\n (= 2.0.2-1), ghc (= 9.6.6-4)\n")
    [p] = S.parse_dpkg_status(text)
    assert p.built_using == [["haskell-aeson", "2.1.2.1-1"], ["ghc", "9.6.6-4"], ["haskell-text", "2.0.2-1"]]
    p.licenses, p.copyleft, p.families = ["GPL-2+"], True, ["GPL"]
    items = {i.name: i for i in S.group_os_sources([p])}
    assert set(items) == {"pandoc", "haskell-aeson", "ghc", "haskell-text"}
    assert items["ghc"].copyleft is None and items["ghc"].needs_source
    assert items["ghc"].binaries == ["pandoc (Built-Using)"] and "Built-Using" in items["ghc"].reason


def test_os_override_with_upstream_source():
    extras = S.Extras.from_bytes(EXTRAS.read_bytes())
    pkg = S.OsPackage("deb", "fail2ban", "1.1.1-1~upstream2", "fail2ban", "1.1.1-1~upstream2")
    S.apply_debian_copyright(pkg, None)
    S.apply_os_overrides([pkg], extras.os_overrides)
    [item] = S.group_os_sources([pkg])
    assert item.copyleft is True
    assert S.override_sources(item, extras.os_overrides) == ["https://github.com/fail2ban/fail2ban/archive/refs/tags/1.1.1.tar.gz"]
    assert item.location == "https://github.com/fail2ban/fail2ban"
    other = S.SourceItem("deb", "bash", "5.2.37-2", ["bash"], [], [], True)
    assert S.override_sources(other, extras.os_overrides) is None
    assert S.upstream_version("2:6.3.0+dfsg-3") == "6.3.0+dfsg" and S.upstream_version("3.152") == "3.152"


def test_npm_packages_with_native_files_are_not_pure():
    files = {
        "opt/m/node_modules/@img/sharp-wasm32/package.json":
            b'{"name":"@img/sharp-wasm32","version":"0.35.5","license":"Apache-2.0 AND LGPL-3.0-or-later AND MIT"}',
        "opt/m/node_modules/@img/sharp-wasm32/versions.json": b'{"vips":"8.18.7"}',
        "opt/m/node_modules/foo/package.json": b'{"name":"foo","version":"1.0.0","license":"LGPL-3.0"}',
    }
    markers = [p for p in ("opt/m/node_modules/@img/sharp-wasm32/lib/sharp-wasm32-0.35.5.node.wasm",
                           "opt/m/node_modules/foo/node_modules/bar/bar.node",          # 중첩 패키지의 것 — foo 와 무관
                           "opt/m/node_modules/foo/index.js") if S.native_marker(p)]
    assert len(markers) == 2
    scan = sourcefetch.scan_files(files, {}, markers)
    by = {p.name: p for p in scan.language_packages}
    assert not by["@img/sharp-wasm32"].pure and by["@img/sharp-wasm32"].extra["versions"] == {"vips": "8.18.7"}
    assert by["foo"].pure
