"""외부 IdP 템플릿 — 공급자마다 정해진 값(발급자 주소 형식, scope, 클레임, 2단계 확인 방법)을 데이터로 관리한다.

관리자는 자리 값(테넌트·도메인 등)과 Client ID·Client Secret 만 입력하고 나머지는 템플릿이 채운다. '직접 수정'한 필드
(overrides)는 템플릿 값 대신 관리자의 값을 사용한다. 화면에 표시하는 설명은 프런트엔드 번역 파일(admin.idp.tpl.<id>)에 있다.

필드
  issuer     발급자 주소 형식. {자리}는 params 의 key 또는 client_id 로 채운다
  params     관리자가 입력하는 자리 값
  values     템플릿이 채우는 필드
  editable   템플릿이 기본값만 제공하고 관리자가 항상 수정할 수 있는 필드

2단계 확인 방법(mfa_method)
  amr   id_token 의 amr 에 mfa_amr 중 하나가 있으면 IdP 가 2단계 인증을 수행한 것으로 판정한다
  acr   id_token 의 acr 이 mfa_acr 중 하나이면 수행한 것으로 판정한다
  none  IdP 가 알려 주지 않는다. 워크스페이스의 2단계 인증을 항상 적용한다
"""

from __future__ import annotations

import re

# 자리 값은 주소에 그대로 들어가므로 호스트·경로의 구성 요소로 사용할 수 있는 문자만 허용한다
_LABEL = r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?"
HOST_RE = rf"{_LABEL}(?:\.{_LABEL})+(?::\d{{1,5}})?"
TENANT_RE = r"[A-Za-z0-9][A-Za-z0-9.-]{2,252}"
SEGMENT_RE = r"[A-Za-z0-9._-]{1,128}"
_CLIENT_ID_RE = re.compile(r"[A-Za-z0-9._~-]{1,256}")

CLAIM_FIELDS = ("subject_claim", "email_claim", "email_verified_claim", "name_claim", "username_claim", "groups_claim")
TEMPLATE_FIELDS = ("issuer", "scopes", "token_auth_method", *CLAIM_FIELDS, "mfa_method", "mfa_amr", "mfa_acr")

_BASE = {
    "scopes": "openid email profile",
    "token_auth_method": "client_secret_basic",
    "subject_claim": "sub",
    "email_claim": "email",
    "email_verified_claim": "email_verified",
    "name_claim": "name",
    "username_claim": "preferred_username",
    "groups_claim": "groups",
    "mfa_method": "amr",
    "mfa_amr": ["mfa"],
    "mfa_acr": [],
}


def _tpl(tid: str, name: str, issuer: str, params: tuple = (), editable: tuple = (), **values) -> dict:
    return {
        "id": tid, "name": name, "issuer": issuer,
        "params": [{"key": k, "placeholder": ph, "pattern": pat} for k, ph, pat in params],
        "values": {**_BASE, **values},
        "editable": list(editable),
    }


IDP_TEMPLATES: list[dict] = [
    # Google 은 amr·acr 과 그룹을 보내지 않는다
    _tpl("google", "Google Workspace", "https://accounts.google.com", username_claim="email", mfa_method="none", mfa_amr=[]),
    # Entra 는 email_verified 대신 선택적 클레임 xms_edov(도메인 소유가 확인된 이메일)를 보낸다. 고유 ID 는 sub 또는 oid 이다
    _tpl("entra", "Microsoft Entra ID", "https://login.microsoftonline.com/{tenant}/v2.0",
         (("tenant", "00000000-0000-0000-0000-000000000000", TENANT_RE),), ("subject_claim",),
         email_verified_claim="xms_edov"),
    _tpl("okta", "Okta", "https://{host}", (("host", "company.okta.com", HOST_RE),),
         scopes="openid email profile groups"),
    _tpl("duo", "Duo SSO", "https://{host}/oidc/{client_id}", (("host", "sso-xxxxxxxx.sso.duosecurity.com", HOST_RE),)),
    _tpl("keycloak", "Keycloak", "https://{host}/realms/{realm}",
         (("host", "sso.example.com", HOST_RE), ("realm", "company", SEGMENT_RE)), ("mfa_acr",),
         mfa_method="acr", mfa_amr=[], mfa_acr=["2"]),
    _tpl("oidc", "OpenID Connect", "", editable=TEMPLATE_FIELDS, mfa_amr=["mfa", "otp", "hwk"]),
]

_BY_ID = {t["id"]: t for t in IDP_TEMPLATES}
_PLACEHOLDER = re.compile(r"\{([a-z_]+)\}")


def get_template(tid: str | None) -> dict:
    """등록되지 않은 템플릿은 ValueError."""
    t = _BY_ID.get(tid or "")
    if t is None:
        raise ValueError("알 수 없는 템플릿입니다")
    return t


def clean_params(t: dict, params: dict | None) -> dict:
    """자리 값의 형식을 검사한다. 형식이 올바르지 않으면 ValueError."""
    out: dict[str, str] = {}
    for spec in t["params"]:
        v = str((params or {}).get(spec["key"]) or "").strip()
        if v and not re.fullmatch(spec["pattern"], v):
            raise ValueError(f"입력값의 형식이 올바르지 않습니다: {spec['key']}")
        if v:
            out[spec["key"]] = v
    return out


def render_issuer(t: dict, params: dict, client_id: str = "") -> str:
    """발급자 주소. 채우지 못한 자리가 있으면 빈 문자열."""
    vals = dict(params)
    if _CLIENT_ID_RE.fullmatch(client_id or ""):
        vals["client_id"] = client_id
    if any(not vals.get(k) for k in _PLACEHOLDER.findall(t["issuer"])):
        return ""
    return _PLACEHOLDER.sub(lambda m: vals[m.group(1)], t["issuer"])


def apply_template(rec: dict) -> None:
    """저장 직전의 레코드에 템플릿 값을 적용한다.

    템플릿이 관리하는 필드는 관리자가 보낸 값과 다르더라도 템플릿 값으로 맞춘다. overrides 의 필드는 관리자의 값을 유지하고,
    editable 의 필드는 값이 없을 때만 기본값으로 채운다.
    """
    t = get_template(rec.get("template"))
    rec["template_params"] = clean_params(t, rec.get("template_params"))
    rec["overrides"] = sorted({f for f in rec.get("overrides") or [] if f in TEMPLATE_FIELDS and f not in t["editable"]})
    for f in TEMPLATE_FIELDS:
        if f in rec["overrides"] or (f in t["editable"] and rec.get(f) not in (None, "", [])):
            continue
        rec[f] = render_issuer(t, rec["template_params"], rec.get("client_id") or "") if f == "issuer" else t["values"][f]
