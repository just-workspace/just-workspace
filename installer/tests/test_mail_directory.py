"""메일 디렉터리의 방식(MAIL_DIRECTORY_MODE) — 신규 설치에서만 on 으로 결정하고, 기존 설치·업데이트·구역 변경·복원에서는 유지한다."""

import pytest

from app import envfile, render, update_restack
from tests.harness import Host

INIT = ("exec", "ws-backend", "mail-directory", "init")


def mode_of(host) -> str:
    return envfile.parse(host.paths.env_file.read_text(encoding="utf-8")).get("MAIL_DIRECTORY_MODE", "(없음)")


def fresh(tmp_path, **answers):
    host = Host(tmp_path)
    host.services += ["mailserver", "onlyoffice"]
    svc = host.install(**answers)
    state = svc.engine.run()
    return host, svc, state


def as_1_1_0(host, svc) -> None:
    """1.1.0 이 설치한 서버의 상태 — 방식의 저장값과 `.env` 의 변수가 모두 없다."""
    data = svc.store.env_secrets()
    data.pop("MAIL_DIRECTORY_MODE")
    data[render.MANUAL_WRITTEN_KEY] = {"SAML_SPS_JSON": ""}
    data.pop(render.EXTRA_WRITTEN_KEY, None)
    svc.store.write("env.secret.json", data)
    env = host.paths.env_file
    lines = [x for x in env.read_text(encoding="utf-8").splitlines() if not x.startswith("MAIL_DIRECTORY_MODE")]
    env.write_text("\n".join(lines) + "\n", encoding="utf-8")


def test_new_install_starts_with_the_directory(tmp_path):
    host, svc, state = fresh(tmp_path)
    assert state["status"] == "done", state["error"]
    assert mode_of(host) == "on"
    r = host.runner
    # 첫 관리자의 사서함까지 등록하므로 계정을 생성한 뒤, 마법사를 잠그기 전에 실행한다
    assert r.index("compose", "up", "mailserver") < r.index("exec", "ws-backend", "seed-admin") < r.index(*INIT)
    assert len(r.find(*INIT)) == 1
    # DMS 는 계정 파일에 계정이 있어야 기동하고, off 로 되돌리면 다시 사용하므로 계정 파일도 작성한다
    accounts = (host.paths.stack / "mailserver/config/postfix-accounts.cf").read_text(encoding="utf-8")
    assert [x.split("|")[0] for x in accounts.splitlines()] == ["noreply@example.com", "admin@example.com"]


def test_failed_registration_stops_the_install_and_can_be_retried(tmp_path):
    host = Host(tmp_path)
    host.services += ["mailserver", "onlyoffice"]
    host.runner.on(*INIT, rc=1, err="ERROR: 계정 파일을 읽을 수 없습니다")
    svc = host.install()
    state = svc.engine.run()
    assert (state["error"]["step"], state["error"]["cause"]) == ("admin", "mail_directory_failed")
    assert not svc.store.locked
    host.runner.on(*INIT, out="메일 디렉터리의 사용을 시작했습니다\n")
    assert svc.engine.retry()
    svc.engine._thread.join(60)
    assert svc.engine.status()["status"] == "done" and svc.store.locked and mode_of(host) == "on"


def test_the_default_is_decided_in_one_place(tmp_path, monkeypatch):
    """상수 하나로 신규 설치의 기본값을 이전 방식으로 되돌린다."""
    monkeypatch.setattr(render, "NEW_INSTALL_MAIL_DIRECTORY", "off")
    host, _, state = fresh(tmp_path)
    assert state["status"] == "done" and mode_of(host) == "off" and not host.runner.find(*INIT)


def test_external_mail_does_not_register_accounts(tmp_path):
    host, _, state = fresh(tmp_path, mail={"kind": "external", "host": "smtp.example.net", "username": "a@example.net", "password": "secret-pass"})
    assert state["status"] == "done", state["error"]
    assert not host.runner.find(*INIT)


