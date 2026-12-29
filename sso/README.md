# ws-sso — SAML 2.0 IdP

ws-sso 는 워크스페이스를 SAML 2.0 IdP 로 노출하는 프로토콜 계층이다. 사용자 인증은 수행하지 않는다.
backend 가 발급한 `ws_session` 쿠키를 검증하여 신원을 확인하고, 해당 신원을 SAML 어설션으로 재발행한다.
로그인 화면·비밀번호·2단계 인증은 모두 backend 의 것을 그대로 사용한다.

## 1. 활성화

**설치 관리자로 설치한 경우**

1. 관리 › 시스템 › 구역에서 부가 구역 "SSO·LDAP 제공"(`sso`)을 활성화한다(ws-sso 와 ws-ldap 이 함께 기동한다).
2. `<설치 폴더>/stack/.env` 의 `SAML_SPS_JSON` 에 SP 등록부를 기재한다(2절). 이 변수는 설치 관리자가 `.env` 를
   재작성할 때에도 유지된다 — 재작성 직전에 현재 `.env` 의 값을 보관값에 반영한다(`installer/app/render.py` 의 `MANUAL_ENV`).
3. 컨테이너를 재생성하여 값을 반영한다.

   ```sh
   cd <설치 폴더>/stack && docker compose up -d --force-recreate sso
   ```

**직접 구성한 경우**

1. `.env` 의 `COMPOSE_PROFILES` 에 `sso` 를 추가한다.
2. `.env` 에 `SAML_SPS_JSON` 을 기재한다(2절).
3. 이미지를 빌드하고 기동한다. nginx 설정은 파일 단위 bind 마운트이므로 `reload` 로는 반영되지 않는다 — 재시작한다.

   ```sh
   docker compose build sso
   docker compose up -d sso
   docker compose restart nginx
   ```

최초 기동 시 IdP 서명 키(RSA 2048)와 자체 서명 인증서(10년)가 명명 볼륨 `ws-sso-data`(컨테이너 `/data`)에
생성된다. 이후 기동에서는 동일한 키를 재사용한다. **볼륨을 삭제하면 키가 변경되어 모든 SP 에 메타데이터를
재등록해야 한다.** 이 볼륨은
전체 백업에 포함되며(`sso` 항목), 백업에서 복원하거나 다른 서버로 이전하면 같은 키를 유지한다.

`SECRET_KEY` 는 backend 와 동일한 값이어야 한다(세션 쿠키 검증, persistent NameID 파생, 보류 요청 토큰 서명).
`SECRET_KEY` 를 변경하면 persistent NameID 가 모두 변경되어 SP 측 계정 연결이 해제된다.

## 2. SP 등록부

SP 는 관리 › 로그인·보안 › SSO 앱에서 등록한다. 등록과 변경은 10초 이내에 반영되며 재시작할 필요가 없다. 이 화면은 backend 의 `sso_apps`
표에 저장하고 ws-sso 는 그 표를 읽기 전용으로 조회한다.

`.env` 의 `SAML_SPS_JSON` 으로도 등록할 수 있다. 화면에 같은 entityID 가 있으면 화면의 값을 사용하며, 화면에서 끈 SP 는 `.env` 에 있어도
사용하지 않는다. `.env` 의 항목은 화면의 "화면에서 관리"로 옮길 수 있다.

### `SAML_SPS_JSON`

SP entityID 를 키로 하는 JSON 객체다. `.env` 에는 한 줄로 기재한다.

| 키 | 필수 | 기본값 | 설명 |
|---|---|---|---|
| `acs_url` | 예 | — | Assertion Consumer Service 주소. https 만 허용(http 는 localhost 계열만) |
| `acs_binding` | 아니오 | `HTTP-POST` | ACS 바인딩. HTTP-POST 만 지원 |
| `slo_url` | 아니오 | — | 단일 로그아웃 응답 주소. 없으면 SLO 요청을 거부한다 |
| `cert` | 아니오 | — | SP 서명 인증서(PEM, 또는 머리·꼬리줄 없는 base64 본문). 서명된 요청 검증에 사용한다 |
| `want_authn_requests_signed` | 아니오 | `false` | `true` 이면 서명되지 않은 AuthnRequest 를 거부한다. `cert` 필수 |
| `name_id_format` | 아니오 | `persistent` | `persistent` · `emailAddress` · `unspecified` |
| `allow_idp_initiated` | 아니오 | `false` | IdP 개시 로그인 허용 여부 |
| `display_name` | 아니오 | entityID | 이동 화면에 표시할 서비스 이름 |
| `attribute_map` | 아니오 | — | 추가로 전송할 속성 `{"속성 이름": "원천"}`. 원천은 `username`·`email`·`display_name`·`first_name`·`last_name`·`groups`. 이름이 같은 기본 속성은 대체한다 |
| `mfa_authn_context` | 아니오 | — | 2단계 인증을 거친 세션에 사용할 AuthnContextClassRef |
| `strict_authn_context` | 아니오 | `false` | 알 수 없는 인증 등급만 요구하는 요청을 `NoAuthnContext` 로 거부한다 |
| `honor_login_hint` | 아니오 | `false` | 요청이 지정한 사용자(`login_hint`·`username`·Subject)와 로그인된 사용자가 다르면 다시 로그인하게 한다 |

