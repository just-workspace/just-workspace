"""SAML 인증 등급(AuthnContextClassRef)의 결정과 RequestedAuthnContext 의 판정.

기본값은 세션의 2단계 인증 여부와 관계없이 PasswordProtectedTransport 이다(이전 버전과 같다). 2단계 인증을 거친 세션을 2단계 등급으로
발급하려면 관리 화면의 설정(sso.saml.mfa_authn_context)을 켜거나 SP 에 mfa_authn_context 를 지정한다.

SP 가 등급을 요구하면(SAML Core 3.3.2.2.1, Comparison exact·minimum·better·maximum) 다음과 같이 처리한다.
  충족         요구를 만족하는 등급으로 발급한다
  2단계 부족   재인증 화면을 거친 후 다시 판정하고, 여전히 부족하면 NoAuthnContext 로 응답한다
  알 수 없음   기본값으로 발급한다. SP 에 strict_authn_context 가 있으면 NoAuthnContext 로 응답한다
.env 에만 등록되어 있고 위의 설정이 없는 SP 의 요구는 이전 버전과 같이 처리하지 않는다(saml_router._decide).
"""

from __future__ import annotations

from dataclasses import dataclass

UNSPECIFIED = "urn:oasis:names:tc:SAML:2.0:ac:classes:unspecified"
PPT = "urn:oasis:names:tc:SAML:2.0:ac:classes:PasswordProtectedTransport"
REFEDS_MFA = "https://refeds.org/profile/mfa"

# 등급의 순서 — 0 지정 안 함, 1 비밀번호, 2 2단계 인증
LEVELS = {
    UNSPECIFIED: 0,
    "urn:oasis:names:tc:SAML:2.0:ac:classes:Password": 1,
    PPT: 1,
    REFEDS_MFA: 2,
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorContract": 2,
    "urn:oasis:names:tc:SAML:2.0:ac:classes:MobileTwoFactorUnregistered": 2,
    "http://schemas.microsoft.com/claims/multipleauthn": 2,
}
COMPARISONS = ("exact", "minimum", "better", "maximum")


@dataclass(frozen=True)
class Decision:
    outcome: str            # ok | stepup | fail
    class_ref: str = PPT


def requested_from_message(msg) -> dict | None:
    """AuthnRequest 의 RequestedAuthnContext → {"cmp", "refs"}. 없으면 None."""
    rac = getattr(msg, "requested_authn_context", None)
    refs = [t for t in ((getattr(r, "text", None) or "").strip() for r in getattr(rac, "authn_context_class_ref", None) or []) if t]
    if not refs:
        return None
    cmp_ = (getattr(rac, "comparison", None) or "exact").strip().lower()
    return {"cmp": cmp_ if cmp_ in COMPARISONS else "exact", "refs": refs[:20]}


def decide(requested: dict | None, sp, *, mfa: bool, mfa_grade: bool) -> Decision:
    """mfa 는 세션이 2단계 인증을 거쳤는지 여부, mfa_grade 는 관리 화면의 설정이다."""
    custom = sp.mfa_authn_context or None
    # SP 에 지정한 값은 목록에 없더라도 2단계 등급으로 처리한다
    levels = {**LEVELS, **({custom: 2} if custom else {})}
    mfa_class = custom or REFEDS_MFA
    issue_mfa = mfa and (mfa_grade or bool(custom))
    base = Decision("ok", mfa_class if issue_mfa else PPT)
    if not requested:
        return base
    known = [r for r in requested["refs"] if r in levels]
    if not known:
        return Decision("fail") if sp.strict_authn_context else base

    session = 2 if mfa else 1
    want_mfa = [r for r in known if levels[r] == 2]
    if requested["cmp"] == "exact":
        # 요청에 나열된 순서대로 충족하는 첫 등급
        hit = next((r for r in known if levels[r] <= session), None)
        if hit:
            return Decision("ok", hit)
        return Decision("stepup")
    lowest, highest = min(levels[r] for r in known), max(levels[r] for r in known)
    if requested["cmp"] == "maximum":
        if highest == 2:
            return Decision("ok", (want_mfa[0] if issue_mfa else PPT))
        return Decision("ok", PPT if highest == 1 else UNSPECIFIED)
    need = lowest + 1 if requested["cmp"] == "better" else lowest
    if need > 2:
        return Decision("fail")
    if need == 2:
        return Decision("ok", want_mfa[0] if want_mfa else mfa_class) if mfa else Decision("stepup")
    return base
