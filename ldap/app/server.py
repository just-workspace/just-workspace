"""LDAP 프로바이더.

**본 서비스가 LDAP 서버 역할을 한다.** backend 의 `auth/ldap_client.py` 는 반대 방향
(외부 LDAP 으로 로그인하는 컨슈머)이므로 혼동에 주의한다.

목적: NAS·하이퍼바이저·방화벽·메일 클라이언트처럼 LDAP 만 지원하는 장비가
워크스페이스 계정으로 인증하도록 한다.

설계상의 두 가지 선택:

1. **비밀번호 해시를 본 서비스에 두지 않는다.** simple bind 는 backend 의
   `/api/internal/verify-credentials` 에 위임한다. 해시 처리 코드가 한 곳에
   있어야 Argon2 재해시가 누락되지 않고 passlib 설정 불일치가 발생하지 않는다.

2. **Twisted 를 본 프로세스에 격리한다.** 파이썬에는 유지보수되는 asyncio LDAP *서버*
   라이브러리가 없어 ldaptor(Twisted)가 유일한 선택지이며, FastAPI(asyncio)와
   동일 프로세스에 두면 리액터가 혼재한다. 따라서 별도 컨테이너로 분리한다.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import sys
import threading
import time
import urllib.parse
import urllib.request

from ldaptor.protocols import pureldap
from ldaptor.protocols.ldap import distinguishedname, ldaperrors, ldapserver
from twisted.internet import defer, protocol, reactor, task, threads
from twisted.python import log as twisted_log

from app.config import settings
from app.controls import PAGED_RESULTS_OID, SearchControls, decode_paged_value, encode_paged_value
from app.directory import get_tree, user_dn
from app.search import STARTTLS_OID, WHOAMI_OID, compare, search
from app.tls import ensure_cert

logging.basicConfig(
    level=settings.log_level,
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
)
logger = logging.getLogger("ws-ldap")


# 성공한 bind 검증 결과의 단기 캐시.
# 사용자·그룹 목록을 가져오는 동안 같은 계정으로 수십 번 bind 하는 장비가 있다. 매번 backend 를 호출하면
# verify-credentials 의 속도 제한(접속 IP 와 로그인 이름별 분당 30회)에 도달하여 정상 bind 가 도중에 실패한다.
# 성공만 저장한다 — 실패는 저장하지 않으므로 대입 시도는 매번 backend 의 제한·잠금을 거친다.
# 접속 주소를 키에 포함하여, 한 장비의 성공이 다른 주소에서 온 bind 의 IP 차단·잠금 판정을 생략시키지 않게 한다.
# 키는 프로세스별 비밀로 생성한 HMAC 이므로 메모리에 비밀번호 원문이나 단순 해시가 남지 않는다.
# 비밀번호 변경·계정 정지는 최대 _OK_TTL 초 늦게 반영된다.
_OK_TTL = 60.0
_OK_MAX = 1000
_OK_SECRET = os.urandom(32)
_ok_cache: dict[bytes, float] = {}
_ok_lock = threading.Lock()


def _ok_key(username: str, password: str, client_ip: str = "") -> bytes:
    return hmac.new(_OK_SECRET, f"{client_ip}\0{username}\0{password}".encode(), hashlib.sha256).digest()


def _txt(v) -> str:
    return v.decode("utf-8", "replace") if isinstance(v, (bytes, bytearray)) else str(v)


def _verify_credentials_cached(username: str, password: str, client_ip: str = "") -> dict:
    """_verify_credentials 앞에 성공 캐시를 둔다(블로킹 — 스레드에서 호출해야 한다)."""
    key = _ok_key(username, password, client_ip)
    now = time.monotonic()
    with _ok_lock:
        exp = _ok_cache.get(key)
        if exp is not None and exp > now:
            return {"ok": True, "cached": True}
    result = _verify_credentials(username, password, client_ip)
    if result.get("ok"):
        with _ok_lock:
            if len(_ok_cache) >= _OK_MAX:
                for k in [k for k, e in _ok_cache.items() if e <= now] or list(_ok_cache)[: _OK_MAX // 2]:
                    _ok_cache.pop(k, None)
            _ok_cache[key] = now + _OK_TTL
    return result


def _verify_credentials(username: str, password: str, client_ip: str = "") -> dict:
    """backend 내부 API 로 자격증명을 검증한다(블로킹 — 스레드에서 호출해야 한다).

    LDAP 클라이언트 주소와 로그인 이름을 헤더로 전달한다. backend 는 이 값으로 속도 제한·계정 잠금을 집계한다
    (app/auth/protocol_guard.py). 전달하지 않으면 전체 사용자가 ws-ldap IP 의 한도 하나를 공유한다.
    """
    headers = {
        "Content-Type": "application/json",
        "X-Internal-Key": settings.internal_api_key,
        "X-Auth-Login": urllib.parse.quote(username, safe="@._-+"),
    }
    if client_ip:
        headers["X-Auth-Client-IP"] = client_ip
    req = urllib.request.Request(
        f"{settings.backend_url.rstrip('/')}/api/internal/verify-credentials",
        data=json.dumps({"username": username, "password": password}).encode(),
        headers=headers,
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=10) as resp:
            return json.loads(resp.read().decode())
    except Exception as e:  # 네트워크/키 오류를 인증 실패와 구분해 로그에 기록한다
        logger.warning("자격증명 검증 호출 실패: %s", e)
        return {"ok": False, "reason": "backend_unreachable"}


# RFC 2696·2891 응답 컨트롤은 검색 완료 메시지에만 포함한다.
class _WithControls:
    def __init__(self, op, controls):
        self.op = op
        self.controls = controls


class WorkspaceLDAPServer(ldapserver.LDAPServer):
    """simple bind 를 backend 에 위임하고 읽기 요청만 처리하는 LDAP 서버."""

    def __init__(self):
        super().__init__()
        self._reads = {}
        self._binding = False
        self._tls = False

    def handle(self, msg):
        name = type(msg.value).__name__
        if name != "LDAPSearchRequest":
            logger.debug("op: %s id=%s controls=%s", name, msg.id,
                         [_txt(c[0]) for c in (msg.controls or [])])
        # ldaptor 가 핸들러에 메시지 번호를 전달하지 않으므로 보관한다(동기 진입 시점에만 참조한다).
        self._message_id = msg.id
        if msg.id <= 0 or (self._binding and not isinstance(msg.value, pureldap.LDAPUnbindRequest)):
            # RFC 4511 §4.2.1. Bind 응답 전에는 다음 요청을 처리하지 않는다.
            self.transport.loseConnection()
            return
        return super().handle(msg)

    def _cancel_reads(self):
        for pending in list(self._reads.values()):
            pending.cancel()

    def connectionLost(self, reason=protocol.connectionDone):
        logger.debug("conn lost: %s", getattr(reason, "value", reason))
        self._cancel_reads()
        return super().connectionLost(reason)

    def _cbHandle(self, response, id):
        if not self.connected:
            return
        if isinstance(response, _WithControls):
            msg = pureldap.LDAPMessage(response.op, controls=response.controls, id=id)
            self.transport.write(msg.toWire())
            return
        return super()._cbHandle(response, id)

    def _can_start_tls(self):
        return (not self._tls and self.factory.tls_context is not None
                and callable(getattr(self.transport, "startTLS", None)))

    def handle_LDAPExtendedRequest(self, request, controls, reply):
        self.checkControls(controls)
        oid = request.requestName
        if oid == pureldap.LDAPPasswordModifyRequest.oid:
            raise ldaperrors.LDAPUnwillingToPerform(b"Read-only directory")
        if oid not in (WHOAMI_OID, STARTTLS_OID) or request.requestValue is not None:
            raise ldaperrors.LDAPProtocolError(b"Unsupported extension or unexpected request value")
        if oid == WHOAMI_OID:
            # RFC 4532 §2.2. responseName 은 없고, 익명이면 길이 0 의 response 를 전송한다.
            identity = ""
            if self.boundUser:
                name = self.boundUser
                dn = settings.service_dn if name == settings.ldap_service_user else user_dn(name)
                identity = "dn:" + dn
            return pureldap.LDAPExtendedResponse(resultCode=0, response=identity.encode())

        # RFC 4511 §4.14, RFC 4513 §3. 진행 중인 작업이나 평문의 후속 PDU 가 있으면 전환하지 않는다.
        if self._tls or self._reads or self.buffer:
            raise ldaperrors.LDAPOperationsError(b"StartTLS not allowed in current state")
        if not self._can_start_tls():
            raise ldaperrors.LDAPUnavailable(b"TLS unavailable")
        reply(pureldap.LDAPExtendedResponse(resultCode=0))
        self._tls = True
        try:
            self.transport.startTLS(self.factory.tls_context)
        except Exception:  # 성공 응답 이후에는 평문으로 오류를 전송하거나 세션을 유지할 수 없다.
            logger.exception("StartTLS 전환 실패")
            self.transport.abortConnection()

    def handle_LDAPAbandonRequest(self, request, controls, reply):
        # RFC 4511 §4.11. 대상이 이미 완료되었더라도 Abandon 에는 응답하지 않는다.
        pending = self._reads.get(request.value)
        if pending is not None:
            pending.cancel()

    def handle_LDAPUnbindRequest(self, request, controls, reply):
        self._cancel_reads()
        return super().handle_LDAPUnbindRequest(request, controls, reply)

    def _read_only(self, request, controls, reply):
        self.checkControls(controls)
        raise ldaperrors.LDAPUnwillingToPerform(b"Read-only directory")

    handle_LDAPAddRequest = _read_only
    handle_LDAPModifyRequest = _read_only
    handle_LDAPDelRequest = _read_only
    handle_LDAPModifyDNRequest = _read_only

    def _dn_to_username(self, dn_str: str) -> str | None:
        """bind DN 에서 uid 를 추출한다.

        장비마다 전송 형태가 상이하다:
          uid=alice,ou=users,dc=…   (표준)
          cn=alice,ou=users,dc=…    (일부 어플라이언스)
          alice                         (일부는 사용자명만 전송)
          alice@<DOMAIN>                (AD 의 UPN 형식)
        네 형태 모두 허용한다 — 여기서 엄격하게 거부하면 장비 측에서 원인 파악이 매우 어렵다.
        """
        if not dn_str:
            return None
        if "=" not in dn_str:
            name = dn_str.strip()
            # 이 서버의 도메인일 때만 앞부분을 사용자명으로 사용한다. 다른 도메인은 그대로 두어 없는 사용자로 실패한다.
            local, at, dom = name.rpartition("@")
            if at and local and dom.lower() == settings.domain.lower():
                return local
            return name
        try:
            dn = distinguishedname.DistinguishedName(dn_str)
        except Exception:
            return None
        for rdn in dn.split():
            for av in rdn.split():
                if av.attributeType.lower() in ("uid", "cn"):
                    return av.value
        return None

    def _peer_ip(self) -> str:
        try:
            return str(self.transport.getPeer().host or "")
        except Exception:  # noqa: BLE001 — 주소를 알 수 없으면 전달하지 않는다
            return ""

    def handle_LDAPBindRequest(self, request, controls, reply):
        # RFC 4513 §§4, 5.1. 다시 bind 하여 실패하더라도 이전 권한이 남지 않게 한다.
        self.boundUser = None
        self._cancel_reads()
        self.checkControls(controls)
        if request.version != 3:
            raise ldaperrors.LDAPProtocolError(b"LDAPv3 required")
        if request.sasl:
            raise ldaperrors.LDAPAuthMethodNotSupported(b"Simple bind only")
        if not request.dn and not request.auth:
            return defer.succeed(pureldap.LDAPBindResponse(resultCode=0))
        if not request.auth:
            raise ldaperrors.LDAPUnwillingToPerform(b"Unauthenticated bind disabled")
        try:
            dn_str = request.dn.decode() if isinstance(request.dn, bytes) else request.dn
            password = request.auth.decode() if isinstance(request.auth, bytes) else request.auth
        except UnicodeDecodeError:
            raise ldaperrors.LDAPInvalidCredentials(b"Invalid credentials")

        # ── 동기화 전용 서비스 계정 ──
        # 디렉터리 동기화 에이전트 등의 클라이언트가 사용하는 bind 계정. 워크스페이스 사용자가
        # 아니므로 이 계정으로는 워크스페이스 로그인이 불가하다.
        if settings.ldap_service_user:
            svc = self._dn_to_username(dn_str)
            if svc == settings.ldap_service_user:
                if hmac.compare_digest(password.encode(), settings.ldap_service_password.encode()):
                    logger.info("서비스 계정 bind 성공: %s", svc)
                    self.boundUser = svc
                    return defer.succeed(
                        pureldap.LDAPBindResponse(
                            resultCode=ldaperrors.Success.resultCode
                        )
                    )
                logger.info("서비스 계정 bind 실패: %s", svc)
                return defer.fail(ldaperrors.LDAPInvalidCredentials(b"Invalid credentials"))

        username = self._dn_to_username(dn_str)
        if not username:
            raise ldaperrors.LDAPInvalidCredentials(b"Invalid credentials")

        d = threads.deferToThread(_verify_credentials_cached, username, password, self._peer_ip())
        self._binding = True

        def _done(result):
            if not result.get("ok"):
                logger.info("bind 실패: user=%s reason=%s", username, result.get("reason"))
                if result.get("reason") in ("locked", "unavailable", "backend_unreachable"):
                    # 계정 잠금·IP 차단(로그인 보호 정책)과 판정 불가(backend 의 일시 장애)는
                    # 비밀번호 오류와 구분하여 일시 거부(busy)로 응답한다
                    raise ldaperrors.LDAPBusy(b"Authentication temporarily unavailable")
                raise ldaperrors.LDAPInvalidCredentials(b"Invalid credentials")
            if not result.get("cached"):
                logger.info("bind 성공: user=%s", username)
            self.boundUser = username
            return pureldap.LDAPBindResponse(resultCode=ldaperrors.Success.resultCode)

        def _finished(result):
            self._binding = False
            return result

        d.addCallback(_done)
        d.addBoth(_finished)
        return d

    def _check_access(self, public: bool = False):
        # 미인증 검색 차단(설정으로 완화 가능). 차단하지 않으면 사용자 목록이 인증 없이 노출된다.
        if self.boundUser is None and not public and not settings.ldap_allow_anonymous_search:
            raise ldaperrors.LDAPInsufficientAccessRights(b"Authentication required")

    def handle_LDAPSearchRequest(self, request, controls, reply):
        # 루트 DSE 는 bind 전에도 조회할 수 있어야 한다(RFC 4512 §5.1) — 클라이언트가 지원 기능과 Base DN 을 확인한다.
        # 서버 정보만 포함하며 사용자·그룹은 포함하지 않는다.
        self._check_access(public=not request.baseObject and request.scope == pureldap.LDAP_SCOPE_baseObject)
        if logger.isEnabledFor(logging.DEBUG):
            try:
                flt = request.filter.asText()
            except Exception:  # noqa: BLE001 — 로그용
                flt = "?"
            logger.debug("search: user=%r base=%r scope=%s filter=%r attrs=%r controls=%r",
                         self.boundUser, request.baseObject, request.scope, flt,
                         request.attributes, [(c[0], c[1]) for c in controls or ()])
        options = SearchControls.parse(controls)
        return self._read(self._message_id, request, reply, options)

    def handle_LDAPCompareRequest(self, request, controls, reply):
        self._check_access()
        self.checkControls(controls)
        return self._read(self._message_id, request, reply, None)

    @defer.inlineCallbacks
    def _read(self, mid, request, reply, options):
        # DB 조회와 필터·정렬은 스레드에서 수행하고, 전송과 취소는 리액터에서만 처리한다.
        if mid in self._reads:
            raise ldaperrors.LDAPProtocolError(b"Duplicate message ID")
        cancelled = threading.Event()
        tls = self._can_start_tls()
        is_search = options is not None
        deadline = None
        if is_search:
            if not 0 <= request.timeLimit <= 2147483647:
                raise ldaperrors.LDAPProtocolError(b"Invalid time limit")
            if request.timeLimit:
                deadline = time.monotonic() + request.timeLimit
            pending = threads.deferToThread(search, request, options, tls, cancelled)
        else:
            pending = threads.deferToThread(compare, request, tls)
        self._reads[mid] = pending
        if deadline is not None:
            pending.addTimeout(request.timeLimit, reactor)
        try:
            result = yield pending
            if not is_search:
                return result
            if deadline is not None and time.monotonic() >= deadline:
                raise defer.TimeoutError()
            entries, done, response_controls = result
            for index, entry in enumerate(entries):
                if index and index % 64 == 0:
                    # 큰 결과를 전송하는 중에도 Abandon 과 다른 연결의 요청을 처리한다.
                    pause = task.deferLater(reactor, 0, lambda: None)
                    self._reads[mid] = pause
                    yield pause
                if deadline is not None and time.monotonic() >= deadline:
                    raise defer.TimeoutError()
                reply(entry)
            return _WithControls(done, response_controls) if response_controls else done
        except defer.CancelledError:
            return None
        except defer.TimeoutError:
            raise ldaperrors.LDAPTimeLimitExceeded(b"Time limit exceeded")
        except UnicodeDecodeError:
            raise ldaperrors.LDAPProtocolError(b"Invalid UTF-8")
        except ldaperrors.LDAPException:
            raise
        except Exception:  # 내부 예외나 접속 정보를 diagnosticMessage 로 전송하지 않는다.
            logger.exception("디렉터리 조회 실패")
            raise ldaperrors.LDAPUnavailable(b"Directory unavailable")
        finally:
            cancelled.set()
            self._reads.pop(mid, None)


class WorkspaceLDAPFactory(protocol.ServerFactory):
    protocol = WorkspaceLDAPServer

    def __init__(self, tls_context=None, implicit_tls=False):
        self.tls_context = tls_context
        self.implicit_tls = implicit_tls

    def buildProtocol(self, addr):
        proto = super().buildProtocol(addr)
        proto._tls = self.implicit_tls
        return proto


def main() -> int:
    # 취약한 값이나 기본값인 비밀값으로는 기동하지 않는다. INTERNAL_API_KEY 가 없으면 backend 의 내부 API 가 차단되어
    # bind 가 전부 실패하고, 서비스 계정 비밀번호가 비어 있으면 해당 계정으로 누구나 디렉터리를 조회할 수 있다.
    from app import secret_guard

    db_pw = secret_guard.db_password(settings.database_url)
    if not secret_guard.enforce([
        ("INTERNAL_API_KEY", settings.internal_api_key, secret_guard.KEY_MIN, True),
        ("LDAP_SERVICE_PASSWORD", settings.ldap_service_password, secret_guard.PASSWORD_MIN,
         bool(settings.ldap_service_user)),
        ("DB_PASSWORD", db_pw or "", secret_guard.PASSWORD_MIN, db_pw is not None),
    ]):
        return 1

    twisted_log.PythonLoggingObserver(loggerName="ws-ldap.twisted").start()
    try:
        tree = get_tree()  # 기동 시 DB 연결과 트리 구성을 사전 확인한다
        logger.info("디렉터리 준비 완료: base=%s", settings.ldap_base_dn)
        del tree
    except Exception:
        logger.exception("디렉터리 구성 실패 — DB 연결을 확인할 것")
        return 1

    factory = WorkspaceLDAPFactory()
    reactor.listenTCP(settings.ldap_port, factory,
                      interface=settings.ldap_bind_host)
    logger.info("LDAP 대기: %s:%d",
                settings.ldap_bind_host, settings.ldap_port)

    if settings.ldaps_enabled:
        pair = ensure_cert()
        if pair:
            from twisted.internet import ssl

            cert_file, key_file = pair
            factory.tls_context = ssl.DefaultOpenSSLContextFactory(key_file, cert_file)
            reactor.listenSSL(
                settings.ldaps_port, WorkspaceLDAPFactory(implicit_tls=True),
                factory.tls_context,
                interface=settings.ldap_bind_host,
            )
            logger.info("StartTLS 활성, LDAPS 대기: %s:%d (TLS)",
                        settings.ldap_bind_host, settings.ldaps_port)
        else:
            logger.warning("LDAPS 비활성 — 인증서를 준비하지 못했다")

    logger.info("base=%s", settings.ldap_base_dn)
    reactor.run()
    return 0


if __name__ == "__main__":
    sys.exit(main())