접근 허용 그룹은 화면에서 등록한 SP 에만 지정할 수 있다.

NameID 형식별 값:

- `persistent`: `HMAC-SHA256(SECRET_KEY, 사용자ID + "|" + SP entityID)` 의 16진수. SP 마다 상이하며 변경되지 않는다.
- `emailAddress`: 계정 이메일. 이메일이 없는 계정은 로그인할 수 없다.
- `unspecified`: 사용자명.

요청의 NameIDPolicy 는 참고하지 않으며, 항상 등록부에 지정한 형식으로 발급한다.

예시:

```json
{
  "https://sp.example.com/saml/metadata": {
    "acs_url": "https://sp.example.com/saml/acs",
    "slo_url": "https://sp.example.com/saml/slo",
    "cert": "-----BEGIN CERTIFICATE-----\nMIIC...\n-----END CERTIFICATE-----\n",
    "want_authn_requests_signed": true,
    "name_id_format": "persistent",
    "display_name": "예시 서비스"
  }
}
```

설정 형식 오류는 기동 시점에 예외로 처리되어 컨테이너가 기동하지 않으며, 로그에 해당 SP 와 항목이 기록된다.

## 3. IdP 정보(SP 측에 입력할 값)

| 항목 | 값 |
|---|---|
| 메타데이터 URL | `<APP_URL>/sso/saml/metadata` |
| IdP entityID | 메타데이터 URL 과 동일(`SAML_ENTITY_ID` 로 변경 가능) |
| SSO 주소 | `<APP_URL>/sso/saml/sso` (HTTP-Redirect, HTTP-POST) |
| SLO 주소 | `<APP_URL>/sso/saml/slo` (HTTP-Redirect, HTTP-POST) |
| 서명 | Response 와 Assertion 모두 서명. RSA-SHA256, 다이제스트 SHA-256 |
| 어설션 유효시간 | 5분 |
| 인증 컨텍스트 | `PasswordProtectedTransport`. 2단계 인증 등급은 4절 참고 |

메타데이터를 URL 로 조회할 수 없는 SP 에는 메타데이터 XML 을 내려받아 업로드하거나, 그 안의 인증서와 주소를 수동으로 입력한다.

속성(이름 형식 Basic, FriendlyName 동일):

| 속성 | 값 |
|---|---|
| `uid` | 사용자명 |
| `mail` | 이메일(있는 경우만) |
| `displayName` | 표시 이름 |
| `groups` | 다중값. 관리자는 맨 앞에 `admin`, 이어서 소속 그룹 이름(이름이 `admin` 인 실제 그룹은 제외). OIDC `groups` 클레임과 동일한 규칙 |

## 4. 동작 요약

- **SP 개시 로그인**: 등록되지 않은 SP, 등록값과 다른 `AssertionConsumerServiceURL`, 지원하지 않는 응답 바인딩은
  오류 화면(HTTP 400)으로 종료되며 리디렉션하지 않는다.
- **세션 판정**: 쿠키의 서명과 `token_version` 을 확인한 후 backend 내부 API(`/api/internal/sessions/check`, `INTERNAL_API_KEY`)의
  판정을 받는다. 기기별 로그아웃·유휴 로그아웃으로 종료된 세션은 거부한다. backend 가 응답하지 않거나 키가 비어 있으면 서명과
  `token_version` 만 확인하며(서명 후 30일까지) 경고를 기록한다.
- **2단계 인증 등록 필수**: 보안 정책상 등록이 필수이나 미등록인 사용자에게는 어설션을 발급하지 않고 설정 › 보안으로 보낸다.
  등록을 마치면 같은 요청으로 복귀한다(보류 토큰의 유효 시간 이내).
