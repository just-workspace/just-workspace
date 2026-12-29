"""관리 API 의 관리자 판정과 재인증의 단일 경로 시험.

1. 정적 검사: 라우터에서 `if not user.is_admin: raise ...` 형태의 직접 판정을 금지한다.
   관리자 판정은 app.auth.admin_guard(ensure_admin·require_admin)만 사용한다.
2. 동작 검사: 재인증 정책을 켜면 관리 엔드포인트가 403(X-Stepup-Required)을 반환한다.
"""
from __future__ import annotations

import ast
import pathlib

import pytest

from tests.duo_fakes import clear_settings, duo_env, make_user, set_settings, web  # noqa: F401

PW = "Correct-Horse-9"
APP_DIR = pathlib.Path(__file__).resolve().parent.parent / "app"
PLUGINS_DIR = pathlib.Path(__file__).resolve().parent.parent.parent / "plugins"

# 판정 본체와 서버 명령(요청이 없다)
ALLOWED = {("auth/admin_guard.py", "ensure_admin"), ("cli.py", "reset_admin")}


def _is_not_admin(t) -> bool:
    if isinstance(t, ast.UnaryOp) and isinstance(t.op, ast.Not):
        v = t.operand
        if isinstance(v, ast.Attribute) and v.attr == "is_admin":
            return True
        if (isinstance(v, ast.Call) and getattr(v.func, "id", "") == "getattr" and len(v.args) >= 2
                and isinstance(v.args[1], ast.Constant) and v.args[1].value == "is_admin"):
            return True
    return False


def _guarded_by_dependency(fn) -> bool:
    """인자 기본값이 Depends(require_admin) 이면 이미 판정을 거쳤다."""
    for d in fn.args.defaults + fn.args.kw_defaults:
        if isinstance(d, ast.Call) and getattr(d.func, "id", "") == "Depends" and d.args \
                and getattr(d.args[0], "id", "") == "require_admin":
            return True
    return False


