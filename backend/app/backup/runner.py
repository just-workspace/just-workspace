"""백업·복원 실행 — 계획(app/backup/plan.py)을 실행하고 형식(app/backup/format.py)에 따라 저장한다.

실행기(`Runner`)는 주입 방식이다. 기본값은 본 프로세스에서 docker CLI 를 호출하는 `SubprocessRunner` 이다
(backend 컨테이너에 docker CLI 와 소켓이 포함되어 있다). 설치 관리자는 동일한 계획을 자체 실행기로 실행할 수 있다.

호출 위치:
- `python -m app.cli backup …` / `restore …` (정식 경로)
- 관리 화면의 "지금 백업"·예약 백업(app/backup/service.py)

복원은 backend 중지가 필요하므로 **실행 중인 backend 내부에서는 실행하지 않는다** — backend 이미지의 일회용
컨테이너에서 실행한다(scripts/restore.sh, 설치 관리자).
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import socket
import subprocess
import tarfile
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Protocol
from urllib.parse import unquote, urlparse

from app.backup import format as fmt
from app.backup import plan as pl
from app.backup.format import BackupError
from app.backup.plan import StackConfig, Step

try:
    import fcntl
except ImportError:                       # Windows(개발 환경) — 잠금 없이 동작한다
    fcntl = None  # type: ignore[assignment]

# 컨테이너 이름 = 접두어 + 서비스. 접두어는 환경변수 JW_CONTAINER_PREFIX(기본 "ws-" — compose 의 container_name).
ENV_PREFIX = "JW_CONTAINER_PREFIX"
DB_CONSUMER_SERVICES = ("backend", "sso", "ldap")        # 동일 DB 를 사용하는 서비스 — 복원 중 중지
SIGNING_VOLUME = "jw-android-signing"
# 프로젝트 폴더에서 설정으로 취급하는 경로(존재하는 항목만 백업). 메일 계정·DKIM 은 mail 항목에서 별도 백업
CONFIG_CANDIDATES = (
    ".env", "docker-compose.override.yml", "docker-compose.site.yml",
    "nginx/site.d", "nginx/private.d", "livekit/livekit.yaml",
)
MAIL_CONFIG_PATH = "mailserver/config"

SAFETY_DIR = "_pre-restore"
SAFETY_KEEP = 2
_SPACE_MARGIN = 64 * 1024 * 1024
# 백업을 저장한 후에도 남겨야 하는 여유 공간. 백업 볼륨은 통상 DB 와 같은 디스크에 있으므로 가득 차면 서비스 전체가 중단된다.
CREATE_RESERVE = 1024 ** 3
# 백업 도중 여유 공간이 이보다 작아지면 중단한다(그 사이 다른 프로그램이 공간을 사용했거나 예상 크기가 부족한 경우)
GUARD_FREE = 512 * 1024 ** 2

IN_PROGRESS = ".in-progress"              # 작업 중인 폴더의 표시(잠금 파일 겸용). 정상 종료 시 삭제한다
FULL_LOCK = ".full-backup.lock"           # 전체 백업·복원의 상호 배제
_CONTAINER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,127}")

Log = Callable[[str], None]


# ─── 실행기 ───


@dataclass
class Completed:
    rc: int
    out: str = ""
    err: str = ""


class Runner(Protocol):
    def run(self, argv: tuple[str, ...] | list[str], *, stdin: Path | None = None, stdout: Path | None = None,
            timeout: int = 600) -> Completed: ...


class SubprocessRunner:
    """본 프로세스에서 명령을 실행한다. stdout 은 파일로 수신하거나(대용량 데이터) 문자열로 수신한다(조회).

    시간 초과·공간 부족·예외 시 명령을 종료한다. `docker run` 은 CLI 만 종료하면 컨테이너가 계속 실행되므로, 이름을
    지정하여 실행하고 컨테이너까지 제거한다. guard_free 를 지정하면 stdout 파일을 쓰는 동안 해당 디스크의 여유 공간이 그 값보다
    작아질 때 중단한다.
    """

    POLL_SECONDS = 2.0

    def __init__(self, guard_free: int = 0):
        self.guard_free = guard_free

    def run(self, argv, *, stdin=None, stdout=None, timeout=600) -> Completed:
        argv, container = list(argv), ""
        if argv[:2] == ["docker", "run"] and "--name" not in argv:
            container = f"jw-backup-{uuid.uuid4().hex[:12]}"
            argv[2:2] = ["--name", container]
        fin = open(stdin, "rb") if stdin else None
        fout = open(stdout, "wb") if stdout else None
        proc = None
        try:
            proc = subprocess.Popen(argv, stdin=fin if fin else subprocess.DEVNULL,
                                    stdout=fout if fout else subprocess.PIPE, stderr=subprocess.PIPE)
            deadline = time.monotonic() + timeout
            while True:
                left = deadline - time.monotonic()
                try:
                    out, err = proc.communicate(timeout=max(0.0, min(self.POLL_SECONDS, left)))
                    break
                except subprocess.TimeoutExpired:
                    if left <= self.POLL_SECONDS and time.monotonic() >= deadline:
                        self._stop(proc, container)
                        return Completed(124, err=f"시간 초과({timeout}초)")
                    if stdout and self.guard_free and shutil.disk_usage(Path(stdout).parent).free < self.guard_free:
                        self._stop(proc, container)
                        return Completed(125, err=f"여유 공간이 {_human(self.guard_free)} 미만으로 줄어 중단했습니다")
        except FileNotFoundError:
            return Completed(127, err=f"{argv[0]}: 명령을 찾을 수 없습니다")
        except BaseException:
            if proc is not None:
                self._stop(proc, container)
            raise
        finally:
            if fin:
                fin.close()
            if fout:
                fout.close()
        return Completed(proc.returncode, "" if fout else (out or b"").decode("utf-8", "replace"),
                         (err or b"").decode("utf-8", "replace")[-2000:])

    @staticmethod
    def _stop(proc: subprocess.Popen, container: str) -> None:
        proc.kill()
        with contextlib.suppress(Exception):
            proc.communicate(timeout=10)
        if container:
            with contextlib.suppress(Exception):
                subprocess.run(["docker", "rm", "-f", container], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=60)


# ─── 중단된 작업 ───


def _lock(path: Path):
    """파일 잠금을 획득하여 열린 파일을 반환한다. 다른 프로세스가 보유 중이면 None. 프로세스가 종료되면 자동으로 해제된다."""
    f = open(path, "a+", encoding="utf-8")
    if fcntl is None:
        return f
    with contextlib.suppress(OSError):
        os.chmod(path, 0o666)             # 서버(appuser)와 터미널(root)이 같은 잠금 파일을 사용한다
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        f.close()
        return None
    return f


@contextlib.contextmanager
def exclusive(dest_root: Path):
    """전체 백업과 복원은 한 번에 하나만 실행한다 — 겹치면 Git 의 중지·기동과 여유 공간 계산이 서로 어긋난다."""
    held = None
    try:
        dest_root.mkdir(parents=True, exist_ok=True)
        held = _lock(dest_root / FULL_LOCK)
        busy = held is None
    except OSError:
        busy = False                      # 쓰기 불가 — 이후의 위치 검사가 사유를 보고한다
    if busy:
        raise BackupError("다른 전체 백업 또는 복원이 진행 중입니다 — 완료된 후 다시 시도하십시오")
    try:
        yield
    finally:
        if held is not None:
            held.close()


def full_backup_running(dest_root: Path) -> bool:
    """전체 백업 또는 복원이 실행 중인지 여부(잠금으로 판정한다)."""
    try:
        with exclusive(dest_root):
            return False
    except BackupError:
        return True


@contextlib.contextmanager
def in_progress(root: Path, restart: list[str] | tuple[str, ...] = ()):
    """작업 폴더에 표시를 남긴다. 프로세스가 종료되어 표시만 남으면 `recover_interrupted` 가 정리한다."""
    path = root / IN_PROGRESS
    held = _lock(path)
    try:
        path.write_text(json.dumps({"restart": list(restart)}), encoding="utf-8")
        yield
    finally:
        path.unlink(missing_ok=True)
        if held is not None:
            held.close()


def _start_if_stopped(runner: Runner, names: list[str], log: Log) -> None:
    for name in names:
        info = _inspect(runner, "container", name)
        if info is not None and not _running(info):
            log(f"[backup] 중지된 {name} 을(를) 다시 시작합니다")
            runner.run(("docker", "start", name), timeout=300)


def recover_interrupted(dest_root: Path, *, runner: Runner | None = None, log: Log = print,
                        restart: bool = True) -> tuple[list[str], list[str]]:
    """서버 재시작 등으로 중단된 작업의 폴더를 삭제하고, 그 작업이 중지한 컨테이너를 다시 시작한다.

    실행 중인 작업은 잠금으로 구분하므로 삭제하지 않는다. 반환값: (삭제한 폴더 이름, 중지되어 있던 컨테이너).
    restart=False 이면 시작하지 않고 목록만 반환한다(복원 — 호출자가 완료 후 시작한다).
    """
    removed: list[str] = []
    stopped: list[str] = []
    if fcntl is None or not dest_root.is_dir():
        return removed, stopped
    runner = runner or SubprocessRunner()
    for entry in sorted(dest_root.iterdir()):
        marker = entry / IN_PROGRESS
        try:
            if entry.name.endswith(fmt.ARCHIVE_SUFFIX + ".part") and entry.is_file():
                # 묶는 도중 중단된 파일. 원본 폴더의 표시로 진행 여부를 판정한다
                source = dest_root / entry.name[: -len(fmt.ARCHIVE_SUFFIX + ".part")]
                if not (source / IN_PROGRESS).is_file():
                    entry.unlink()
                    removed.append(entry.name)
                continue
            if not entry.is_dir() or not marker.is_file():
                continue
            held = _lock(marker)
            if held is None:
                continue
            try:
                try:
                    names = json.loads(marker.read_text(encoding="utf-8")).get("restart") or []
                except (ValueError, AttributeError):
                    names = []
                names = [n for n in names if isinstance(n, str) and _CONTAINER_RE.fullmatch(n)]
                stopped += [n for n in names if n not in stopped]
                if restart:
                    if time.time() - marker.stat().st_mtime < 120:
                        # 중지 명령이 아직 처리 중일 수 있다 — 완료된 뒤 시작해야 한다
                        for name in names:
                            runner.run(("docker", "stop", name), timeout=300)
                    _start_if_stopped(runner, names, log)
                shutil.rmtree(entry, ignore_errors=True)
                (dest_root / (entry.name + fmt.ARCHIVE_SUFFIX + ".part")).unlink(missing_ok=True)
                removed.append(entry.name)
                log(f"[backup] 중단된 작업을 정리했습니다: {entry.name}")
            finally:
                held.close()
        except OSError as e:              # 다른 사용자(root)가 생성한 폴더 등 — 건너뛴다
            log(f"[backup] 중단된 작업을 확인하지 못했습니다: {entry.name} ({type(e).__name__})")
    return removed, stopped


@dataclass
class StepFailure:
    step: Step
    rc: int
    err: str

    def __str__(self) -> str:
        detail = self.err.strip().splitlines()
        return f"{self.step.id}({self.step.title}) 실패 — 종료 코드 {self.rc}" + (f": {detail[-1]}" if detail else "")


def run_steps(steps: list[Step], root: Path, runner: Runner, log: Log, *, stop_on_failure: bool) -> list[StepFailure]:
    """단계를 순차 실행한다. 실패한 단계가 속한 항목은 잔여 단계를 건너뛴다(always 단계는 실행한다).

    stop_on_failure=True 이면 최초 실패 이후 always 단계만 실행한다(복원). False 이면 다른 항목은 계속 진행한다(백업).
    """
    failures: list[StepFailure] = []
    broken: set[str] = set()
    for step in steps:
        if not step.always and (step.item in broken or (stop_on_failure and failures)):
            continue
        log(f"  · {step.title}")
        done = runner.run(
            step.argv, stdin=(root / step.stdin) if step.stdin else None,
            stdout=(root / step.stdout) if step.stdout else None, timeout=step.timeout,
        )
        if done.rc not in step.ok_codes:
            failures.append(StepFailure(step, done.rc, done.err))
            broken.add(step.item)
            if step.stdout:
                (root / step.stdout).unlink(missing_ok=True)
    return failures


# ─── 구성 조회 ───


def _inspect(runner: Runner, kind: str, name: str) -> dict | None:
    done = runner.run(("docker", kind, "inspect", name) if kind != "container" else ("docker", "inspect", name))
    if done.rc != 0:
        return None
    try:
        data = json.loads(done.out)
        return data[0] if data else None
    except (ValueError, IndexError, TypeError):
        return None


def _mount(info: dict | None, dest: str) -> tuple[str, str]:
    """컨테이너의 dest 에 마운트된 대상 → (docker -v 에 전달할 원본, 종류 volume|bind). 없으면 ("", "")."""
    for m in (info or {}).get("Mounts", []):
        if m.get("Destination") == dest:
            if m.get("Type") == "volume":
                return m.get("Name", ""), "volume"
            return m.get("Source", ""), "bind"
    return "", ""


def _running(info: dict | None) -> bool:
    return bool((info or {}).get("State", {}).get("Running"))


def db_creds(database_url: str) -> tuple[str, str]:
    """DATABASE_URL → (사용자, DB 이름)."""
    try:
        u = urlparse(database_url.replace("+asyncpg", ""))
        return (unquote(u.username or "") or "workspace", (u.path or "").lstrip("/") or "workspace")
    except ValueError:
        return ("workspace", "workspace")


def _storage_info(runner: Runner, source: str, kind: str) -> dict:
    info: dict = {"kind": "local"}
    if kind != "volume" or not source:
        return info
    vol = _inspect(runner, "volume", source) or {}
    opts = vol.get("Options") or {}
    if "nfs" in str(opts.get("type", "")).lower():
        info["kind"] = "nfs"
        for part in str(opts.get("o", "")).split(","):
            if part.startswith("addr="):
                info["server"] = part[5:]
        device = str(opts.get("device", ""))
        if device:
            info["export"] = device.lstrip(":")
    return info


@dataclass
class Discovery:
    config: StackConfig
    storage: dict
    self_container: str = ""              # 본 프로세스가 실행되는 컨테이너 이름(컨테이너 외부이면 빈 값)
    backend: str = "ws-backend"           # backend 컨테이너 이름(복원 후 상태 확인)


def discover(runner: Runner, env: dict[str, str] | None = None) -> Discovery:
    """실행 중인 스택을 조회하여 계획에 사용할 구성을 생성한다(읽기 전용)."""
    env = dict(os.environ if env is None else env)
    prefix = env.get(ENV_PREFIX) or "ws-"
    postgres_name, mail_name, gitea_name = prefix + "postgres", prefix + "mailserver", prefix + "gitea"
    me = _inspect(runner, "container", socket.gethostname())
    backend = _inspect(runner, "container", prefix + "backend")
    base = me or backend
    if base is None:
        raise BackupError("docker 로 스택을 볼 수 없습니다(backend 컨테이너 안에서, docker 소켓이 마운트된 상태로 실행하십시오)")
    postgres = _inspect(runner, "container", postgres_name)
    if postgres is None or not _running(postgres):
        raise BackupError(f"DB 컨테이너({postgres_name})가 실행 중이 아닙니다")

    user, name = db_creds(env.get("DATABASE_URL", ""))
    labels = (postgres.get("Config") or {}).get("Labels") or {}
    project_dir = env.get("JW_PROJECT_DIR") or labels.get("com.docker.compose.project.working_dir", "")
    helper = base.get("Image") or (base.get("Config") or {}).get("Image", "")

    cfg: dict = {"helper_image": helper, "postgres": postgres_name, "db_user": user, "db_name": name,
                 "project_dir": project_dir}
    probe = StackConfig(**cfg)

    if project_dir:
        candidates = (*CONFIG_CANDIDATES, MAIL_CONFIG_PATH)
        done = runner.run(pl._helper(probe, [f"{project_dir}:/v:ro"], [
            "sh", "-c", 'cd /v && for f in "$@"; do [ -e "$f" ] && echo "$f"; done; true', "sh", *candidates]))
        found = [line.strip() for line in done.out.splitlines() if line.strip()] if done.rc == 0 else []
        cfg["config_paths"] = tuple(f for f in found if f in CONFIG_CANDIDATES)
        if MAIL_CONFIG_PATH in found:
            cfg["mail_config_path"] = MAIL_CONFIG_PATH

    mail = _inspect(runner, "container", mail_name)
    if mail is not None:
        cfg.update(mail_container=mail_name, mail_running=_running(mail),
                   mail_data=_mount(mail, "/var/mail")[0], mail_state=_mount(mail, "/var/mail-state")[0])
    else:
        cfg.pop("mail_config_path", None)

    gitea = _inspect(runner, "container", gitea_name)
    if gitea is not None:
        has_db = runner.run(pl._psql(probe, "SELECT 1 FROM pg_database WHERE datname = 'gitea'"))
        cfg.update(gitea_container=gitea_name, gitea_running=_running(gitea), gitea_data=_mount(gitea, "/data")[0],
                   gitea_database="gitea" if has_db.rc == 0 and has_db.out.strip() == "1" else "")

    sso_name = prefix + "sso"
    sso = _inspect(runner, "container", sso_name)
    if sso is not None:
        cfg.update(sso_container=sso_name, sso_running=_running(sso), sso_data=_mount(sso, "/data")[0])

    ref = backend or me
    storage_src, storage_type = _mount(ref, "/storage")
    storage = _storage_info(runner, storage_src, storage_type)
    cfg.update(storage=storage_src, storage_kind=storage["kind"], plugins_data=_mount(ref, "/plugins-data")[0])
    cfg["certs"] = _mount(_inspect(runner, "container", prefix + "nginx"), "/etc/letsencrypt")[0]
    if _inspect(runner, "volume", SIGNING_VOLUME) is not None:
        cfg["app_signing"] = SIGNING_VOLUME
    cfg["db_consumers"] = tuple(
        prefix + svc for svc in DB_CONSUMER_SERVICES if _running(_inspect(runner, "container", prefix + svc)))

    self_name = ((me or {}).get("Name") or "").lstrip("/")
    return Discovery(StackConfig(**cfg), storage, self_name, prefix + "backend")


def _query(runner: Runner, cfg: StackConfig, sql: str, db: str | None = None) -> str | None:
    done = runner.run(pl._psql(cfg, sql, db=db or cfg.db_name))
    return done.out.strip() if done.rc == 0 else None


def _int(value: str | None) -> int | None:
    try:
        return int(value) if value not in (None, "") else None
    except ValueError:
        return None


def _du_bytes(runner: Runner, cfg: StackConfig, source: str) -> int | None:
    done = runner.run(pl._helper(cfg, [f"{source}:/v:ro"], ["du", "-sk", "/v"]), timeout=1800)
    if done.rc == 0 and done.out.split():
        kb = _int(done.out.split()[0])
        return kb * 1024 if kb is not None else None
    return None


def collect_stats(runner: Runner, cfg: StackConfig, *, measure_storage: bool = False) -> dict:
    """요약 화면에 사용할 값 — 백업 생성 시 manifest 에 기록한다.

    파일 저장소 크기는 전체 백업이면서 로컬 저장소인 경우에만 측정한다(파일 수가 많으면 장시간 소요 — 업데이트 직전
    백업은 신속해야 하며, NFS 는 네트워크 경유 탐색이 필요하다). 측정하지 않으면 None.
    """
    return {
        "users": _int(_query(runner, cfg, "SELECT count(*) FROM users")),
        "db_bytes": _int(_query(runner, cfg, f"SELECT pg_database_size({pl._literal(cfg.db_name)})")),
        "storage_bytes": _du_bytes(runner, cfg, cfg.storage)
        if measure_storage and cfg.storage and cfg.storage_kind == "local" else None,
    }


def postgres_version(runner: Runner, cfg: StackConfig) -> int | None:
    return _int(_query(runner, cfg, "SHOW server_version_num", db="postgres"))


# ─── 사전 검사 ───


def estimate_bytes(runner: Runner, cfg: StackConfig, plan: pl.BackupPlan, stats: dict) -> int:
    """예상 크기(여유 있게 산정 — 압축 전 크기 기준)."""
    total = int(stats.get("db_bytes") or 0) if "db" in plan.items else 0
    sources = {
        "mail": [cfg.mail_data, cfg.mail_state], "gitea": [cfg.gitea_data], "plugins-data": [cfg.plugins_data],
        "certs": [cfg.certs], "app-signing": [cfg.app_signing], "sso": [cfg.sso_data], "files": [cfg.storage],
    }
    for item in plan.items:
        for source in filter(None, sources.get(item, [])):
            if item == "files" and stats.get("storage_bytes") is not None:
                total += int(stats["storage_bytes"])          # 측정 완료
            else:
                total += _du_bytes(runner, cfg, source) or 0
    return total


def volume_free_bytes(runner: Runner, cfg: StackConfig, source: str) -> int | None:
    """볼륨이 위치한 디스크의 여유 공간. 확인할 수 없으면 None."""
    done = runner.run(pl._helper(cfg, [f"{source}:/v:ro"], ["stat", "-f", "-c", "%a %S", "/v"]), timeout=120)
    parts = done.out.split() if done.rc == 0 else []
    return int(parts[0]) * int(parts[1]) if len(parts) == 2 and all(p.isdigit() for p in parts) else None


def check_restore_space(runner: Runner, cfg: StackConfig, manifest: fmt.Manifest, chosen: list[str],
                        files_by_item: dict[str, dict[str, str]], *, in_place: bool) -> None:
    """복원 전에 DB 와 볼륨의 여유 공간을 확인한다. 부족하면 아무 것도 변경하지 않고 BackupError.

    새 내용을 모두 적재한 뒤 교체하므로 기존 데이터와 새 데이터가 동시에 존재할 공간이 필요하다. 압축된 묶음은 압축된 크기를
    하한으로 사용한다(추출 후의 크기는 기록되어 있지 않다). 그보다 커서 도중에 부족해지면 해당 항목은 기존 내용을 유지한다.
    """
    db_bytes = (manifest.data.get("stats") or {}).get("db_bytes")
    if "db" in chosen and isinstance(db_bytes, int):
        done = runner.run(("docker", "exec", cfg.postgres, "sh", "-c", 'stat -f -c "%a %S" "${PGDATA:-/var/lib/postgresql/data}"'),
                          timeout=60)
        parts = done.out.split() if done.rc == 0 else []
        if len(parts) == 2 and all(p.isdigit() for p in parts):
            free, need = int(parts[0]) * int(parts[1]), int(db_bytes * 1.05) + _SPACE_MARGIN
            if free < need:
                raise BackupError(f"DB 를 올릴 여유 공간이 부족합니다: 필요 약 {_human(need)}, 남은 공간 {_human(free)}")
    if in_place:
        return
    sizes = {f["name"]: int(f.get("size") or 0) for i in chosen for f in manifest.items[i]["files"]}
    for v in pl.restore_volumes(cfg, files_by_item, chosen):
        free, need = volume_free_bytes(runner, cfg, v["source"]), int(sizes.get(v["file"], 0) * 1.05) + _SPACE_MARGIN
        if free is not None and free < need:
            raise BackupError(
                f"{v['item']} 항목을 복원할 여유 공간이 부족합니다: 필요 약 {_human(need)} 이상, 남은 공간 {_human(free)}. "
                "공간을 확보하거나, 기존 내용을 먼저 삭제하는 --in-place 를 지정하십시오(실패하면 기존 내용을 되돌릴 수 없습니다)"
            )


def check_destination(dest: Path, need_bytes: int, *, reserve: int = _SPACE_MARGIN) -> None:
    """쓰기 가능 여부와 여유 공간을 확인한다. 미충족 시 BackupError 를 발생시키고 백업을 시작하지 않는다."""
    try:
        dest.mkdir(parents=True, exist_ok=True)
        probe = dest / f".write-test-{os.getpid()}"
        probe.write_bytes(b"")
        probe.unlink()
    except OSError as e:
        raise BackupError(f"백업 위치에 쓸 수 없습니다: {dest} ({e.strerror or e})") from None
    free = shutil.disk_usage(dest).free
    need = int(need_bytes * 1.05) + reserve
    if free < need:
        raise BackupError(
            f"백업 위치의 여유 공간이 부족합니다: 필요 약 {_human(need)}, 남은 공간 {_human(free)} ({dest})"
        )


def _human(n: int) -> str:
    value = float(n)
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if value < 1024 or unit == "TB":
            return f"{value:.0f}{unit}" if unit == "B" else f"{value:.1f}{unit}"
        value /= 1024
    return f"{n}B"


# ─── 백업 생성 ───


@dataclass
class BackupResult:
    path: Path
    manifest: dict
    status: str                                   # success | partial
    failures: list[str] = field(default_factory=list)
    size_bytes: int = 0


def _product_version() -> str:
    from app.version import APP_VERSION

    return APP_VERSION


def _schema_version() -> int:
    from app.db.schema_version import SCHEMA_VERSION

    return SCHEMA_VERSION


def _zones(env: dict[str, str]) -> list[str]:
    """설치된 구역 id — JW_ZONES 가 있으면 해당 값, 없으면 전체(app/zones.py 와 동일 규칙)."""
    listed = [z.strip() for z in env.get("JW_ZONES", "").split(",") if z.strip()]
    if listed:
        return listed
    try:
        from app import zones

        return list(zones.all_zone_ids())
    except Exception:  # noqa: BLE001
        return []


def create_backup(
    dest_root: Path,
    *,
    kind: str = fmt.KIND_FULL,
    include_files: bool = False,
    password: str | None = None,
    runner: Runner | None = None,
    env: dict[str, str] | None = None,
    log: Log = print,
    check_space: bool = True,
    now: datetime | None = None,
    copies: int = 1,
) -> BackupResult:
    """백업 하나를 생성한다. DB 덤프 실패(또는 사전 검사 미통과) 시 BackupError 를 발생시키며 디렉터리를 남기지 않는다.

    그 외 항목이 실패하면 해당 항목을 제외하고 status="partial" 로 반환한다(제외된 항목은 manifest 와 결과에 기록된다).
    copies 는 여유 공간 계산에 사용하는 배수이다(이어서 한 파일로 묶으면 2). 전체 백업은 한 번에 하나만 실행한다.
    """
    if runner is None:
        runner = SubprocessRunner()
        runner.guard_free = GUARD_FREE if check_space else 0
    env = dict(os.environ if env is None else env)
    now = now or datetime.now(timezone.utc)
    recover_interrupted(dest_root, runner=runner, log=log)
    with exclusive(dest_root) if kind == fmt.KIND_FULL else contextlib.nullcontext():
        return _create(dest_root, kind, include_files, password, runner, env, log, check_space, now, copies)


def _create(dest_root: Path, kind: str, include_files: bool, password: str | None, runner: Runner, env: dict[str, str],
            log: Log, check_space: bool, now: datetime, copies: int) -> BackupResult:
    found = discover(runner, env)
    cfg = found.config
    plan = pl.plan_backup(cfg, kind, include_files=include_files)
    stats = collect_stats(runner, cfg, measure_storage=kind == fmt.KIND_FULL)
    if check_space:
        check_destination(dest_root, estimate_bytes(runner, cfg, plan, stats) * max(1, copies), reserve=CREATE_RESERVE)
    else:
        check_destination(dest_root, 0)

    base = f"{now.strftime('%Y%m%d_%H%M%S')}-{kind}"
    root = dest_root / base
    serial = 1
    while root.exists() or root.with_name(root.name + fmt.ARCHIVE_SUFFIX).exists():   # 동일 초에 2회 실행된 경우
        serial += 1
        root = dest_root / f"{base}-{serial}"
    root.mkdir(parents=True)
    fmt.restrict(root)
    log(f"[backup] {kind} 백업을 만듭니다: {root}")
    restart = [cfg.gitea_container] if "gitea" in plan.items and cfg.gitea_running else []
    try:
        with in_progress(root, restart):
            failures = run_steps(plan.steps, root, runner, log, stop_on_failure=False)
            failed_items = {f.step.item for f in failures if not f.step.always or f.step.stdout}
            if "db" in failed_items:
                raise BackupError("DB 를 덤프하지 못했습니다 — " + "; ".join(str(f) for f in failures if f.step.item == "db"))

            manifest = fmt.new_manifest(
                kind=kind, product_version=_product_version(), schema_version=_schema_version(),
                install_id=env.get("JW_INSTALL_ID", "").strip(), domain=env.get("DOMAIN", ""),
                app_url=env.get("APP_URL", ""), zones=_zones(env), storage=found.storage, stats=stats,
                postgres_version=postgres_version(runner, cfg),
                secret_key_fingerprint=fmt.secret_fingerprint(env.get("SECRET_KEY", "")), created_at=now,
            )
            manifest["skipped"] = dict(plan.skipped)
            for item in plan.items:
                if item in failed_items:
                    for step in plan.steps:
                        if step.item == item and step.stdout:
                            (root / step.stdout).unlink(missing_ok=True)
                    continue
                files = [(s.stdout, s.role) for s in plan.steps if s.item == item and s.stdout]
                extra: dict = {}
                if item == "config" and password:
                    plain = root / "config.tar"
                    (root / "config.tar.enc").write_bytes(fmt.encrypt_bytes(plain.read_bytes(), password))
                    plain.unlink()
                    files, extra = [("config.tar.enc", "config")], {"encrypted": True, "encryption": fmt.ENCRYPTION_LABEL}
                elif item == "config":
                    extra = {"encrypted": False}
                fmt.add_item(manifest, root, item, files, **extra)
            manifest["warnings"] = [str(f) for f in failures]
            if "config" in manifest["items"]:
                manifest["warnings"].insert(0, fmt.SECRET_WARNING)
            for item in failed_items:
                manifest["skipped"][item] = "failed"
            fmt.write_manifest(root, manifest)

            problems = fmt.verify(fmt.open_backup(root), password=password)
            if problems:
                raise BackupError("만든 백업이 자체 검증을 통과하지 못했습니다 — " + "; ".join(problems))
    except BaseException:
        _start_if_stopped(runner, restart, log)
        shutil.rmtree(root, ignore_errors=True)
        raise
    size = sum(f.stat().st_size for f in root.iterdir() if f.is_file())
    status = "partial" if failures or ("config" in plan.skipped and "config" not in manifest["items"]) else "success"
    log(f"[backup] 끝: {status}, {_human(size)}")
    return BackupResult(root, manifest, status, [str(f) for f in failures], size)


def pack_backup(root: Path, dest: Path) -> Path:
    """백업 폴더를 파일 하나로 묶는다. 묶는 동안 표시를 남겨 정리 작업이 진행 중인 파일을 삭제하지 않게 한다."""
    try:
        mark = in_progress(root)
        mark.__enter__()
    except OSError:                       # 읽기 전용 위치의 백업
        return fmt.pack(root, dest)
    try:
        return fmt.pack(root, dest)
    finally:
        mark.__exit__(None, None, None)


def list_backups(dest_root: Path) -> list[dict]:
    """dest_root 하위의 백업 요약(최신순). 읽기 불가 항목은 건너뛴다."""
    found = []
    if not dest_root.is_dir():
        return found
    for entry in dest_root.iterdir():
        if entry.name.startswith(("_", ".")):
            continue
        if not (entry.is_dir() or entry.name.endswith(fmt.ARCHIVE_SUFFIX)):
            continue
        try:
            found.append({"path": str(entry), **fmt.summarize(entry)})
        except BackupError:
            continue
    return sorted(found, key=lambda s: s.get("created_at") or "", reverse=True)


def extract_config(path: Path, out_dir: Path, password: str | None = None) -> list[str]:
    """백업의 설정 묶음을 out_dir 에 추출한다(DB·docker 불필요). 반환값: 추출한 경로 목록.

    신규 서버로 이전할 때 설치 관리자가 스택 기동 **전에** 호출한다 — `.env` 의 암호화 키와 DB 비밀번호가
    있어야 복원한 DB 를 읽을 수 있다.
    """
    raw = fmt.read_config_tar(fmt.open_backup(path), password)
    out_dir.mkdir(parents=True, exist_ok=True)
    names: list[str] = []
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:") as tar:
        for member in tar:
            parts = Path(member.name).parts
            if member.name.startswith("/") or ".." in parts or not (member.isfile() or member.isdir()):
                raise BackupError(f"설정 모음에 허용되지 않는 항목이 있습니다: {member.name}")
            target = out_dir.joinpath(*parts)
            if member.isdir():
                target.mkdir(parents=True, exist_ok=True)
                continue
            target.parent.mkdir(parents=True, exist_ok=True)
            with open(target, "wb") as f:
                shutil.copyfileobj(tar.extractfile(member), f)  # type: ignore[arg-type]
            fmt.restrict(target)
            names.append(member.name)
    return names


# ─── 복원 ───


class RestoreError(Exception):
    """복원 실패. stage = 실패한 단계 이름, state = 실패 이후의 DB 상태."""

    def __init__(self, stage: str, cause: str, *, state: str = "", done: list[str] | None = None):
        self.stage = stage
        self.cause = cause
        self.state = state
        self.done = done or []
        super().__init__(f"복원 실패 — 단계 '{stage}': {cause}" + (f" ({state})" if state else ""))


@dataclass
class RestoreResult:
    items: list[str]
    stages: list[str]
    schema_from: int
    schema_to: int
    safety_dump: str = ""
    config_restored: bool = False
    notes: list[str] = field(default_factory=list)


STATE_UNTOUCHED = "기존 데이터는 그대로입니다"
STATE_ROLLED_BACK = "DB 를 복원 전 상태로 롤백했습니다"
STATE_ROLLBACK_FAILED = "DB 를 롤백하지 못했습니다 — 복원 전 덤프로 직접 복원해야 합니다"


def check_compat(manifest: fmt.Manifest, *, schema_version: int, pg_version: int | None,
                 secret_key: str, items: list[str], with_config: bool, allow_key_mismatch: bool = False) -> None:
    """해당 백업을 현재 코드·현재 서버에 복원할 수 있는지 판정한다. 불가 시 BackupError."""
    if manifest.schema_version > schema_version:
        raise BackupError(
            f"백업의 스키마 버전({manifest.schema_version})이 지금 제품이 아는 버전({schema_version})보다 높습니다 — "
            f"이 백업을 만든 버전({manifest.data.get('product_version') or '?'}) 이상의 제품에서 복원하십시오"
        )
    theirs = manifest.data.get("postgres_version")
    if "db" in items and theirs and pg_version and theirs // 10000 > pg_version // 10000:
        raise BackupError(
            f"백업을 만든 PostgreSQL({theirs // 10000})이 지금 것({pg_version // 10000})보다 새 버전입니다 — "
            "더 낮은 버전으로는 덤프를 올릴 수 없습니다"
        )
    missing = [i for i in items if i not in manifest.items]
    if missing:
        raise BackupError("백업에 없는 항목입니다: " + ", ".join(missing))
    theirs_fp = manifest.data.get("secret_key_fingerprint") or ""
    if "db" in items and not with_config and not allow_key_mismatch and theirs_fp \
            and theirs_fp != fmt.secret_fingerprint(secret_key):
        raise BackupError(
            "이 백업은 다른 암호화 키(SECRET_KEY)로 만든 것입니다. 지금 키로는 DB 안의 암호화된 값"
            "(외부 메일 비밀번호·2단계 비밀·저장소 키)을 풀 수 없습니다. 백업의 설정까지 복원하려면 "
            "--with-config 를 지정하고, 그래도 진행하려면 --allow-key-mismatch 를 지정하십시오"
        )


def _default_migrate() -> tuple[int, int]:
    """복원한 DB 에 스키마 변경 단계를 적용한다 → (적용 전, 적용 후)."""
    import asyncio

    async def _go() -> tuple[int, int]:
        from app.db import migrate as mg
        from app.db.session import engine

        try:
            result = await mg.migrate(engine)
            return result.from_version, result.to_version
        finally:
            await engine.dispose()

    return asyncio.run(_go())


def _wait_healthy(runner: Runner, container: str, seconds: int, sleep: Callable[[float], None]) -> str | None:
    """컨테이너가 healthy 상태가 될 때까지 대기한다. 문제가 있으면 해당 설명, 없으면 None 을 반환한다."""
    deadline = time.monotonic() + seconds
    last = "상태를 읽지 못했습니다"
    while True:
        info = _inspect(runner, "container", container) or {}
        state = info.get("State") or {}
        health = (state.get("Health") or {}).get("Status")
        if state.get("Running") and health in (None, "healthy"):
            return None
        last = f"실행={bool(state.get('Running'))}, 상태={health or state.get('Status')}"
        if not state.get("Running") and state.get("Status") == "exited":
            return f"컨테이너가 종료됐습니다({last})"
        if time.monotonic() >= deadline:
            return f"{seconds}초 안에 정상 상태가 되지 않았습니다({last})"
        sleep(3)


def restore_backup(
    path: Path,
    *,
    work_root: Path,
    items: list[str] | None = None,
    with_config: bool = False,
    password: str | None = None,
    allow_key_mismatch: bool = False,
    runner: Runner | None = None,
    env: dict[str, str] | None = None,
    migrate: Callable[[], tuple[int, int]] | None = None,
    log: Log = print,
    health_seconds: int = 300,
    sleep: Callable[[float], None] = time.sleep,
    now: datetime | None = None,
    in_place: bool = False,
) -> RestoreResult:
    """백업에서 복원한다. 어느 단계에서든 실패하면 RestoreError(단계 이름·원인·이후 상태)를 발생시킨다.

    순서: 검증 → 버전 판정 → (tar 이면 추출) → 현재 DB 안전 덤프 → 서비스 중지 → 별도 DB 에 적재 →
    교체 → 스키마 변경 단계 → 나머지 항목 → 서비스 기동 → 확인 → 정리.
    DB 는 스키마 변경 단계까지 통과해야 확정되며, 그 이전에 실패하면 원래 DB 로 롤백한다.
    중단 요청(Ctrl+C·컨테이너 중지)도 실패와 동일하게 처리한다 — 원래 DB 로 롤백하고 서비스를 다시 시작한다.
    전체 백업과 동시에 실행하지 않는다.
    """
    try:
        with exclusive(work_root):
            return _restore(path, work_root, items, with_config, password, allow_key_mismatch, runner, env, migrate, log,
                            health_seconds, sleep, now, in_place)
    except BackupError as e:
        raise RestoreError("compat", str(e), state=STATE_UNTOUCHED) from None
    except (KeyboardInterrupt, SystemExit):      # 서비스를 중지하기 전에 중단됨(그 이후는 _restore 가 처리한다)
        raise RestoreError("interrupted", "중단 요청", state=STATE_UNTOUCHED) from None


def _settle_renames(runner: Runner, cfg: StackConfig, log: Log) -> None:
    """이전 복원이 이름 변경 도중 중단되어 DB 가 원래 이름에 없으면 되돌린다. 원래 이름의 DB 가 있으면 변경하지 않는다."""
    def exists(name: str) -> bool:
        return _query(runner, cfg, f"SELECT 1 FROM pg_database WHERE datname = {pl._literal(name)}", db="postgres") == "1"

    for live in (cfg.db_name, "gitea"):
        old = f"{live}_restore_old"
        if not exists(live) and exists(old):
            log(f"[restore] 중단된 이전 복원이 옮겨 둔 DB 를 원래 이름({live})으로 되돌립니다")
            for step in pl.plan_db_undo_rename(live, old, cfg):
                done = runner.run(step.argv, timeout=step.timeout)
                if done.rc != 0:
                    raise BackupError(str(StepFailure(step, done.rc, done.err)))


def _restore(path: Path, work_root: Path, items: list[str] | None, with_config: bool, password: str | None,
             allow_key_mismatch: bool, runner: Runner | None, env: dict[str, str] | None,
             migrate: Callable[[], tuple[int, int]] | None, log: Log, health_seconds: int,
             sleep: Callable[[float], None], now: datetime | None, in_place: bool) -> RestoreResult:
    runner = runner or SubprocessRunner()
    env = dict(os.environ if env is None else env)
    now = now or datetime.now(timezone.utc)
    migrate = migrate or _default_migrate
    stages: list[str] = []
    stamp = now.strftime("%Y%m%d_%H%M%S")

    def fail(stage: str, cause: object, state: str = STATE_UNTOUCHED) -> RestoreError:
        return RestoreError(stage, str(cause), state=state, done=list(stages))

    # 1) 검증
    log("[restore] 백업을 검증합니다")
    try:
        backup = fmt.open_backup(path)
        manifest = backup.manifest
        chosen = list(items) if items is not None else [i for i in manifest.items if i != "config"]
        want_config = with_config or "config" in chosen
        chosen = [i for i in fmt.ITEMS if i in chosen and i != "config"]
        problems = fmt.verify(backup, password=password if want_config else None)
        if problems:
            raise BackupError("; ".join(problems))
        if want_config and "config" not in manifest.items:
            raise BackupError("이 백업에는 설정 항목이 없습니다")
        if want_config and manifest.config_encrypted and not password:
            raise BackupError("이 백업의 설정 항목은 암호로 보호돼 있습니다 — 암호가 필요합니다")
    except BackupError as e:
        raise fail("verify", e) from None
    stages.append("verify")

    # 2) 버전 판정
    stopped_before: list[str] = []
    try:
        _, stopped_before = recover_interrupted(work_root, runner=runner, log=log, restart=False)
        found = discover(runner, env)
        _settle_renames(runner, found.config, log)
        found = discover(runner, env)
        cfg = found.config
        check_compat(manifest, schema_version=_schema_version(), pg_version=postgres_version(runner, cfg),
                     secret_key=env.get("SECRET_KEY", ""), items=chosen, with_config=want_config,
                     allow_key_mismatch=allow_key_mismatch)
        if items is None and "sso" in chosen and not cfg.sso_data:      # SSO 구역을 비활성화한 서버 — 나머지 항목은 복원한다
            chosen.remove("sso")
            log("[restore] SSO 구역이 없어 SAML 서명 키는 복원하지 않습니다")
        stops = pl.restore_stops(cfg, chosen)
        if found.self_container and found.self_container in stops:
            raise BackupError(
                f"실행 중인 {found.self_container} 안에서는 복원할 수 없습니다(복원하려면 자신을 중지해야 합니다). "
                "서버에서 scripts/restore.sh 를 사용하거나 설치 관리자의 복원을 사용하십시오"
            )
        files_by_item = {i: {f["role"]: f["name"] for f in manifest.items[i]["files"]} for i in chosen}
        item_steps = pl.plan_restore_items(cfg, files_by_item, chosen, in_place=in_place)
        undo_steps = pl.plan_undo_volumes(cfg, files_by_item, chosen)
        config_steps = pl.plan_config_restore(cfg) if want_config else []
        check_restore_space(runner, cfg, manifest, chosen, files_by_item, in_place=in_place)
    except (BackupError, ValueError) as e:
        _start_if_stopped(runner, stopped_before, log)
        raise fail("compat", e) from None
    stages.append("compat")

    # 3) tar 이면 작업 폴더에 추출
    #    작업 폴더의 표시에는 중지할 서비스를 기록한다 — 강제 종료된 뒤 다시 복원하면 그 서비스도 함께 기동한다
    to_start = [*stops, *(n for n in stopped_before if n not in stops and _inspect(runner, "container", n) is not None)]
    work = work_root / f"_restore-{stamp}"
    marker = contextlib.ExitStack()

    def cleanup() -> None:
        marker.close()
        shutil.rmtree(work, ignore_errors=True)

    try:
        if backup.is_archive or want_config:
            check_destination(work_root, backup.total_bytes if backup.is_archive else 0)
        try:
            work.mkdir(parents=True, exist_ok=True)
            fmt.restrict(work)
            marker.enter_context(in_progress(work, to_start))
        except OSError:
            if backup.is_archive or want_config:
                raise
        root = fmt.extract(backup, work) if backup.is_archive else backup.path
    except (BackupError, OSError) as e:
        cleanup()
        raise fail("extract", e) from None
    except BaseException:
        cleanup()
        raise
    stages.append("extract")

    def strict(steps: list[Step], base: Path) -> StepFailure | None:
        failures = run_steps(steps, base, runner, log, stop_on_failure=True)
        return failures[0] if failures else None

    result = RestoreResult(items=chosen + (["config"] if want_config else []), stages=stages, schema_from=0, schema_to=0)
    restore_db = "db" in chosen
    live_exists = _query(runner, cfg, f"SELECT 1 FROM pg_database WHERE datname = {pl._literal(cfg.db_name)}",
                         db="postgres") == "1"

    # 4) 안전 덤프 — 현재 DB 에 데이터가 있는 경우에만 수행
    if restore_db and live_exists and _query(runner, cfg, "SELECT to_regclass('public.users') IS NOT NULL") == "t":
        safety_dir = work_root / SAFETY_DIR
        try:
            need = _int(_query(runner, cfg, f"SELECT pg_database_size({pl._literal(cfg.db_name)})")) or 0
            check_destination(safety_dir, need)
            fmt.restrict(safety_dir)
        except BackupError as e:
            cleanup()
            raise fail("safety-dump", e) from None
        name = f"{stamp}.dump"
        log("[restore] 지금 DB 를 떠 둡니다(되돌림용)")
        try:
            bad = strict(pl.plan_safety_dump(cfg, name), safety_dir)
        except BaseException:
            (safety_dir / name).unlink(missing_ok=True)
            cleanup()
            raise
        if bad:
            cleanup()
            raise fail("safety-dump", bad)
        fmt.restrict(safety_dir / name)
        result.safety_dump = str(safety_dir / name)
        stages.append("safety-dump")

    # 5) 서비스 중지 — 이 시점부터는 결과와 무관하게 반드시 재기동
    log("[restore] 서비스를 세웁니다: " + (", ".join(stops) or "(없음)"))
    start_steps = pl.plan_start(list(reversed(to_start)))

    def start_services() -> list[StepFailure]:
        return run_steps(start_steps, root, runner, log, stop_on_failure=False)

    def abort(stage: str, cause: object, state: str) -> RestoreError:
        start_services()
        cleanup()
        return fail(stage, cause, state)

    old_db, new_db = pl.restore_db_name(cfg, "restore_old"), pl.restore_db_name(cfg, "restore_new")

    def exists(name: str) -> bool:
        return _query(runner, cfg, f"SELECT 1 FROM pg_database WHERE datname = {pl._literal(name)}", db="postgres") == "1"

    # 완료되지 않은 이전 복원이 보존한 원래 DB — 삭제하지 않고 이름을 변경하여 남긴다
    kept_old = pl.kept_db_name(cfg, stamp) if restore_db and live_exists and exists(old_db) else None
    if kept_old:
        result.notes.append(f"완료되지 않은 이전 복원이 보존한 DB 를 {kept_old} 로 남겼습니다 — 필요하지 않으면 직접 삭제하십시오")

    # 중단 요청의 처리 — 확정 전이면 원래 DB 로 롤백하고, 교체 중이던 볼륨을 되돌리고, 서비스를 다시 시작한다
    phase = "stop"

    def interrupted(cause: BaseException) -> RestoreError:
        log("[restore] 중단 요청을 받았습니다 — 되돌립니다")
        state = STATE_UNTOUCHED
        if phase == "swap" and restore_db:
            if not exists(new_db) and exists(old_db):            # 교체까지 완료됨 — 스키마 변경 도중
                failed = run_steps(pl.plan_db_rollback(cfg, swapped=True), root, runner, log, stop_on_failure=False)
                state = STATE_ROLLBACK_FAILED if failed else STATE_ROLLED_BACK
            elif not live_exists and exists(cfg.db_name):
                state = "백업의 DB 만 올라와 있습니다 — 복원을 다시 실행하십시오"
            else:
                with contextlib.suppress(BackupError):
                    _settle_renames(runner, cfg, log)
        if phase in ("load", "swap") and restore_db:
            run_steps(pl.plan_db_rollback(cfg, swapped=False), root, runner, log, stop_on_failure=False)
        if phase == "items":
            state = kept
            run_steps(undo_steps, root, runner, log, stop_on_failure=False)
            with contextlib.suppress(BackupError):
                _settle_renames(runner, cfg, log)
        return abort("interrupted", f"중단 요청({type(cause).__name__})", state)

    kept = "DB 는 건드리지 않았습니다"
    try:
        bad = strict(pl.plan_stop(stops), root)
    except (KeyboardInterrupt, SystemExit) as e:
        raise interrupted(e) from None
    if bad:
        raise abort("stop", bad, STATE_UNTOUCHED)
    stages.append("stop")

    try:
        if restore_db:
            # 6) 별도 DB 에 적재 — 실패해도 사용 중이던 DB 는 유지
            phase = "load"
            log("[restore] DB 를 올립니다")
            bad = strict(pl.plan_db_load(cfg, dump=files_by_item["db"]["dump"]), root)
            if bad:
                run_steps(pl.plan_db_rollback(cfg, swapped=False), root, runner, log, stop_on_failure=False)
                raise abort("db-load", bad, STATE_UNTOUCHED)
            stages.append("db-load")

            def roll_back() -> str:
                if not live_exists:
                    return STATE_ROLLBACK_FAILED
                failed = run_steps(pl.plan_db_rollback(cfg, swapped=True), root, runner, log, stop_on_failure=False)
                return STATE_ROLLBACK_FAILED if failed else STATE_ROLLED_BACK

            # 7) 교체
            phase = "swap"
            bad = strict(pl.plan_db_swap(cfg, live_exists=live_exists, keep_old_as=kept_old), root)
            if bad:
                # 이름 변경이 중간에 중단되었을 수 있음 — 원래 DB 가 이동된 상태이면 복원
                moved = _query(runner, cfg, "SELECT 1 FROM pg_database WHERE datname = "
                               + pl._literal(pl.restore_db_name(cfg, "restore_old")), db="postgres") == "1"
                still = _query(runner, cfg, f"SELECT 1 FROM pg_database WHERE datname = {pl._literal(cfg.db_name)}",
                               db="postgres") == "1"
                state = roll_back() if moved and not still else STATE_UNTOUCHED
                run_steps(pl.plan_db_rollback(cfg, swapped=False), root, runner, log, stop_on_failure=False)
                raise abort("db-swap", bad, state)
            stages.append("db-swap")

            # 8) 스키마 변경 단계 — 백업 버전이 더 낮으면 이 단계에서 상향
            log("[restore] 스키마 변경 단계를 적용합니다")
            try:
                result.schema_from, result.schema_to = migrate()
            except Exception as e:  # noqa: BLE001 — 모든 실패는 원래 DB 로 롤백
                raise abort("migrate", e, roll_back()) from None
            stages.append("migrate")

        # 9) 나머지 항목 — 롤백 불가 항목이므로 롤백 가능한 단계가 모두 끝난 뒤 수행
        kept = ("복원한 DB 는 그대로 두었습니다. 복원 전 DB 는 "
                f"{pl.restore_db_name(cfg, 'restore_old')} 와 {result.safety_dump or '(안전 덤프 없음)'} 에 있습니다"
                ) if restore_db else "DB 는 건드리지 않았습니다"
        phase = "items"
        if item_steps:
            log("[restore] 나머지 항목을 되돌립니다")
            bad = strict(item_steps, root)
            if bad:
                with contextlib.suppress(BackupError):
                    _settle_renames(runner, cfg, log)            # Git DB 교체 도중 실패한 경우
                raise abort("items", bad, kept + (
                    ". 실패한 항목은 기존 내용이 삭제되었을 수 있습니다(--in-place)" if in_place
                    else ". 실패한 항목은 기존 내용을 유지합니다"))
            stages.append("items")
        if config_steps:
            # 설정 묶음은 (복호화하여) 작업 폴더에 임시 추출해 전달한 뒤 즉시 삭제
            plain = work / "config.tar"
            try:
                work.mkdir(parents=True, exist_ok=True)
                fmt.restrict(work)
                plain.write_bytes(fmt.read_config_tar(backup, password))
                fmt.restrict(plain)
                bad = strict(config_steps, work)
            except (BackupError, OSError) as e:
                raise abort("config", e, kept) from None
            finally:
                plain.unlink(missing_ok=True)
            if bad:
                raise abort("config", bad, kept)
            stages.append("config")
            result.config_restored = True
            result.notes.append("설정(.env)을 복원했습니다 — 컨테이너에 반영하려면 스택을 다시 만드십시오(docker compose up -d)")
    except (KeyboardInterrupt, SystemExit) as e:
        raise interrupted(e) from None

    # 10) 서비스 기동
    log("[restore] 서비스를 다시 띄웁니다")
    try:
        failed = start_services()
        if failed:
            cleanup()
            raise fail("start", failed[0], kept)
        stages.append("start")

        # 11) 확인
        if found.backend in to_start:
            problem = _wait_healthy(runner, found.backend, health_seconds, sleep)
            if problem:
                cleanup()
                raise fail("check", f"{found.backend}: {problem}", kept)
            stages.append("check")
    except (KeyboardInterrupt, SystemExit) as e:
        raise abort("interrupted", f"중단 요청({type(e).__name__})", kept) from None

    # 12) 정리 — 이동해 둔 원래 DB 는 이 단계에서 삭제(안전 덤프는 보존)
    if restore_db:
        if run_steps(pl.plan_db_cleanup(cfg), root, runner, log, stop_on_failure=False):
            result.notes.append(f"옮겨 둔 원래 DB({pl.restore_db_name(cfg, 'restore_old')})를 삭제하지 못했습니다 — 직접 삭제하십시오")
    for old in sorted((work_root / SAFETY_DIR).glob("*.dump"), reverse=True)[SAFETY_KEEP:]:
        old.unlink(missing_ok=True)
    cleanup()
    result.notes.insert(0, "세션은 백업하지 않습니다 — 모든 사용자가 다시 로그인해야 합니다")
    if "files" in chosen and manifest.data.get("install_id"):
        result.notes.append("파일 저장소의 설치 마커는 백업을 만든 설치의 것입니다 — 설치 id(JW_INSTALL_ID)가 다르면 맞춰야 합니다")
    log("[restore] 끝났습니다")
    return result
