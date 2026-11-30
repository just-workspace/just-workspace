# SCIM 내보내기 프로비저닝

워크스페이스가 SCIM 2.0 **클라이언트**가 되어 외부 서비스 제공자(SCIM 2.0 서버를 제공하는 SaaS·사내 서비스)에
사용자와 그룹을 생성·수정·비활성화한다(`backend/app/scim_push`). SSO·LDAP 제공 애드온(`sso` 컨테이너)의 SCIM 은
외부에서 들어오는 요청을 받는 서버 쪽 기능이며, 본 기능과 방향이 반대이다.

기본 구역 소속이므로 별도 구역 설치가 필요 없다. 관리 › 설정 › SCIM 프로비저닝(`/admin/scim`)에서 대상을 등록한다.

본 문서의 주소는 모두 예시다 — 서비스 제공자 `https://scim.example.com/scim/v2`.

## 1. 대상 등록

| 항목 | 설명 |
|---|---|
| 이름 | 관리 화면 표시용 |
| 기본 주소 | SCIM 2.0 기본 주소. `/Users`·`/Groups` 앞까지 입력한다. https 만 허용한다(§4) |
| 베어러 토큰 | 서비스 제공자가 발급한 토큰. `SECRET_KEY` 에서 파생한 키로 암호화해 저장하며 다시 표시하지 않는다 |
| 내보낼 사용자 | 활성 사용자 전체, 또는 선택한 그룹의 활성 구성원 |
| 그룹도 내보내기 | 그룹과 구성원을 함께 전송한다. 범위가 "선택한 그룹"이면 해당 그룹만 전송한다 |
| 정지·삭제된 사용자는 비활성화 | 켜면(기본) 원격 계정을 `active=false` 로 변경한다. 끄면 원격 계정을 삭제(DELETE)한다 |

"연결 확인"은 `GET /ServiceProviderConfig` 와 `GET /Users?count=1` 을 차례로 호출한다. 대상을 삭제하면 대응 기록만 삭제되고
원격 계정·그룹은 그대로 남는다.

## 2. 동기화 시점

- 대상별로 마지막 실행 후 15분이 지나면 전체를 대조한다.
- 사용자(`username`·`email`·`display_name`·`is_active`·`suspended_at`)·그룹 이름·구성원이 변경되면 20초 이내에 대조를 실행한다.
  변경은 SQLAlchemy 세션 이벤트로 감지하므로 관리 화면·가입 승인·LDAP 동기화·일괄 처리 등 경로와 무관하다.
  SQL 문으로 직접 수정한 변경은 15분 대조에서 반영된다.
- "지금 동기화"는 해당 대상을 다음 주기(20초 이내)에 실행하도록 표시한다.
- 각 워커의 루프가 20초마다 동작하되 Redis 잠금으로 한 워커만 판단·실행한다. 마지막 전송 내용과 해시가 같은 객체는 전송하지 않는다.

## 3. 전송 형식 (RFC 7643/7644)

- **User**: `userName`(사용자 이름), `externalId`(사용자 id), `displayName`, `name.formatted`,
  `emails[{value, primary: true, type: "work"}]`, `active`. 생성 전에 `GET /Users?filter=userName eq "…"` 로 기존 원격 사용자를
  찾아 연결한다. 수정은 PUT 이며 405·501 이면 PATCH replace 로 전환한다. 비활성화는 PATCH `active=false`.
- **Group**: `displayName`, `externalId`, `members[{value: 원격 사용자 id}]` 로 생성하고, 이후 PATCH 로 `displayName`·`members` 를
  교체한다(405·501 이면 PUT). 구성원에는 해당 대상에 활성으로 대응된 사용자만 포함한다. 범위를 벗어난 그룹은 본 기능이 생성한 것만
  삭제하고, 기존 그룹을 연결한 경우에는 대응만 해제한다.
- `Content-Type`·`Accept` 는 `application/scim+json`, 인증은 `Authorization: Bearer`.
- **오류 처리**: 409 는 필터로 다시 조회해 연결한다. 수정 중 404 는 대응을 해제하고 다시 생성한다. 429·5xx·연결 오류는 최대 3회
  재시도한다(`Retry-After` 존중, 30초 상한). 요청당 제한 시간 15초, 응답 본문 상한 1 MiB, 리다이렉트는 따르지 않는다.
- 대응표는 대상별로 로컬 id 와 원격 SCIM id, 마지막 전송 해시, 마지막 오류를 보관한다(`scim_targets`·`scim_user_maps`·`scim_group_maps`).
  로컬 사용자·그룹이 삭제되어도 원격 정리를 위해 유지된다.

## 4. 주소 검사

기본 주소는 저장 시와 매 실행 시 검사한다.

- https 만 허용한다. `http://localhost`·`127.0.0.1`·`[::1]` 은 시험용으로 허용하되 루프백이므로 아래 설정이 켜져 있어야 한다.
- 주소에 계정 정보·쿼리·조각(`#`)을 넣을 수 없다.
- 사설·루프백·링크로컬·예약 대역, 점 없는 이름, `.local`·`.internal` 등 내부 이름은 거부한다. 이름 해석 결과 중 하나라도 해당하면
  거부하며, 검사한 IP 로 직접 접속한다(Host 헤더·TLS SNI·인증서 검증은 원래 이름). DNS 재바인딩에 대응하기 위함이다.
- 내부망의 서비스 제공자로 전송해야 하면 `.env` 에 `SCIM_ALLOW_INTERNAL_TARGETS=true` 를 지정하고 backend 를 재기동한다.
  이 경우 주소 대역 검사와 IP 고정을 수행하지 않는다.

## 5. 감사 기록

대상 추가·수정·삭제와 수동 동기화는 감사 로그에 `scim.target_create`·`scim.target_update`·`scim.target_delete`·`scim.sync_manual` 로 기록된다.
토큰 값은 기록하지 않는다(토큰 보유 여부만 기록한다).

## 6. 제한 사항

- 비밀번호는 전송하지 않는다. 서비스 제공자 측 로그인은 SSO(OpenID Connect·SAML)를 전제로 한다.
- 필터를 지원하지 않는 서비스 제공자에서는 기존 계정 연결 없이 생성만 시도한다.
- 원격에서 직접 변경한 값은 로컬 변경이 없으면 덮어쓰지 않는다(해시는 로컬 전송 내용 기준이다).
- 일괄(Bulk) 엔드포인트와 Enterprise User 확장 속성은 사용하지 않는다.
