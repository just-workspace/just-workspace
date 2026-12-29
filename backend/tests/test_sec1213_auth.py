"""보안 감사 1213 — 인증 경로 회귀.

- SEC-04: 메일(IMAP·SMTP)·LDAP 의 비밀번호+OTP 경로와 2단계 설정 변경(끄기·복구 코드 재발급)이 웹 로그인과
  같은 계정 단위 2단계 실패 예산을 쓴다(OTP 분산 대입 차단).
- SEC-14: 개별 폐기한 세션이 늦게 도착한 갱신(touch_session)으로 되살아나지 않는다.

코어 tests/test_audit_mailauth.py·test_audit1211_lifecycle_ws.py 의 해당 시험을 배포판 구조에 맞춰 옮겼다.
"""

import json

import pyotp
import pytest
from fastapi import HTTPException

from app.auth import internal_router, security_policy, two_factor
from app.auth import router as auth_router
from app.auth import sessions as sess_mod
from app.auth.password import hash_password
from app.auth.schemas import TwoFactorDisableRequest
from app.db.models import User
from tests.test_settings_security_p8 import _request, db, redis  # noqa: F401 (픽스처 재사용)

PW = "Correct-horse-1"


async def _mail(db, email, password):
    r = await internal_router.mail_auth(_request("/api/internal/mail-auth"), email=email, password=password,
                                        x_internal_key="k", db=db)
    return r.status_code, r.body


async def _ldap(db, username, password):
    return await internal_router.verify_credentials(
        _request("/api/internal/verify-credentials"),
        internal_router.VerifyRequest(username=username, password=password), x_internal_key="k", db=db)


@pytest.fixture()
async def otp_user(db, monkeypatch):
    monkeypatch.setattr(internal_router.settings, "internal_api_key", "k")
    monkeypatch.setattr(pyotp.TOTP, "verify", lambda self, value, **kw: value == "123456")
    user = await db.get(User, "alice")
    user.password_hash = hash_password(PW)
    user.totp_secret = pyotp.random_base32()
    await db.commit()
    return user


async def test_mail_and_ldap_share_web_otp_budget(db, redis, otp_user):
    user = otp_user
    assert await _mail(db, user.email, PW + "000000") == (403, b"DENY")
    assert (await _ldap(db, user.username, PW + "123456")).ok
    # 성공하면 실패 횟수가 지워진다
    assert await security_policy.check_2fa_lock(user.id) == 0
    assert "2fa:fail:alice" not in redis.kv
    for i in range(security_policy.TWO_FA_MAX_FAILS):
        if i % 2:
            assert (await _ldap(db, user.username, PW + "000000")).reason == "totp_invalid"
        else:
            assert await _mail(db, user.email, PW + "000000") == (403, b"DENY")
    assert await security_policy.check_2fa_lock(user.id)
    # 잠금 중에는 올바른 OTP 도 거부된다(메일·LDAP 공통)
    assert await _mail(db, user.email, PW + "123456") == (429, b"TEMP")
    assert (await _ldap(db, user.username, PW + "123456")).reason == "locked"


@pytest.mark.parametrize("disable", [True, False])
async def test_mfa_settings_share_account_lock(db, redis, otp_user, disable):
    user = otp_user

    async def action(code):
        if disable:
            return await auth_router.disable_2fa(_request(), TwoFactorDisableRequest(code=code), user=user, db=db)
        return await two_factor.regenerate_recovery_codes(_request(), two_factor.CodeBody(code=code), user=user, db=db)

    for _ in range(security_policy.TWO_FA_MAX_FAILS):
        with pytest.raises(HTTPException) as err:
            await action("000000")
        assert err.value.status_code == 400
    with pytest.raises(HTTPException) as err:
        await action("123456")
    assert err.value.status_code == 429
    await security_policy.clear_2fa_failures(user.id)
    await security_policy.record_2fa_failure(user.id)
    await action("123456")
    assert await security_policy.check_2fa_lock(user.id) == 0
    assert "2fa:fail:alice" not in redis.kv


async def test_revoked_session_is_not_recreated_by_late_touch(redis, monkeypatch):
    from app.auth import backchannel

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(backchannel, "on_session_revoked", _noop)
    redis.kv["sess:s8"] = json.dumps({"user_id": "u8"})
    await sess_mod.revoke_session("s8")
    assert 0 < redis.ttls["revoked:s8"] <= 120
    # 폐기 직전 읽은 레코드로 늦게 도착한 기록(구버전 워커 등)이 있어도 세션으로 인정하지 않는다
    stale = {"user_id": "u8", "ip": "", "last_seen": 0}
    await redis.setex("sess:s8", 5, json.dumps(stale))
    assert await sess_mod.get_session("s8") is None
    await sess_mod.touch_session("s8", dict(stale), "localhost")
    assert redis.ttls["sess:s8"] == 5


async def test_touch_does_not_recreate_deleted_session(redis):
    sid = await sess_mod.create_session("u1", "", "", "ua", ttl=3600)
    rec = await sess_mod.get_session(sid)
    rec["last_seen"] = 0
    await redis.delete("sess:" + sid)
    await sess_mod.touch_session(sid, rec, "localhost")
    assert await sess_mod.get_session(sid) is None
    assert "sess:" + sid not in redis.kv
