"""외부 IdP(OpenID Connect) 로그인 — 등록 정보, id_token 검증, 계정의 결정.

등록 정보는 SystemSetting auth.idp.providers 에 JSON 배열로 저장한다. Client Secret 은 암호화하여 저장하고 응답·로그에 포함하지
않는다. 등록된 IdP 가 없으면 로그인의 동작은 이전과 같다.

  id · name · enabled      식별자(콜백 주소에 포함), 로그인 버튼의 이름, 사용 여부
  template · template_params · overrides     app/auth/idp_templates.py
  issuer · client_id · client_secret_enc · scopes · token_auth_method · *_claim
  jit                      첫 로그인 시 계정을 생성한다
  jit_mailbox              생성한 계정의 이메일이 <사용자명>@<DOMAIN> 이면 그 주소의 내장 사서함을 부여한다
  link_by_email            확인된 이메일이 같은 디렉터리(LDAP 등) 계정에 연결한다
  trust_email              email_verified 가 없거나 false 여도 이 IdP 의 이메일을 확인된 것으로 처리한다
  allowed_domains          이 도메인의 확인된 이메일만 허용한다(비우면 제한 없음)
  group_map                {IdP 의 그룹 값: 워크스페이스 그룹 id}. 여기에 있는 그룹만 추가·제거한다
  block_local_password     이 IdP 에 연결된 사용자의 로컬 비밀번호 인증을 차단한다(비상 계정 제외)
  trust_mfa · mfa_method · mfa_amr · mfa_acr   IdP 의 2단계 인증을 워크스페이스의 2단계로 인정한다
스위치는 모두 기본 꺼짐이다.

계정의 결정(resolve_user)
  1. (IdP, 고유 ID)로 저장된 연결이 있으면 그 계정
  2. link_by_email — 확인된 이메일과 주소가 같은 계정. 단 로컬 계정과 관리자 계정은 연결하지 않는다. 로컬 계정의 이메일은
     가입할 때 사용자명으로 만든 주소이며 본인이 그 주소를 소유한다는 확인이 아니다. 허용하면 이름을 먼저 가입한 사람과 IdP 의
     사용자가 한 계정을 공유한다. 이 경우 본인이 로그인한 후 설정 › 보안에서 직접 연결한다
  3. jit — 새 계정. 확인되지 않은 이메일은 저장하지 않는다(저장하면 다른 IdP 의 이메일 연결과 OIDC email_verified 의 근거가 된다)
이메일이나 사용자명이 같다는 이유만으로 기존 계정을 넘기지 않는다.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import re
import secrets
import time
from urllib.parse import urlencode, urlparse

import httpx
import jwt
from sqlalchemy import delete, func, select

from app.auth import idp_templates
from app.config import get_settings
from app.db.models import ExternalIdentity, User
from app.mail.crypto import decrypt_password, encrypt_password
from app.setup import config_store

logger = logging.getLogger(__name__)

KEY = "auth.idp.providers"
LOCAL_LOGIN_KEY = "auth.local_login_disabled"
STATE_TTL = 600
_STATE = "idp:state:"
_ONCE = "idp:once:"
DOC_TTL = 3600
ALLOWED_ALGS = ("RS256", "RS384", "RS512", "PS256", "PS384", "PS512", "ES256", "ES384", "ES512", "EdDSA")
MFA_METHODS = ("amr", "acr", "none")
FLAGS = ("jit", "jit_mailbox", "link_by_email", "trust_email", "block_local_password", "trust_mfa")
SUBJECT_MAX = 255

_ID_RE = re.compile(r"[a-z0-9][a-z0-9-]{0,31}")
_CLAIM_RE = re.compile(r"[A-Za-z0-9_:./-]{1,100}")
_DOMAIN_RE = re.compile(r"(?=.{1,253}$)[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+")
_LOOPBACK = ("localhost", "127.0.0.1")


class IdpError(Exception):
    """IdP 와의 통신·검증 실패. reason 은 화면에 전달하는 코드이다."""

    def __init__(self, reason: str, message: str = ""):
        super().__init__(message or reason)
        self.reason = reason


class LinksAffected(ValueError):
    """발급자나 고유 ID 클레임이 바뀌어 기존 연결이 다른 사람을 가리킬 수 있다. 유지 또는 해제를 관리자가 결정한다."""

    def __init__(self, count: int):
        super().__init__(f"발급자 또는 고유 ID 클레임을 변경하면 연결된 계정 {count}개에 영향이 있습니다")
        self.count = count


# ── 등록 정보 ───────────────────────────────────────────


async def _raw(db) -> list[dict]:
    try:
        items = json.loads(await config_store.get(db, KEY) or "[]")
    except ValueError:
        logger.error("[idp] %s 의 값을 읽을 수 없습니다", KEY)
        return []
    return [i for i in items if isinstance(i, dict) and i.get("id")]


def _normalize(rec: dict) -> dict:
    out = {
        "id": rec["id"],
        "name": rec.get("name") or rec["id"],
        "enabled": bool(rec.get("enabled")),
        "client_id": rec.get("client_id") or "",
        "template": rec.get("template") or "oidc",
        "template_params": dict(rec.get("template_params") or {}),
        "overrides": list(rec.get("overrides") or []),
        "allowed_domains": list(rec.get("allowed_domains") or []),
        "group_map": dict(rec.get("group_map") or {}),
        "has_client_secret": bool(rec.get("client_secret_enc")),
        **{f: bool(rec.get(f)) for f in FLAGS},
    }
    defaults = {"issuer": "", **idp_templates.get_template("oidc")["values"]}
    for f in idp_templates.TEMPLATE_FIELDS:
        v = rec.get(f)
        out[f] = defaults[f] if v is None else v
    return out


async def list_providers(db, *, with_secret: bool = False) -> list[dict]:
    out = []
    for rec in await _raw(db):
        p = _normalize(rec)
        if with_secret:
            try:
                p["client_secret"] = decrypt_password(rec.get("client_secret_enc") or "")
            except Exception:  # noqa: BLE001 — SECRET_KEY 가 변경되었다
                p["client_secret"] = ""
        out.append(p)
    return out


async def get_provider(db, pid: str, *, with_secret: bool = False) -> dict | None:
    return next((p for p in await list_providers(db, with_secret=with_secret) if p["id"] == pid), None)


def redirect_uri(pid: str) -> str:
    return f"{get_settings().app_url.rstrip('/')}/api/auth/idp/{pid}/callback"


def public_provider(p: dict) -> dict:
    return {**{k: v for k, v in p.items() if k != "client_secret"}, "redirect_uri": redirect_uri(p["id"])}


def check_issuer(v: str) -> str:
    v = (v or "").strip()
    u = urlparse(v)
    if u.scheme != "https" and not (u.scheme == "http" and u.hostname in _LOOPBACK):
        raise ValueError("발급자 주소는 https 여야 합니다")
    if not u.hostname or u.query or u.fragment or u.username:
        raise ValueError("발급자 주소의 형식이 올바르지 않습니다")
    return v


async def link_count(db, pid: str) -> int:
    return (await db.execute(
        select(func.count()).select_from(ExternalIdentity).where(ExternalIdentity.provider_id == pid))).scalar() or 0


async def _clean_group_map(db, value: dict) -> dict:
    """{IdP 의 그룹 값: 워크스페이스 그룹 id}. 그룹 이름은 변경·재사용될 수 있으므로 id 로 저장한다."""
    from app.groups.models import Group

    ids = set((await db.execute(select(Group.id))).scalars().all())
    out = {str(k).strip(): str(v).strip() for k, v in value.items() if str(k).strip() and str(v).strip()}
    if any(v not in ids for v in out.values()):
        raise ValueError("그룹 매핑에 존재하지 않는 그룹이 있습니다")
    return dict(list(out.items())[:200])


def _clean_domains(value: list) -> list[str]:
    out = [d for d in (str(x).strip().lower().lstrip("@") for x in value) if d]
    bad = next((d for d in out if not _DOMAIN_RE.fullmatch(d)), None)
    if bad:
        raise ValueError(f"허용 도메인의 형식이 올바르지 않습니다: {bad[:60]}")
    return list(dict.fromkeys(out))[:50]


async def save_provider(db, body: dict, *, create: bool) -> list[str]:
    """추가하거나 수정하고 변경한 필드의 이름을 반환한다. 커밋은 호출자가 수행한다.

    연결된 계정이 있는 상태에서 발급자나 고유 ID 클레임이 바뀌면 body["links"]("keep"·"reset")가 있어야 저장한다. 그대로 두면 새
    IdP 에서 같은 고유 ID 를 가진 다른 사람이 기존 계정으로 로그인한다.
    """
    pid = str(body.get("id") or "").strip().lower()
    if not _ID_RE.fullmatch(pid):
        raise ValueError("식별자는 영소문자·숫자·하이픈 32자 이내입니다")
    items = await _raw(db)
    cur = next((i for i in items if i["id"] == pid), None)
    if create and cur is not None:
        raise ValueError("같은 식별자의 IdP 가 이미 있습니다")
    if not create and cur is None:
        raise LookupError("등록된 IdP 가 없습니다")
    if cur is None:
        cur = {"id": pid, "enabled": False}
        items.append(cur)
    before = dict(cur)

    for k in ("name", "client_id", "scopes", "issuer", "template"):
        if body.get(k) is not None:
            cur[k] = str(body[k]).strip()[:500]
    for k in idp_templates.CLAIM_FIELDS:
        if body.get(k) is not None:
            cur[k] = str(body[k]).strip()
            if not _CLAIM_RE.fullmatch(cur[k]):
                raise ValueError(f"클레임 이름의 형식이 올바르지 않습니다: {k}")
    for k, allowed in (("mfa_method", MFA_METHODS), ("token_auth_method", ("client_secret_basic", "client_secret_post"))):
        if body.get(k) is not None:
            if body[k] not in allowed:
                raise ValueError(f"{k} 는 {'·'.join(allowed)} 중 하나여야 합니다")
            cur[k] = body[k]
    for k in ("mfa_amr", "mfa_acr"):
        if body.get(k) is not None:
            cur[k] = [s for s in (str(x).strip() for x in body[k]) if s][:10]
    for k in ("enabled", *FLAGS):
        if body.get(k) is not None:
            cur[k] = bool(body[k])
    for k in ("template_params", "overrides"):
        if body.get(k) is not None:
            cur[k] = body[k]
    if body.get("allowed_domains") is not None:
        cur["allowed_domains"] = _clean_domains(body["allowed_domains"])
    if body.get("group_map") is not None:
        cur["group_map"] = await _clean_group_map(db, body["group_map"])
    if str(body.get("client_secret") or "").strip():
        cur["client_secret_enc"] = encrypt_password(str(body["client_secret"]).strip())

    if not cur.get("template"):
        cur["template"] = "oidc"
    idp_templates.apply_template(cur)
    cur["name"] = (cur.get("name") or idp_templates.get_template(cur["template"])["name"])[:60]
    if cur.get("issuer"):
        cur["issuer"] = check_issuer(cur["issuer"])
    if "openid" not in cur["scopes"].split():
        raise ValueError("scope 에 openid 가 있어야 합니다")
    if cur["mfa_method"] == "none" and cur.get("trust_mfa"):
        raise ValueError("이 IdP 는 2단계 인증의 수행 여부를 알려 주지 않으므로 인정할 수 없습니다")
    if cur.get("enabled") and not (cur.get("issuer") and cur.get("client_id") and cur.get("client_secret_enc")):
        raise ValueError("발급자 주소, Client ID, Client Secret 을 모두 입력해야 켤 수 있습니다")

    changed = sorted(k for k in {*before, *cur} if before.get(k) != cur.get(k))
    if any(before.get(k) and before[k] != cur.get(k) for k in ("issuer", "subject_claim")) and (n := await link_count(db, pid)):
        if body.get("links") == "reset":
            await db.execute(delete(ExternalIdentity).where(ExternalIdentity.provider_id == pid))
            changed.append("links_reset")
        elif body.get("links") != "keep":
            raise LinksAffected(n)
    await config_store.set(db, KEY, json.dumps(items, ensure_ascii=False))
    return ["client_secret" if k == "client_secret_enc" else k for k in changed]


async def delete_provider(db, pid: str) -> int | None:
    """등록 정보와 연결을 함께 삭제하고 해제한 연결의 수를 반환한다. 없으면 None.

    연결을 남겨 두면 같은 식별자로 다른 IdP 를 등록했을 때 고유 ID 가 같은 다른 사람이 기존 계정으로 로그인한다.
    """
    items = await _raw(db)
    keep = [i for i in items if i["id"] != pid]
    if len(keep) == len(items):
        return None
    n = await link_count(db, pid)
    await db.execute(delete(ExternalIdentity).where(ExternalIdentity.provider_id == pid))
    await config_store.set(db, KEY, json.dumps(keep, ensure_ascii=False))
    return n


async def allow_local_password(db) -> int:
    """비밀번호 로그인의 차단을 모두 해제하고 변경한 IdP 의 수를 반환한다(서버 구제 명령용)."""
    items = await _raw(db)
    n = sum(1 for i in items if i.get("block_local_password"))
    for i in items:
        i["block_local_password"] = False
    if n:
        await config_store.set(db, KEY, json.dumps(items, ensure_ascii=False))
    await config_store.set(db, LOCAL_LOGIN_KEY, "false")
    return n


async def disable_all(db) -> list[str]:
    """모든 IdP 를 끄고 비밀번호 로그인의 차단도 해제한다(서버 구제 명령용). 반환값: 끈 IdP 의 이름."""
    items = await _raw(db)
    names = [i.get("name") or i["id"] for i in items if i.get("enabled")]
    for i in items:
        i["enabled"] = False
    if names:
        await config_store.set(db, KEY, json.dumps(items, ensure_ascii=False))
        await db.flush()
    await allow_local_password(db)
    return names


# ── discovery·JWKS·id_token ─────────────────────────────

_doc_cache: dict[str, tuple[float, dict]] = {}


async def _http_get_json(url: str) -> dict:
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False) as c:
            r = await c.get(url, headers={"Accept": "application/json"})
        data = r.json() if r.status_code == 200 else None
    except (httpx.HTTPError, httpx.InvalidURL) as e:
        raise IdpError("discovery", f"IdP 에 연결하지 못했습니다({type(e).__name__})") from e
    except ValueError as e:
        raise IdpError("discovery", "IdP 의 응답이 JSON 이 아닙니다") from e
    if not isinstance(data, dict):
        raise IdpError("discovery", f"IdP 의 응답이 올바르지 않습니다({urlparse(url).path}, HTTP {r.status_code})")
    return data


async def _document(url: str, refresh: bool) -> dict:
    hit = _doc_cache.get(url)
    if hit and not refresh and time.monotonic() - hit[0] < DOC_TTL:
        return hit[1]
    doc = await _http_get_json(url)
    _doc_cache[url] = (time.monotonic(), doc)
    return doc


def _usable_url(v) -> bool:
    u = urlparse(str(v or ""))
    return bool(u.hostname) and (u.scheme == "https" or (u.scheme == "http" and u.hostname in _LOOPBACK))


async def discovery(issuer: str, *, refresh: bool = False) -> dict:
    url = f"{issuer.rstrip('/')}/.well-known/openid-configuration"
    doc = await _document(url, refresh)
    # OIDC Discovery 4.3 — 문서의 issuer 는 요청한 발급자와 같아야 한다(믹스업 방지). 끝의 "/" 차이만 허용한다
    if str(doc.get("issuer") or "").rstrip("/") != issuer.rstrip("/"):
        _doc_cache.pop(url, None)
        raise IdpError("issuer_mismatch", "discovery 문서의 issuer 가 입력값과 다릅니다")
    for k in ("authorization_endpoint", "token_endpoint", "jwks_uri"):
        if not _usable_url(doc.get(k)):
            _doc_cache.pop(url, None)
            raise IdpError("discovery", f"discovery 문서의 {k} 를 사용할 수 없습니다")
    return doc


async def signing_keys(doc: dict, *, refresh: bool = False) -> list[dict]:
    keys = (await _document(doc["jwks_uri"], refresh)).get("keys")
    if not isinstance(keys, list):
        raise IdpError("discovery", "JWKS 의 형식이 올바르지 않습니다")
    return [k for k in keys if isinstance(k, dict) and k.get("use", "sig") == "sig"]


async def inspect_issuer(issuer: str) -> dict:
    """관리 화면의 발급자 확인."""
    doc = await discovery(check_issuer(issuer), refresh=True)
    return {
        "issuer": doc["issuer"],
        "signing_keys": len(await signing_keys(doc, refresh=True)),
        "pkce_s256": "S256" in (doc.get("code_challenge_methods_supported") or []),
    }


async def verify_id_token(p: dict, token: str, nonce: str) -> dict:
    """서명, iss, aud, azp, exp, nonce 를 검증하고 클레임을 반환한다. 실패는 IdpError("id_token")."""
    doc = await discovery(p["issuer"])
    try:
        header = jwt.get_unverified_header(token)
    except jwt.PyJWTError as e:
        raise IdpError("id_token", "id_token 의 형식이 올바르지 않습니다") from e
    alg, kid = header.get("alg"), header.get("kid")
    if alg not in ALLOWED_ALGS:
        # none 과 HS* 는 공개키로 검증할 수 없으므로 거부한다
        raise IdpError("id_token", f"허용하지 않는 서명 알고리즘입니다({alg})")

    def pick(keys: list[dict]) -> dict | None:
        return next((k for k in keys if not kid or k.get("kid") == kid), None)

    # IdP 가 키를 교체한 직후이면 캐시에 없으므로 한 번 다시 조회한다
    key = pick(await signing_keys(doc)) or pick(await signing_keys(doc, refresh=True))
    if key is None:
        raise IdpError("id_token", "서명 키를 찾지 못했습니다")
    try:
        claims = jwt.decode(
            token, jwt.PyJWK(key, algorithm=alg).key, algorithms=[alg], audience=p["client_id"], issuer=doc["issuer"],
            leeway=60, options={"require": ["exp", "iat", "iss", "aud", "sub"]},
        )
    except (jwt.PyJWTError, ValueError, TypeError) as e:
        raise IdpError("id_token", f"id_token 검증 실패({type(e).__name__})") from e
    aud = claims["aud"]
    if ((isinstance(aud, list) and len(aud) > 1) or "azp" in claims) and claims.get("azp") != p["client_id"]:
        raise IdpError("id_token", "azp 가 Client ID 와 다릅니다")
    if not nonce or not secrets.compare_digest(str(claims.get("nonce") or "").encode(), nonce.encode()):
        raise IdpError("id_token", "nonce 가 일치하지 않습니다")
    return claims


# ── 인가 요청과 코드 교환 ───────────────────────────────


async def _redis():
    from app.chat.redis_client import get_redis

    return await get_redis()


async def start(p: dict, payload: dict, *, reauth: bool = False) -> tuple[str, str]:
    """(IdP 의 인가 주소, state). payload 는 콜백에서 그대로 받는다."""
    doc = await discovery(p["issuer"])
    state, nonce, verifier = (secrets.token_urlsafe(32) for _ in range(3))
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    data = {**payload, "provider": p["id"], "nonce": nonce, "verifier": verifier, "started": int(time.time()), "reauth": reauth}
    await (await _redis()).set(_STATE + state, json.dumps(data), ex=STATE_TTL)
    q = {
        "response_type": "code", "client_id": p["client_id"], "redirect_uri": redirect_uri(p["id"]), "scope": p["scopes"],
        "state": state, "nonce": nonce, "code_challenge": challenge, "code_challenge_method": "S256",
    }
    if reauth:
        # IdP 의 기존 세션을 사용하지 않고 다시 인증하게 한다. 실제로 인증했는지는 auth_time 으로 확인한다(reauthenticated)
        q.update(prompt="login", max_age="0")
    url = doc["authorization_endpoint"]
    return f"{url}{'&' if '?' in url else '?'}{urlencode(q)}", state


def reauthenticated(data: dict, claims: dict) -> bool:
    """재인증 요청에 대해 IdP 가 실제로 다시 인증했는지 여부. 서버 간 시각 차이를 30초까지 허용한다."""
    try:
        return int(claims.get("auth_time") or 0) >= int(data["started"]) - 30
    except (TypeError, ValueError):
        return False


async def pop_state(state: str) -> dict | None:
    if not state or len(state) > 128:
        return None
    raw = await (await _redis()).getdel(_STATE + state)
    return json.loads(raw) if raw else None


async def exchange(p: dict, code: str, verifier: str) -> str:
    """인가 코드를 교환하여 id_token 을 반환한다."""
    if not p.get("client_secret"):
        raise IdpError("config", "저장된 Client Secret 을 복호화할 수 없습니다(SECRET_KEY 변경). 다시 입력하십시오")
    doc = await discovery(p["issuer"])
    form = {"grant_type": "authorization_code", "code": code, "redirect_uri": redirect_uri(p["id"]), "code_verifier": verifier}
    auth = None
    if p["token_auth_method"] == "client_secret_post":
        form.update(client_id=p["client_id"], client_secret=p["client_secret"])
    else:
        auth = (p["client_id"], p["client_secret"])
    try:
        async with httpx.AsyncClient(timeout=15, follow_redirects=False) as c:
            r = await c.post(doc["token_endpoint"], data=form, auth=auth, headers={"Accept": "application/json"})
    except httpx.HTTPError as e:
        raise IdpError("token", "토큰 엔드포인트에 연결하지 못했습니다") from e
    try:
        body = r.json()
    except ValueError:
        body = None
    if r.status_code != 200 or not isinstance(body, dict):
        err = str(body.get("error") or "")[:64] if isinstance(body, dict) else ""
        raise IdpError("token", f"인가 코드를 교환하지 못했습니다(HTTP {r.status_code}{' ' + err if err else ''})")
    if not isinstance(body.get("id_token"), str):
        raise IdpError("token", "응답에 id_token 이 없습니다")
    return body["id_token"]


# ── 클레임의 해석 ───────────────────────────────────────


def _text(v) -> str:
    return str(v).strip() if isinstance(v, (str, int)) and not isinstance(v, bool) else ""


def summarize(p: dict, claims: dict) -> dict:
    """등록 정보의 클레임 이름에 따라 읽은 값. email_ok 는 이메일을 확인된 것으로 처리할 수 있는지 여부이다."""
    email = _text(claims.get(p["email_claim"]))
    email = email if email.count("@") == 1 and len(email) <= 255 else ""
    verified = claims.get(p["email_verified_claim"])
    verified = verified is True or _text(verified).lower() in ("true", "1")
    groups = claims.get(p["groups_claim"])
    sub = _text(claims.get(p["subject_claim"]))
    return {
        # 지정한 클레임이 없을 때 sub 로 대체하지 않는다 — 다른 사람과 섞일 수 있다
        "sub": sub if len(sub) <= SUBJECT_MAX else "",
        "email": email,
        "email_verified": verified,
        "email_ok": bool(email) and (verified or p["trust_email"]),
        "name": _text(claims.get(p["name_claim"]))[:255],
        "username": _text(claims.get(p["username_claim"])),
        "amr": [str(a)[:64] for a in claims["amr"]][:20] if isinstance(claims.get("amr"), list) else [],
        "acr": _text(claims.get("acr"))[:256],
        "groups": [str(g) for g in ([groups] if isinstance(groups, str) else groups if isinstance(groups, list) else [])][:500],
    }


def domain_check(p: dict, s: dict) -> str:
    """허용 도메인의 판정 — ok | email_unverified(확인되지 않은 이메일이라 판정할 수 없음) | domain(허용 목록에 없음)."""
    if not p["allowed_domains"]:
        return "ok"
    if s["email"] and not s["email_ok"]:
        return "email_unverified"
    return "ok" if s["email"].rpartition("@")[2].lower() in p["allowed_domains"] else "domain"


def mfa_evidence(p: dict, s: dict) -> bool:
    """IdP 가 이번 로그인에서 2단계 인증을 수행했다고 알렸는지 여부(인정 여부와 무관)."""
    if p["mfa_method"] == "amr":
        return bool({a.lower() for a in s["amr"]} & {a.lower() for a in p["mfa_amr"]})
    return p["mfa_method"] == "acr" and s["acr"] in p["mfa_acr"]


_KNOWN_AMR = frozenset({"pwd", "otp", "swk", "hwk", "sms", "tel", "pop", "fpt", "face", "pin"})


def session_amr(p: dict, s: dict) -> list[str]:
    """이 로그인의 amr. fed 는 외부 IdP 를 거쳤다는 표식이며, mfa 는 관리자가 IdP 의 2단계를 인정한 경우에만 포함한다."""
    out = ["fed", *(a for a in dict.fromkeys(s["amr"]) if a in _KNOWN_AMR)]
    return [*out, "mfa"] if p["trust_mfa"] and mfa_evidence(p, s) else out


# ── 계정의 결정 ─────────────────────────────────────────


class Refused(Exception):
    """이 IdP 계정으로 로그인할 수 없다.

    no_subject · domain · email_unverified · no_account(연결된 계정이 없고 자동 생성이 꺼짐)
    · account_exists(같은 이메일의 계정이 있으나 자동으로 연결하지 않음) · mail_conflict(이미 사용 중인 메일 주소)
    """

    def __init__(self, reason: str):
        super().__init__(reason)
        self.reason = reason


async def _linked_user(db, pid: str, sub: str) -> User | None:
    return (await db.execute(
        select(User).join(ExternalIdentity, ExternalIdentity.user_id == User.id)
        .where(ExternalIdentity.provider_id == pid, ExternalIdentity.subject == sub)
    )).scalar_one_or_none()


async def _linkable(db, p: dict, owners: list[User]) -> bool:
    """이메일이 같은 계정에 연결할 수 있는지 여부. 근거는 모듈 설명의 2번을 참고한다."""
    from app.auth.router import is_local_account

    if len(owners) != 1 or is_local_account(owners[0]) or owners[0].is_admin:
        return False
    # 이 IdP 의 다른 고유 ID 가 이미 연결되어 있으면 이메일 주소를 물려받은 다른 사람일 수 있다
    return (await db.execute(select(ExternalIdentity.id).where(
        ExternalIdentity.provider_id == p["id"], ExternalIdentity.user_id == owners[0].id))).first() is None


async def _free_username(db, s: dict) -> str:
    """사용할 수 있는 사용자명. 기존 계정, 예약된 이름, 메일서버에 이미 있는 주소와 겹치지 않아야 한다."""
    from app.auth.router import _username_blocked

    base = re.sub(r"[^a-z0-9._-]", "", (s["username"] or s["email"] or "user").lower().split("@", 1)[0])[:40].strip("._-") or "user"
    for n in range(1, 100):
        name = base if n == 1 else f"{base}{n}"
        taken = (await db.execute(select(User.id).where(func.lower(User.username) == name))).first()
        if not taken and not await _username_blocked(db, name, f"{name}@{get_settings().domain}"):
            return name
    return f"{base}-{secrets.token_hex(4)}"


async def _create_user(db, p: dict, s: dict) -> User:
    from app.admin import audit
    from app.auth.router import _ldap_email_usable

    username = await _free_username(db, s)
    domain = get_settings().domain.lower()
    email = s["email"] if s["email_ok"] else ""
    if email.rpartition("@")[2].lower() == domain and email.lower() != f"{username}@{domain}":
        # 이 서버의 메일 주소는 사용자명과 짝을 이룬다. 다른 이름의 주소를 저장하면 나중에 그 이름으로 가입한 사람과 겹친다
        email = ""
    if email and not await _ldap_email_usable(db, username, email, exclude_user_id=None):
        raise Refused("mail_conflict")
    user = User(
        username=username, email=email or f"{username}@{p['id']}.idp.local", display_name=s["name"] or username,
        password_hash=None, auth_source="oidc", external_id=f"{p['id']}:{s['sub']}"[:255], is_active=True, email_verified=True,
    )
    db.add(user)
    await db.flush()
    audit.stage_action(db, None, "user.create", "user", user.id, {"username": username, "source": "idp_jit", "provider": p["id"]})
    return user


async def _ensure_mailbox(db, p: dict, user: User) -> None:
    """이 IdP 가 생성한 계정에 내장 사서함을 부여한다(jit_mailbox 를 켠 경우). 켜기 전에 생성된 계정은 다음 로그인에서 부여한다.

    다른 방법으로 만든 계정에는 적용하지 않는다. 주소의 검사는 directory.assign_mailbox 가 수행하며, 실패해도 로그인은 계속한다.
    """
    if (not p["jit_mailbox"] or user.mail_address or not user.is_active or user.auth_source != "oidc"
            or not str(user.external_id or "").startswith(f"{p['id']}:")):
        return
    from app.admin.settings import builtin_mailserver_enabled
    from app.mail.directory import assign_mailbox

    try:
        if await builtin_mailserver_enabled(db):
            await assign_mailbox(db, user)
    except Exception as e:  # noqa: BLE001
        logger.warning("[idp] 사서함 부여 실패(user=%s idp=%s): %s", user.id, p["id"], type(e).__name__)


async def resolve_user(db, p: dict, s: dict, *, dry_run: bool = False) -> tuple[User | None, str]:
    """(계정, 경로). 경로는 linked | email | jit. 결정할 수 없으면 Refused.

    새 계정과 연결은 세션에 추가만 하며 커밋은 호출자가 수행한다. dry_run 이면 추가하지 않고 jit 의 계정은 None 이다.
    """
    if not s["sub"]:
        raise Refused("no_subject")
    if (dc := domain_check(p, s)) != "ok":
        raise Refused(dc)
    if user := await _linked_user(db, p["id"], s["sub"]):
        if not dry_run:
            await _ensure_mailbox(db, p, user)
        return user, "linked"
    owners: list[User] = []
    if s["email_ok"]:
        owners = list((await db.execute(
            select(User).where(func.lower(User.email) == s["email"].lower()).limit(2))).scalars().all())
    if p["link_by_email"] and await _linkable(db, p, owners):
        user, how = owners[0], "email"
    elif owners:
        raise Refused("account_exists")
    elif not p["jit"]:
        raise Refused("no_account")
    elif dry_run:
        return None, "jit"
    else:
        user, how = await _create_user(db, p, s), "jit"
        await _ensure_mailbox(db, p, user)
    if not dry_run:
        db.add(ExternalIdentity(user_id=user.id, provider_id=p["id"], subject=s["sub"], email=s["email"] or None))
        await db.flush()
    return user, how


async def sync_groups(db, p: dict, user, s: dict, *, dry_run: bool = False) -> list[str]:
    """매핑에 있는 그룹의 소속을 IdP 의 값과 맞추고, 소속된 매핑 그룹의 이름을 반환한다. 그룹 관리자는 제거하지 않는다."""
    from app.admin import audit
    from app.groups.models import Group, GroupMember

    if not p["group_map"]:
        return []
    want = {gid for value, gid in p["group_map"].items() if value in s["groups"]}
    groups = (await db.execute(select(Group).where(Group.id.in_(set(p["group_map"].values()))))).scalars().all()
    for g in [] if dry_run else groups:
        row = (await db.execute(select(GroupMember).where(
            GroupMember.group_id == g.id, GroupMember.user_id == user.id))).scalar_one_or_none()
        details = {"user_id": user.id, "username": user.username, "group": g.name, "source": "idp", "provider": p["id"]}
        if g.id in want and row is None:
            db.add(GroupMember(group_id=g.id, user_id=user.id))
            audit.stage_action(db, None, "group.member_add", "group", g.id, details)
        elif g.id not in want and row is not None and row.role != "manager":
            await db.delete(row)
            audit.stage_action(db, None, "group.member_remove", "group", g.id, details)
    return sorted(g.name for g in groups if g.id in want)


# ── 연결된 계정과 비밀번호 로그인의 차단 ────────────────


async def user_links(db, user_id: str) -> list[dict]:
    rows = (await db.execute(select(ExternalIdentity).where(ExternalIdentity.user_id == user_id))).scalars().all()
    providers = {p["id"]: p for p in await list_providers(db)} if rows else {}
    out = []
    for r in rows:
        p = providers.get(r.provider_id) or {}
        out.append({
            "provider_id": r.provider_id, "name": p.get("name") or r.provider_id, "email": r.email,
            "linked_at": r.created_at.isoformat() if r.created_at else None,
            "last_login_at": r.last_login_at.isoformat() if r.last_login_at else None,
            "enabled": bool(p.get("enabled")), "block_local_password": bool(p.get("block_local_password")),
        })
    return out


async def local_password_state(db, user) -> str:
    """로컬 비밀번호 인증의 판정 — allowed | blocked | break_glass(차단되었으나 비상 계정이라 허용).

    차단 조건은 전체 차단(auth.local_login_disabled) 또는 켜져 있는 IdP 의 block_local_password 이다. LDAP 비밀번호는 대상이
    아니다. 웹 로그인, 메일·LDAP·DAV(protocol_guard), 재인증(stepup)이 이 판정을 공용한다.
    """
    from app.auth import duo

    blocked = await config_store.get_bool(db, LOCAL_LOGIN_KEY) or any(
        lk["enabled"] and lk["block_local_password"] for lk in await user_links(db, user.id))
    if not blocked:
        return "allowed"
    return "break_glass" if duo.is_break_glass(await duo.get_config(db), user) else "blocked"


async def usable_break_glass_admins(db) -> list[str]:
    """IdP 장애 시 비밀번호로 로그인하여 설정을 변경할 수 있는 비상 계정(활성 상태의 로컬 관리자)."""
    from app.auth import duo

    names = await duo.usable_break_glass(db, await duo.get_config(db))
    return list((await db.execute(
        select(User.username).where(User.username.in_(names), User.is_admin.is_(True)))).scalars().all())


async def block_problem(db) -> str | None:
    """비밀번호 로그인을 차단한 상태로 저장할 수 없는 사유. 저장할 수 있으면 None. 변경을 flush 한 후 호출한다.

    차단한 상태에서 IdP 가 중단되면 비상 계정이 유일한 로그인 수단이므로, 차단을 켤 때와 비상 계정·IdP 를 변경할 때 모두 확인한다.
    """
    providers = [p for p in await list_providers(db) if p["enabled"]]
    disabled = await config_store.get_bool(db, LOCAL_LOGIN_KEY)
    if not disabled and not any(p["block_local_password"] for p in providers):
        return None
    if not await usable_break_glass_admins(db):
        return "비밀번호 로그인을 차단하려면 비상 계정(활성 상태의 로컬 관리자 계정)을 하나 이상 지정해야 합니다"
    if disabled and not providers:
        from app.auth import ldap_client

        if not await ldap_client.is_enabled(db):
            return "비밀번호 로그인을 차단하려면 사용 중인 외부 IdP 또는 LDAP 이 있어야 합니다"
    return None


# ── 한 번만 읽을 수 있는 임시 값(2단계 대기, 시험 결과) ──


async def put_once(kind: str, data: dict, ttl: int = 300) -> str:
    handle = secrets.token_urlsafe(24)
    await (await _redis()).set(f"{_ONCE}{kind}:{handle}", json.dumps(data), ex=ttl)
    return handle


async def take_once(kind: str, handle: str) -> dict | None:
    if not handle or len(handle) > 64:
        return None
    raw = await (await _redis()).getdel(f"{_ONCE}{kind}:{handle}")
    return json.loads(raw) if raw else None
