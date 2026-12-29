"""회귀 — WOPI 잠금·file_id 에 소유자가 포함되어 사용자 간 충돌·탈취가 발생하지 않는다."""

import pytest
from fastapi import HTTPException

from app.wopi import locks
from app.wopi import router as wr
from app.wopi.tokens import create_wopi_token, validate_wopi_token


class _Redis:
    def __init__(self):
        self.kv = {}

    async def get(self, k):
        return self.kv.get(k)

    async def set(self, k, v, ex=None, nx=False):
        if nx and k in self.kv:
            return None
        self.kv[k] = v
        return True

    async def delete(self, *ks):
        for k in ks:
            self.kv.pop(k, None)


@pytest.fixture(autouse=True)
def _no_recheck(monkeypatch):
    """여기서는 잠금 키 규칙만 본다 — 권한 재검사(_recheck_access, DB 필요)는 test_audit1211_files.py·test_sec1213_wopi.py 가 본다."""
    async def _ok(*_a, **_k):
        return None
    monkeypatch.setattr(wr, "_recheck_access", _ok)


@pytest.fixture(autouse=True)
def redis(monkeypatch):
    r = _Redis()

    async def _get():
        return r
    monkeypatch.setattr(locks, "get_redis", _get)
    return r


PATH = "my/제목 없는 문서.docx"


def _tok(user, owner=None, perm="edit"):
    return create_wopi_token(user_id=user, user_name=user, virtual_path=PATH, permissions=perm, owner_id=owner)


async def _op(token, file_id, op, lock="", old=""):
    return await wr.wopi_lock_operations(file_id, None, access_token=token, x_wopi_override=op,
                                         x_wopi_lock=lock, x_wopi_old_lock=old, db=None)


async def test_same_name_documents_of_two_users_do_not_share_lock():
    a_fid, b_fid = wr._encode_file_id(PATH, "alice"), wr._encode_file_id(PATH, "bob")
    assert a_fid != b_fid
    r = await _op(_tok("alice"), a_fid, "LOCK", lock="L-alice")
    assert r.status_code == 200
    r = await _op(_tok("bob"), b_fid, "LOCK", lock="L-bob")   # 이전에는 409(동일 키)
    assert r.status_code == 200
    # 밥은 앨리스의 잠금 id 를 조회할 수도 해제할 수도 없음
    r = await _op(_tok("bob"), b_fid, "GET_LOCK")
    assert r.headers["X-WOPI-Lock"] == "L-bob"
    assert await locks.get_current_lock_id(locks.subject("alice", PATH)) == "L-alice"


async def test_token_cannot_be_used_on_other_owners_file_id():
    with pytest.raises(HTTPException) as e:
        await _op(_tok("bob"), wr._encode_file_id(PATH, "alice"), "UNLOCK", lock="x")
    assert e.value.status_code == 403


async def test_view_token_cannot_read_or_change_lock():
    fid = wr._encode_file_id(PATH, "alice")
    await _op(_tok("alice"), fid, "LOCK", lock="L-alice")
    viewer = _tok("guest-1", owner="alice", perm="view")
    r = await _op(viewer, fid, "GET_LOCK")
    assert r.headers["X-WOPI-Lock"] == ""
    for op in ("LOCK", "UNLOCK", "REFRESH_LOCK"):
        with pytest.raises(HTTPException) as e:
            await _op(viewer, fid, op, lock="L-evil", old="L-alice")
        assert e.value.status_code == 403
    assert await locks.get_current_lock_id(locks.subject("alice", PATH)) == "L-alice"


async def test_shared_editor_joins_owners_lock():
    fid = wr._encode_file_id(PATH, "alice")
    await _op(_tok("alice"), fid, "LOCK", lock="L-1")
    # 공유받은 편집자(토큰 owner=alice, 경로=소유자 기준)는 동일한 잠금을 조회한다
    r = await _op(_tok("carol", owner="alice"), fid, "GET_LOCK")
    assert r.headers["X-WOPI-Lock"] == "L-1"


def test_legacy_file_id_still_decodes():
    import base64
    legacy = base64.urlsafe_b64encode(PATH.encode()).decode().rstrip("=")
    assert wr._decode_file_id_parts(legacy) == (None, PATH)
    data = validate_wopi_token(_tok("alice"))
    assert wr._check_token_file(data, legacy) == PATH


async def test_revoked_editor_cannot_disclose_or_release_another_lock(redis, monkeypatch):
    """SEC-09 — 권한을 잃은 편집 토큰은 남의 잠금 ID 를 보거나 풀 수 없고, 자기 잠금만 정리할 수 있다."""
    import json

    async def deny(*args):
        raise HTTPException(403)

    async def compare_delete(script, n, key, uid, lock):
        data = json.loads(redis.kv[key])
        if (uid, lock) != (data["user_id"], data["lock_id"]):
            return 0
        await redis.delete(key)
        return 1

    fid = wr._encode_file_id(PATH, "alice")
    alice, bob = _tok("alice"), _tok("bob", owner="alice")
    assert (await _op(alice, fid, "LOCK", "L")).status_code == 200
    monkeypatch.setattr(wr, "_recheck_access", deny)
    monkeypatch.setattr(redis, "eval", compare_delete, raising=False)
    assert (await _op(bob, fid, "GET_LOCK")).headers["X-WOPI-Lock"] == ""
    with pytest.raises(HTTPException) as err:
        await _op(bob, fid, "UNLOCK", "L")
    assert err.value.status_code == 403 and redis.kv
    assert (await _op(alice, fid, "UNLOCK", "L")).status_code == 200
    assert not redis.kv