- **세션이 없는 경우**: 요청을 서명된 보류 토큰(10분 유효)에 담아 `/login?redirect=/sso/saml/continue?p=…` 로 보낸다.
  로그인 후 `/sso/saml/continue` 에서 응답을 발급한다. HTTP-POST 바인딩 요청에는 SameSite=Lax 쿠키가 포함되지 않으므로
  로그인된 사용자도 이 경로를 거친다(로그인 화면이 즉시 되돌려 보내므로 추가 입력은 없다).
- **ForceAuthn**: `/login?force=1` 로 재인증을 요구하고, 세션 쿠키의 서명 시각(backend 가 로그인 시 서명)이
  요청 시각 이후인 경우에만 응답한다.
- **IdP 개시 로그인**: `GET /sso/saml/sso?sp=<SP entityID>&RelayState=<값>`. `allow_idp_initiated` 를 지정한 SP 만 허용한다.
- **서명된 요청**: HTTP-Redirect 는 수신한 쿼리 원문으로 서명을 검증한다(RSA-SHA256/384/512, SHA-1 거부).
  HTTP-POST 는 XML 서명을 pysaml2 로 검증한다. 서명을 요구하지 않는 SP 라도 서명이 포함되어 있으면 검증한다.
  POST 로 서명된 요청을 전송하는 SP 는 `cert` 를 등록해야 한다.
- **인증 등급**: 기본값은 2단계 인증 여부와 관계없이 `PasswordProtectedTransport` 이다. 관리 화면의 "2단계 인증 세션을 2단계 등급으로 발급"을
  켜면 2단계 인증을 거친 세션에 `https://refeds.org/profile/mfa` 를 사용한다. SP 가 `RequestedAuthnContext` 로 등급을 요구하면 충족하는
  등급으로 발급하고, 2단계 인증이 필요하면 재인증 화면을 거친다. 충족할 수 없으면 `NoAuthnContext` 로 응답한다. `.env` 에만 등록되어 있고
  관련 설정이 없는 SP 의 요구는 이전 버전과 같이 처리하지 않는다.
- **단일 로그아웃(SLO, 기본 꺼짐)**: 관리 화면의 SAML 설정에서 켠다.
  - 꺼진 상태: SP 의 LogoutRequest 를 검증하고(`cert` 가 있으면 서명 필수) `slo_url` 로 LogoutResponse 를 전송하되 워크스페이스 세션은 종료하지
    않는다. 응답 상태는 `Success` + 2차 코드 `PartialLogout` 이다.
  - 켜진 상태: `cert` 로 서명을 검증한 HTTP-Redirect 요청의 사용자가 브라우저의 세션과 같으면 워크스페이스 세션을 종료하고 다른 SP 에도
    LogoutRequest 를 전송한 후 `Success` 로 응답한다. 워크스페이스에서 로그아웃하면 `slo_url` 이 있는 모든 SP 에 전송한다.
  - HTTP-POST 요청에는 SameSite=Lax 쿠키가 포함되지 않으므로 세션을 종료하지 못한다(`PartialLogout`).
  - 다른 SP 로의 전송은 숨은 iframe 을 사용한다. 브라우저가 제3자 쿠키를 차단하면 그 SP 의 세션은 유지된다.
- **CSP**: nginx 는 `/sso/` 에 전역 CSP 를 적용하지 않는다(전역 정책의 `form-action 'self'` 가 SP 로의 POST 를 차단한다).
  ws-sso 가 응답별로 CSP 를 지정한다(nonce 기반 스크립트, 기본값 `default-src 'none'`).

## 5. 테스트

운영 이미지에는 테스트를 포함하지 않는다. 빌드된 컨테이너에 복사하여 실행한다(postgres 불필요).

```sh
docker cp sso/tests ws-sso:/tmp/sso-tests
docker cp sso/requirements-dev.txt ws-sso:/tmp/sso-tests/requirements-dev.txt
docker exec -w /app ws-sso sh -c \
  "pip install --user -q -r /tmp/sso-tests/requirements-dev.txt && python -m pytest -q -p no:cacheprovider /tmp/sso-tests"
```

xmlsec1 이 설치된 환경이면 로컬에서도 실행할 수 있다(`cd sso && pip install -r requirements.txt -r requirements-dev.txt && python -m pytest -q tests`).
테스트는 임시 디렉터리에 별도 키를 생성하므로 `/data` 의 운영 키에 영향을 주지 않는다.
