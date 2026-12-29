"""회의 서버(LiveKit)의 내장 TURN/TLS 에 갱신된 인증서를 반영한다.

LiveKit 은 turn.cert_file 을 시작할 때 한 번만 읽는다. certbot 이 인증서를 갱신해도 ws-livekit 을 재시작하지 않으면 이전 인증서를
계속 제공하며, 만료되면 UDP 가 차단된 네트워크의 사용자가 회의에 연결할 수 없다. 재시작하면 진행 중인 회의가 끊긴다.

30분마다 회의 서버가 실제로 제공하는 인증서와 디스크의 인증서를 비교한다. 다르면 참가자가 있는 회의가 없을 때 재시작한다. 제공
중인 인증서의 만료가 ops.livekit_cert_force_days(기본 3일) 이내이면 회의가 있어도 재시작한다. ops.livekit_cert_autoreload 가
false 이면 재시작하지 않고, 만료가 임박하면 관리자에게 알린다. 설정은 관리 › 시스템 › 서비스 상태에서 변경한다.

TURN 의 사용 여부와 인증서의 위치는 회의 서버의 설정 파일(/etc/livekit.yaml)에서 읽는다. 설치 관리자가 만든 설정과 직접 작성한
설정을 같은 방법으로 처리하기 위해서이다.
"""

from __future__ import annotations

import asyncio
import io
import logging
import socket
import ssl
import tarfile
from dataclasses import dataclass
from datetime import datetime, timezone

logger = logging.getLogger(__name__)

LIVEKIT_CONTAINER = "ws-livekit"
LIVEKIT_HOST = "livekit"
CONFIG_PATH = "/etc/livekit.yaml"
INTERVAL_SEC = 1800

KEY_AUTORELOAD = "ops.livekit_cert_autoreload"
KEY_FORCE_DAYS = "ops.livekit_cert_force_days"
FORCE_DAYS_DEFAULT = 3
FORCE_DAYS_MAX = 60


@dataclass
class CertInfo:
    fingerprint: str
    not_after: datetime


@dataclass
class TurnConfig:
    domain: str
    port: int
    cert_file: str


async def _docker(*args: str, timeout: float = 30) -> bytes:
    """docker CLI 의 표준 출력. 실패하면 RuntimeError."""
    proc = await asyncio.create_subprocess_exec(
        "docker", *args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout=timeout)
    except BaseException:
        if proc.returncode is None:
            proc.kill()
        raise
    if proc.returncode != 0:
        raise RuntimeError((err or b"").decode("utf-8", "replace").strip()[:200] or f"docker {args[0]} rc={proc.returncode}")
    return out


async def livekit_running() -> bool:
    try:
        return (await _docker("inspect", "-f", "{{.State.Running}}", LIVEKIT_CONTAINER)).strip() == b"true"
    except (RuntimeError, OSError):
        return False


async def _container_file(path: str) -> bytes:
    """회의 서버 컨테이너의 파일. 이미지에 셸이 없으므로 docker cp 의 tar 출력에서 읽는다(-L: 심볼릭 링크의 대상)."""
    out = await _docker("cp", "-L", f"{LIVEKIT_CONTAINER}:{path}", "-")
    with tarfile.open(fileobj=io.BytesIO(out)) as tf:
        for m in tf.getmembers():
            f = tf.extractfile(m) if m.isfile() else None
            if f is not None:
                return f.read()
    raise RuntimeError(f"{path}: 파일이 아닙니다")


def parse_config(data: bytes) -> TurnConfig | None:
    """livekit.yaml 의 TURN/TLS 설정. TURN 을 사용하지 않거나 인증서를 지정하지 않았으면 None."""
    import yaml

    turn = (yaml.safe_load(data) or {}).get("turn") or {}
    port = int(turn.get("tls_port") or 0)
    if not turn.get("enabled") or not turn.get("cert_file") or turn.get("external_tls") or not port:
        return None
    return TurnConfig(str(turn.get("domain") or ""), port, str(turn["cert_file"]))


def parse_cert(data: bytes) -> CertInfo:
    """PEM(체인이면 첫 인증서) 또는 DER 의 지문과 만료."""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes

    cert = x509.load_pem_x509_certificate(data) if b"-----BEGIN" in data else x509.load_der_x509_certificate(data)
    return CertInfo(fingerprint=cert.fingerprint(hashes.SHA256()).hex(), not_after=cert.not_valid_after_utc)


def _fetch_served_der(host: str, port: int, sni: str, timeout: float = 10.0) -> bytes:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE        # 만료되었거나 이름이 다른 인증서도 읽어서 비교해야 한다. 데이터는 전송하지 않는다
    with socket.create_connection((host, port), timeout=timeout) as sock:
        with ctx.wrap_socket(sock, server_hostname=sni or None) as tls:
            der = tls.getpeercert(binary_form=True)
    if not der:
        raise RuntimeError("인증서를 받지 못했습니다")
    return der


async def served_cert(cfg: TurnConfig) -> CertInfo:
    return parse_cert(await asyncio.to_thread(_fetch_served_der, LIVEKIT_HOST, cfg.port, cfg.domain))


