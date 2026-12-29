"""Content-lock endpoints: set PIN, unlock (mint in-memory token), status."""

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin import audit
from app.auth.deps import get_current_user
from app.auth.password import verify_password
from app.auth.sessions import client_ip
from app.db.models import User
from app.db.session import get_db
from app.privacy import gate

router = APIRouter(prefix="/api/privacy", tags=["privacy"])

_MAX_FAILS = gate.WINDOW_FAILS
_LOCKED_DETAIL = "PIN을 여러 번 틀려 잠겼습니다. 24시간 뒤 다시 시도하거나 계정 비밀번호로 PIN을 다시 설정하십시오"


class SetPinRequest(BaseModel):
    account_password: str   # 본인 인증 — 게스트·어깨너머 관찰자가 금고 열쇠를 생성하지 못하도록 함
    new_pin: str


class UnlockRequest(BaseModel):
    pin: str
    # 누적 잠금 중일 때만 필요하다 — 계정 비밀번호를 포함하면 다시 시도할 수 있다
    account_password: str | None = None


@router.get("/status")
async def status(request: Request, user: User = Depends(get_current_user)):
    """has_pin: 금고 설정 여부 / unlocked: 본 요청의 해제 토큰 보유 여부."""
    return {
        "has_pin": await gate.has_pin(user.id),
        "unlocked": gate.is_unlocked(request, user),
        "locked": await gate.daily_fail_count(user.id) >= gate.DAILY_FAILS,
    }


async def _check_account_password(user: User, password: str | None) -> bool:
    """계정 비밀번호를 확인한다. 실패를 계정 기준으로 집계하며 한도를 초과하면 확인하지 않고 429 로 거부한다."""
    if wait := await gate.reserve_password_attempt(user.id):
        raise HTTPException(status_code=429, detail="계정 비밀번호를 여러 번 틀렸습니다. 잠시 후 다시 시도하십시오",
                            headers={"Retry-After": str(wait)})
    if not (password and user.password_hash and verify_password(password, user.password_hash)):
        return False
    await gate.clear_password_fails(user.id)
    return True


def _locked() -> HTTPException:
    return HTTPException(status_code=423, detail=_LOCKED_DETAIL, headers={"X-Privacy-Locked": "1"})


@router.post("/set-pin")
async def set_pin(body: SetPinRequest, user: User = Depends(get_current_user)):
    if not await _check_account_password(user, body.account_password):
        raise HTTPException(status_code=403, detail="계정 비밀번호가 올바르지 않습니다")
    pin = (body.new_pin or "").strip()
    if not (pin.isdigit() and gate.PIN_MIN <= len(pin) <= gate.PIN_MAX):
        raise HTTPException(status_code=400, detail=f"PIN은 숫자 {gate.PIN_MIN}~{gate.PIN_MAX}자리여야 합니다")
    await gate.set_pin(user.id, pin)
    return {"ok": True}


@router.post("/unlock")
async def unlock(body: UnlockRequest, request: Request, user: User = Depends(get_current_user),
                 db: AsyncSession = Depends(get_db)):
    if not await gate.has_pin(user.id):
        raise HTTPException(status_code=400, detail="PIN이 설정되지 않았습니다")
    ip = client_ip(request) or None
    if await gate.reserve_attempt(user.id) > _MAX_FAILS:
        raise HTTPException(status_code=429, detail="시도 횟수 초과 — 잠시 후 다시 시도하십시오",
                            headers={"Retry-After": str(gate.WINDOW_SECONDS)})
    if await gate.daily_fail_count(user.id) >= gate.DAILY_FAILS:
        if not body.account_password:
            raise _locked()
        if not await _check_account_password(user, body.account_password):
            await gate.register_fail(user.id)
            await audit.log_action(db, user.id, "privacy.unlock_fail", "user", user.id,
                                   {"reason": "account_password"}, ip)
            raise _locked()
    if not await gate.verify_pin(user.id, (body.pin or "").strip()):
        total = await gate.register_fail(user.id)
        window = await gate.fail_count(user.id)
        await audit.log_action(db, user.id, "privacy.unlock_fail", "user", user.id,
                               {"reason": "pin", "daily_failures": total}, ip)
        if total >= gate.DAILY_FAILS:
            raise _locked()
        left = max(0, min(_MAX_FAILS - window, gate.DAILY_FAILS - total))
        raise HTTPException(status_code=403, detail=f"PIN이 올바르지 않습니다 (남은 시도 {left})")
    await gate.clear_fails(user.id)
    return {"token": gate.make_unlock_token(user.id)}
