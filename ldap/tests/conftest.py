"""스레드 작업을 같은 호출 안에서 완료하여 네트워크 없이 LDAP PDU 를 검사한다."""

from contextlib import chdir
from pathlib import Path

import pytest
from twisted.internet import defer

# 리포 루트에서 실행해도 상위 프로젝트의 환경 파일을 설정으로 읽지 않는다.
with chdir(Path(__file__).resolve().parents[1]):
    from app import server


@pytest.fixture(autouse=True)
def synchronous_workers(monkeypatch):
    monkeypatch.setattr(server.threads, "deferToThread", defer.maybeDeferred)