def test_mail_zone_added_to_a_new_install_registers_existing_users(tmp_path):
    """메일 없이 신규 설치한 서버 — 나중에 메일 구역을 켜면 디렉터리 방식으로 시작한다."""
    host, svc, state = fresh(tmp_path, preset=None, zones=["chat"], mail={})
    assert state["status"] == "done" and not host.runner.find(*INIT)
    job = svc.zones.enable("mail", {"kind": "builtin", "mail_domain": "example.com"})
    svc.zones.wait(30)
    assert svc.zones.job(job["id"])["status"] == "done", svc.zones.job(job["id"])["error"]
    assert mode_of(host) == "on"
    r = host.runner
    backend_ups = [i for i, c in enumerate(r.calls) if "up" in c and c[-1] == "backend"]
    assert r.index(*INIT) > backend_ups[-1]          # 새 .env(내장 메일·도메인)를 읽은 backend 에서 실행한다


def test_failed_registration_rolls_the_mail_zone_back(tmp_path):
    host, svc, _ = fresh(tmp_path, preset=None, zones=["chat"], mail={})
    host.runner.on(*INIT, rc=1, err="ERROR")
    job = svc.zones.enable("mail", {"kind": "builtin", "mail_domain": "example.com"})
    svc.zones.wait(30)
    done = svc.zones.job(job["id"])
    assert done["status"] == "failed" and done["error"]["cause"] == "mail_directory_failed"
    assert "mail" not in svc.zones.enabled() and "ws-mailserver" not in host.running


@pytest.mark.parametrize("zones", [["mail", "chat"], ["chat"]])
def test_existing_install_stays_on_account_files(tmp_path, zones):
    """1.1.0 에서 업데이트한 설치 — 업데이트·구역 변경·메일 구역의 추가로 방식이 바뀌지 않는다."""
    host, svc, _ = fresh(tmp_path, preset=None, zones=zones, **({} if "mail" in zones else {"mail": {}}))
    as_1_1_0(host, svc)
    host.runner.calls.clear(), host.runner.inputs.clear()
    update_restack.restack(host.paths, "localhost", "1.0.0")
    assert mode_of(host) == "off"
    target = "contacts" if "mail" in zones else "mail"
    if target == "mail":
        svc.zones.enable("mail", {"kind": "builtin", "mail_domain": "example.com"})
    else:
        svc.zones.disable("chat")
    svc.zones.wait(30)
    assert mode_of(host) == "off" and not host.runner.find(*INIT)
    update_restack.restack(host.paths, "localhost", "1.0.0")
    assert mode_of(host) == "off"


@pytest.mark.parametrize("start,edit", [("on", "off"), ("off", "on")])
def test_a_change_made_in_env_is_kept(tmp_path, start, edit):
    """docs/operate.md 의 전환·원복 — 관리자가 `.env` 에서 변경한 값은 다음에 파일을 다시 작성해도 유지한다."""
    host, svc, _ = fresh(tmp_path)
    if start == "off":
        as_1_1_0(host, svc)
        update_restack.restack(host.paths, "localhost", "1.0.0")
    env = host.paths.env_file
    text = env.read_text(encoding="utf-8")
    assert f"MAIL_DIRECTORY_MODE={start}\n" in text
    env.write_text(text.replace(f"MAIL_DIRECTORY_MODE={start}\n", f"MAIL_DIRECTORY_MODE={edit}\n"), encoding="utf-8")
    for _ in range(2):
        update_restack.restack(host.paths, "localhost", "1.0.0")
        assert mode_of(host) == edit


@pytest.mark.parametrize("backup,expected", [(None, "off"), ("off", "off"), ("on", "on")])
def test_restore_keeps_the_mode_of_the_backup(tmp_path, monkeypatch, backup, expected):
    """복원은 신규 설치의 기본값이 아니라 백업의 방식을 따른다. 앞서 실패한 신규 설치의 값이 남아 있어도 같다."""
    from tests import test_restore as tr

    env = {k: v for k, v in tr.OLD_ENV.items() if k != "MAIL_DIRECTORY_MODE"} | ({"MAIL_DIRECTORY_MODE": backup} if backup else {})
    monkeypatch.setattr(tr, "OLD_ENV", env)
    host, _, svc, mgr = tr.make(tmp_path)
    svc.store.update_env_secrets({"MAIL_DIRECTORY_MODE": "on"})
    state = tr.run_restore(svc, mgr, {"domain": "new.example.com", "storage": {"kind": "local"}})
    assert state["status"] == "done", state["error"]
    assert mode_of(host) == expected and not host.runner.find(*INIT)