async def disk_cert(cfg: TurnConfig) -> CertInfo:
    return parse_cert(await _container_file(cfg.cert_file))


def decide(served: CertInfo, disk: CertInfo, active_rooms: int, force_days: int,
           now: datetime | None = None) -> str:
    """none | restart | defer.

    만료일의 선후는 비교하지 않는다. 임시 인증서(자체 서명, 유효 기간이 길다)를 공인 인증서로 교체하면 새 인증서의 만료가 더 빠르다.
    """
    now = now or datetime.now(timezone.utc)
    if served.fingerprint == disk.fingerprint or disk.not_after <= now:
        return "none"
    left = (served.not_after - now).total_seconds() / 86400
    return "restart" if active_rooms <= 0 or left <= force_days else "defer"


def flags_from(kv: dict[str, str | None]) -> tuple[bool, int]:
    """설정값 → (자동 재시작, 회의 중에도 반영하는 기한(일))."""
    auto = (kv.get(KEY_AUTORELOAD) or "true").strip().lower() != "false"
    try:
        force = max(0, min(FORCE_DAYS_MAX, int(kv.get(KEY_FORCE_DAYS) or FORCE_DAYS_DEFAULT)))
    except ValueError:
        force = FORCE_DAYS_DEFAULT
    return auto, force


async def load_flags(db) -> tuple[bool, int]:
    from app.admin.settings import get_setting

    return flags_from({k: await get_setting(db, k) for k in (KEY_AUTORELOAD, KEY_FORCE_DAYS)})


async def _active_rooms() -> int:
    from app.meetings import livekit

    if not livekit.is_configured():
        return 0
    return sum(1 for r in await livekit.list_rooms() if (r.get("num_participants") or 0) > 0)


async def _restart_livekit() -> None:
    await _docker("restart", "-t", "20", LIVEKIT_CONTAINER, timeout=90)


async def _alert(body: str) -> None:
    from app.services.disk_watch import notify_admins_daily

    await notify_admins_daily("turn-cert", "회의 서버에 새 인증서를 적용하지 못했습니다", body, "/admin/system")


async def check_once() -> str:
    """한 번 확인한다. none | restart | defer | skip(회의 서버 또는 TURN 미사용) | disabled(자동 재시작 꺼짐) | error."""
    from app.db.session import async_session

    if not await livekit_running():
        return "skip"
    try:
        cfg = parse_config(await _container_file(CONFIG_PATH))
        if cfg is None:
            return "skip"
        disk = await disk_cert(cfg)
        served = await served_cert(cfg)
    except Exception as e:  # noqa: BLE001
        logger.warning("[turn-cert] 인증서를 비교하지 못했습니다: %s", e)
        return "error"
    try:
        active = await _active_rooms()
    except Exception as e:  # noqa: BLE001 — 회의 목록을 조회할 수 없으면 회의가 있는 것으로 보고 기한까지 미룬다
        logger.warning("[turn-cert] 회의 목록을 조회하지 못했습니다: %s", e)
        active = 1
    async with async_session() as db:
        auto, force_days = await load_flags(db)
    action = decide(served, disk, active, force_days)
    if action == "none":
        return action
    until = served.not_after.date().isoformat()
    if not auto:
        logger.warning("[turn-cert] 갱신된 인증서가 있으나 자동 재시작이 꺼져 있습니다(제공 중인 인증서의 만료 %s)", until)
        if (served.not_after - datetime.now(timezone.utc)).days <= max(force_days, FORCE_DAYS_DEFAULT):
            await _alert(f"제공 중인 인증서가 {until} 에 만료됩니다. 자동 재시작이 꺼져 있으므로 회의가 없을 때 livekit 을 재시작하십시오.")
        return "disabled"
    if action == "defer":
        logger.info("[turn-cert] 진행 중인 회의 %d개 — 회의가 끝나면 새 인증서를 반영합니다(만료 %s)", active, until)
        return action
    logger.warning("[turn-cert] 새 인증서를 반영하기 위해 %s 을 재시작합니다(만료 %s → %s)",
                   LIVEKIT_CONTAINER, until, disk.not_after.date())
    try:
        await _restart_livekit()
    except Exception as e:  # noqa: BLE001 — 다음 주기에 다시 시도한다
        logger.error("[turn-cert] %s 재시작 실패: %s", LIVEKIT_CONTAINER, e)
        await _alert(f"livekit 을 재시작하지 못했습니다. 제공 중인 인증서가 {until} 에 만료됩니다.")
        return "error"
    return "restart"


async def run_turn_cert_loop() -> None:
    """한 주기에 한 워커만 확인한다."""
    from app.jobs.lock import try_acquire

    await asyncio.sleep(120)
    while True:
        try:
            if await try_acquire("livekit:turn-cert", ttl=INTERVAL_SEC - 100):
                await check_once()
        except asyncio.CancelledError:
            raise
        except Exception as e:  # noqa: BLE001
            logger.error("[turn-cert] 확인 실패: %s", e)
        await asyncio.sleep(INTERVAL_SEC)