def _violations(root: pathlib.Path) -> list[str]:
    out = []
    for p in sorted(root.rglob("*.py")):
        if "node_modules" in p.parts:
            continue
        rel = p.relative_to(root).as_posix()
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for fn in ast.walk(tree):
            if not isinstance(fn, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if (rel, fn.name) in ALLOWED or _guarded_by_dependency(fn):
                continue
            for n in ast.walk(fn):
                if isinstance(n, ast.If) and _is_not_admin(n.test) and any(isinstance(b, ast.Raise) for b in n.body):
                    out.append(f"{rel}:{n.lineno} {fn.name}")
    return out


def test_no_direct_is_admin_gate_in_core():
    v = _violations(APP_DIR)
    assert not v, "관리자 판정은 app.auth.admin_guard 를 사용한다 — 직접 판정: " + ", ".join(v)


def test_no_direct_is_admin_gate_in_bundled_plugins():
    if not PLUGINS_DIR.is_dir():
        pytest.skip("번들 플러그인 디렉터리가 없는 실행 환경")
    v = _violations(PLUGINS_DIR)
    assert not v, "플러그인도 app.auth.admin_guard 를 사용한다 — 직접 판정: " + ", ".join(v)


def test_every_admin_route_uses_the_guard():
    """관리 경로의 모든 엔드포인트가 require_admin 에 의존한다(핸들러 안의 판정에 의존하지 않는다)."""
    from fastapi.routing import APIRoute

    from app.auth.admin_guard import require_admin
    from app.main import app

    def guarded(dep) -> bool:
        return dep.call is require_admin or any(guarded(d) for d in dep.dependencies)

    def endpoints(routes):
        for r in routes:
            if isinstance(r, APIRoute):
                yield r
            elif hasattr(r, "original_router"):
                yield from endpoints(r.original_router.routes)

    routes = {(m, r.path): r for r in endpoints(app.routes) for m in r.methods}
    admin = {k: r for k, r in routes.items() if k[1].startswith("/api/admin/")}
    assert len(admin) > 100
    missing = [k for k, r in admin.items() if not guarded(r.dependant)]
    # 관리 경로 밖에 있는 관리자 전용 엔드포인트
    for k in (("PUT", "/api/ai/config"), ("POST", "/api/ai/config/test"), ("POST", "/api/ai/connections"),
              ("PUT", "/api/ai/governance"), ("PUT", "/api/mail/oauth/config"), ("PATCH", "/api/setup/storage"),
              ("PATCH", "/api/setup/auth-order"), ("POST", "/api/files/search/reindex"), ("POST", "/api/board/boards")):
        if not guarded(routes[k].dependant):
            missing.append(k)
    assert not missing


async def test_ensure_admin_rejects_non_admin_without_request():
    from fastapi import HTTPException

    from app.auth.admin_guard import ensure_admin

    class U:
        is_admin = False

    with pytest.raises(HTTPException) as e:
        await ensure_admin(None, None, U())
    assert e.value.status_code == 403


# 라우터가 is_admin 을 직접 비교하던 경로
BYPASSED = [
    ("GET", "/api/admin/groups", None),
    ("GET", "/api/admin/backup", None),
    ("GET", "/api/admin/backup/does-not-exist/download", None),
    ("GET", "/api/admin/plugins", None),
    ("PATCH", "/api/admin/modules/board", {"enabled": True}),
    ("PATCH", "/api/admin/plugins/none", {"enabled": True}),
    ("GET", "/api/setup/features", None),
    ("GET", "/api/setup/auth-order", None),
    ("GET", "/api/mail/oauth/config", None),
    ("GET", "/api/admin/auth/ldap", None),
    ("GET", "/api/ai/config", None),
]


@pytest.fixture()
async def stepup_admin(client, duo_env):
    await clear_settings(("auth.stepup.",))
    admin = await make_user(is_admin=True)
    r = await client.post("/api/auth/login", json={"username": admin.username, "password": PW}, headers=web())
    assert r.status_code == 200, r.text
    await set_settings({"auth.stepup.enabled": "true", "auth.stepup.admin": "true",
                        "auth.stepup.window_minutes": "10"})
    from app.auth import stepup
    stepup._cache.clear()
    yield admin
    await clear_settings(("auth.stepup.",))
    stepup._cache.clear()


async def _call(client, method, path, body):
    return await client.request(method, path, json=body, headers=web())


async def test_bypassed_admin_endpoints_now_require_stepup(client, stepup_admin):
    for method, path, body in BYPASSED:
        r = await _call(client, method, path, body)
        assert r.status_code == 403 and r.headers.get("x-stepup-required") == "1", (method, path, r.status_code)

    # 2단계 수단이 없는 계정은 비밀번호를 다시 확인하면 같은 요청이 통과한다
    assert (await client.post("/api/auth/stepup/password", json={"password": PW}, headers=web())).status_code == 200
    for method, path, body in BYPASSED:
        r = await _call(client, method, path, body)
        assert r.headers.get("x-stepup-required") is None, (method, path, r.status_code)


async def test_policy_off_keeps_existing_behavior(client, duo_env):
    await clear_settings(("auth.stepup.",))
    from app.auth import stepup
    stepup._cache.clear()
    admin = await make_user(is_admin=True)
    await client.post("/api/auth/login", json={"username": admin.username, "password": PW}, headers=web())
    assert (await client.get("/api/admin/groups")).status_code == 200


async def test_non_admin_still_403(client, duo_env):
    u = await make_user()
    await client.post("/api/auth/login", json={"username": u.username, "password": PW}, headers=web())
    r = await client.get("/api/admin/groups")
    assert r.status_code == 403 and r.headers.get("x-stepup-required") is None


async def test_chat_policy_non_admin_keeps_structured_error():
    """채팅 정책 변경 거부는 채팅 API 의 구조화 오류({code, message}) 형식을 유지한다."""
    from fastapi import HTTPException

    from app.chat.router22 import put_chat_policy
    from app.chat.schemas import ChatPolicyUpdate

    class U:
        id = "u1"
        is_admin = False

    with pytest.raises(HTTPException) as e:
        await put_chat_policy(ChatPolicyUpdate(), user=U(), db=None, request=None)
    assert e.value.status_code == 403 and e.value.detail["code"] == "forbidden"


async def test_paths_without_stepup(monkeypatch):
    """플러그인 자체 API 와 진행 상태의 조회는 관리자 여부만 확인한다. 작업의 시작·취소와 플러그인 관리는 재인증 대상이다."""
    from types import SimpleNamespace

    from fastapi import HTTPException

    from app.auth import admin_guard, stepup

    async def _deny(*a, **k):
        raise HTTPException(status_code=403, headers={"X-Stepup-Required": "1"})

    monkeypatch.setattr(stepup, "require_recent_mfa_for", _deny)
    admin = SimpleNamespace(is_admin=True)

    def req(method, path):
        return SimpleNamespace(method=method, url=SimpleNamespace(path=path))

    for method, path in (("GET", "/api/plugins/demo/overview"), ("POST", "/api/plugins/demo/run"),
                         ("GET", "/api/admin/system/update/status"), ("GET", "/api/admin/system/update/jobs/j1"),
                         ("GET", "/api/admin/system/jobs/j1"), ("GET", "/api/admin/apps/config")):
        await admin_guard.ensure_admin(req(method, path), None, admin)
        with pytest.raises(HTTPException) as e:
            await admin_guard.ensure_admin(req(method, path), None, SimpleNamespace(is_admin=False))
        assert e.value.status_code == 403
    for method, path in (("GET", "/api/admin/plugins/demo"), ("PUT", "/api/admin/apps/config"),
                         ("POST", "/api/admin/system/update/jobs/j1/action"), ("GET", "/api/admin/system/jobs/j1/log"),
                         ("GET", "/api/admin/system/update/status/x"), ("POST", "/api/admin/system/update/apply")):
        with pytest.raises(HTTPException) as e:
            await admin_guard.ensure_admin(req(method, path), None, admin)
        assert e.value.headers == {"X-Stepup-Required": "1"}, (method, path)
