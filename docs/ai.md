# AI 도우미 — 제공자 연결, 기능별 모델, ID 페더레이션

본 문서는 AI 도우미 구역(`ai`)의 모델 설정을 관리하는 관리자를 대상으로 한다. 화면은 관리 › 설정 › AI(`/admin/ai`)이다.
외부 AI 클라이언트가 워크스페이스 도구를 사용하는 MCP 커넥터는 [CONNECTOR.md](CONNECTOR.md)에 별도로 기술한다.

문서의 주소는 예시다: 워크스페이스는 `https://workspace.example.com` 이다.

## 1. 구성

| 요소 | 저장 위치 | 내용 |
|---|---|---|
| 제공자 연결 | `ai_connections` 표 | 종류(`anthropic` `openai` `gemini` `ollama` `compatible`)·주소·인증·노출 모델·옵션. 복수 등록 |
| 모델 참조 | — | `<연결 id>:<모델 id>`. 모델 id 에 `:` 가 포함될 수 있으므로(`llama3:8b`) 첫 `:` 에서만 분리한다 |
| 워크스페이스 기본·고급 모델 | 설정 `ai.models.default` · `ai.models.advanced` | 모델 참조. 고급은 선택 사항이며 사용자 기본 모델의 "워크스페이스 고급" 선택지가 된다 |
| 기능별 모델 | 설정 `ai.feature.<기능 키>` | 모델 참조. 비우면 워크스페이스 기본 모델을 사용한다 |
| 대화별 모델 | `ai_conversations.model_ref` | 모델 참조 또는 `personal`(개인 API 키). 비우면 사용자 기본 모델을 사용한다 |

API 키는 `SECRET_KEY` 로 암호화하여 저장한다. 관리 화면과 API 응답에는 마스킹 값(예 `sk-…a91f`)만 포함된다.

## 2. 제공자 연결

관리 › 설정 › AI › 제공자 연결에서 [연결 추가]를 선택한다.

| 항목 | 설명 |
|---|---|
| 이름 | 사용자 모델 피커에 표시되는 묶음 이름. 비우면 종류 이름 |
| 제공자 | Anthropic · OpenAI · Google Gemini · Ollama · OpenAI 호환. OpenAI 호환은 주소가 필수다 |
| 인증 방식 | API 키 또는 ID 페더레이션(Anthropic 전용, 4절) |
| API 키 | 변경할 때만 입력한다. 비운 상태로 저장하면 기존 키를 유지한다 |
| 주소 | 비우면 제공자 기본 주소. Gemini 는 OpenAI 호환 엔드포인트(`/v1beta/openai`)를 사용한다 |
| 사용자에게 표시할 모델 | [모델 목록 불러오기]로 조회하여 선택하거나 모델 ID 를 직접 입력한다. 표시 이름은 선택 사항이다. 노출 모델이 없는 연결은 선택할 수 없다 |
| 최대 출력 토큰 | 0 = 모델 기준 자동 산정 |
| 추론 강도 | Anthropic 전용. `low`~`max`, 비우면 모델 기본값 |
| 거절 시 다른 모델로 자동 전환 | Anthropic 전용, 기본 활성화. 안전 정책이 요청을 거절하면 동일 요청을 다른 Claude 모델이 이어서 처리한다(서버측 폴백). 지원 모델에서, 기본 주소로 직결한 경우에만 적용한다. 전환되면 답변의 모델 표시가 실제 답변한 모델로 바뀐다 |

- 연결 행의 상태 배지는 저장된 설정으로 모델 목록을 조회한 결과다: 정상 · 느림(1.5초 초과) · 연결 안 됨 · 모델 없음(노출 모델 일부가 목록에 없음) · 비활성 · 로컬 전용으로 중지.
- 워크스페이스 기본 모델이 속한 연결은 비활성화·삭제할 수 없고, 해당 모델을 노출 목록에서 제외할 수 없다. 다른 기본 모델을 먼저 지정한다. 고급 모델이 속한 연결을 비활성화하거나 해당 모델을 제외하면 고급 모델 지정만 해제된다.
- 연결을 삭제하거나 비활성화하면 해당 연결의 모델을 선택한 대화는 다음 답변부터 기본 모델로 답변하며, 화면에 그 사실을 안내한다.

## 3. 기본·고급·기능별 모델

| 항목 | 해석 순서 |
|---|---|
| AI 채팅 | 대화에서 선택한 모델 → 사용자 기본 모델(설정 › AI: 개인 키·워크스페이스 고급) → 기능별 모델 "AI 채팅" → 워크스페이스 기본 |
| 화면 내 AI(쓰기 도우미) | 사용자 기본 모델(개인 키·고급) → 기능별 모델 → 워크스페이스 기본 |
| 대시보드 브리핑 | 위와 동일 |

- 지정한 모델을 사용할 수 없으면(연결 삭제·비활성, 모델 제외, 로컬 모델만 쓰기로 외부 차단) 다음 순서로 대체한다. 모두 사용할 수 없으면 선택 가능한 첫 등록 모델을 사용한다.
- **로컬 모델만 쓰기**(관리 › AI 운영 › 정책)가 활성화되어 있으면 외부 연결·모델은 해석 단계와 모델 피커에서 제외되고, 기능별 모델 선택지에서도 선택할 수 없다. 외부 연결의 모델 목록 조회·연결 시험·ID 페더레이션 시험도 수행하지 않는다.
- 외부 여부(개인정보 마스킹·데이터 도구 동의)는 대화에서 실제로 사용하는 모델을 기준으로 판정한다.
- **개인 API 키의 주소**: 사용자가 지정하는 제공자 주소는 공인 주소로 해석되는 경우에만 허용하며, 접속 시 검사한 주소로 고정한다(검사 후 DNS 응답을 바꾸어 내부망에 접속하는 경로 차단). 사내 서버(예: `http://llm.example.internal:8000`)를 개인 키로 사용하게 하려면 관리자가 `PUT /api/ai/governance` 의 `user_provider_allowlist` 에 `호스트:포트` 를 정확히 등록한다(와일드카드 불가). 저장된 설정도 사용 직전에 다시 검사하며, 제공자의 오류 응답 본문은 사용자에게 전달하지 않는다.

### 플러그인

플러그인은 `get_ai_config(db, reveal_key=True)` 로 워크스페이스 기본 모델의 설정(종류·모델·주소·자격)을 받아 직접 호출한다.
`feature="<플러그인 id>.<기능>"` 을 지정하면 관리자가 해당 기능에 지정한 모델을 받는다(지정이 없거나 사용할 수 없으면 기본 모델, 응답의 `feature_ref` 는 빈 값).
기능을 관리 화면에 표시하려면 `backend/app/ai/features.py` 의 `FEATURES` 에 `{"key": …, "plugin": "<플러그인 id>"}` 항목을 추가한다 — 해당 플러그인이 로드된 경우에만 표시된다.

## 4. Anthropic ID 페더레이션

정적 API 키 대신 워크스페이스의 OIDC 발급자가 서명한 단기 JWT 를 Anthropic 단기 토큰으로 교환한다(RFC 7523 jwt-bearer). 저장되는 비밀값이 없다.

### 동작

1. backend 가 워크로드 JWT 를 서명한다 — 발급자 `iss` = `APP_URL`, `sub` = `svc:just-workspace-ai`, `aud` = `https://api.anthropic.com`, `type` = `anthropic_wif`, 수명 5분, 1회용 `jti`. 서명 키는 사용자 로그인 토큰과 동일한 RS256 키이며 공개키는 `<APP_URL>/oauth/jwks.json` 에 게시된다.
2. `POST https://api.anthropic.com/v1/oauth/token` 으로 교환하여 단기 토큰을 받는다.
3. 단기 토큰은 워커별로 보관하고, 남은 수명이 수명의 1/4(최소 60초, 최대 30분)보다 짧아지면 새로 교환한다.

### Anthropic 콘솔 설정

조직 관리자가 Anthropic 콘솔의 Workload identity federation 에서 수행한다.

1. 서비스 계정을 생성한다(선택).
2. 발급자를 등록한다. 발급자 URL 은 워크스페이스 주소(`APP_URL`, 예 `https://workspace.example.com`)이다. Anthropic 이 `<APP_URL>/.well-known/openid-configuration` 과 JWKS 를 조회하므로 인터넷에서 접근 가능해야 한다.
3. 페더레이션 규칙을 생성한다. 조건은 다음 세 가지를 **모두** 지정한다.

| 클레임 | 값 |
|---|---|
| `sub` | `svc:just-workspace-ai` |
| `aud` | `https://api.anthropic.com` |
| `type` | `anthropic_wif` |

세 조건 중 하나라도 생략하면 동일 발급자가 서명한 다른 토큰(사용자 로그인 토큰 등)이 규칙을 통과할 수 있다. 사용자 토큰은 `sub` 가 사용자 ID 이고 `type` 이 `workspace_oauth` 이므로 위 규칙을 통과하지 못한다.

### 워크스페이스 설정

관리 › 설정 › AI › 제공자 연결에서 Anthropic 연결을 추가하고 인증 방식을 ID 페더레이션으로 지정한 뒤 다음을 입력한다.

| 항목 | 형식 | 필수 |
|---|---|---|
| 조직 ID | UUID | 필수 |
| 페더레이션 규칙 ID | `fdrl_…` | 필수 |
| 워크스페이스 ID | `wrkspc_…` | 규칙이 복수의 워크스페이스에 걸친 경우에만 |
| 서비스 계정 ID | `svac_…` | 선택 |

저장 후 [토큰 교환 시험]으로 확인한다. Anthropic 은 거절 사유를 응답에 포함하지 않으므로(항상 `Authentication failed`) 상세 사유는 콘솔의 인증 이력(Workload identity federation › History)에서 확인한다.

### 다른 워크로드용 ID 토큰 파일

동일 호스트의 다른 컨테이너가 Anthropic SDK 의 ID 페더레이션(`ANTHROPIC_IDENTITY_TOKEN_FILE`)으로 직접 교환하도록, backend 가 워크로드별 JWT 를 파일로 주기적으로 기록할 수 있다. 정적 키도, 토큰 수령용 공유 비밀도 필요 없다.

| 변수 | 기본 | 설명 |
|---|---|---|
| `JW_WIF_WORKLOADS` | (비움 = 비활성) | 쉼표 구분 워크로드 이름(`[a-z0-9-]`, 63자 이하). 이름마다 `sub` = `svc:<이름>` 인 JWT 를 기록한다 |
| `JW_WIF_TOKEN_DIR` | `/run/wif-tokens` | 기록할 backend 컨테이너 내 디렉터리. 파일명은 `<이름>.jwt` |

- JWT 의 `aud`·`type` 은 위와 동일하고 수명은 10분이며, 1회용 `jti` 를 포함하므로 2분마다 새로 기록한다.
- 디렉터리는 backend 와 워크로드 컨테이너가 공유하는 볼륨으로 구성하고, 워크로드 컨테이너에는 읽기 전용으로 연결한다(compose 재정의 파일에서 지정).
- Anthropic 콘솔에는 워크로드마다 `sub` = `svc:<이름>` 인 규칙을 별도로 생성한다.

## 5. 기존 단일 설정에서의 이전

1.0.0 은 제공자를 하나만 설정할 수 있었다(설정 `ai.provider.*`). 업데이트 시 스키마 변경 단계 4 가 다음을 수행한다.

- 기존 설정을 연결 하나("기존 설정" 연결)로 이전한다. 암호화된 API 키는 복호화하지 않고 그대로 복사한다.
- 기존 모델을 워크스페이스 기본 모델로, 기존 고급 모델을 워크스페이스 고급 모델로 지정한다. 해석 결과(종류·모델·주소·키·최대 출력 토큰)는 업데이트 전과 동일하다.
- 기존 설정 키는 삭제하지 않는다. 이전 버전으로 롤백하면 기존 설정 그대로 동작한다.
- 이전 완료 표시(`ai.connections.migrated`)를 남긴다. 이후 관리자가 연결을 모두 삭제하더라도 기존 설정이 연결로 복원되지 않는다.

이전 후에도 기존 경로는 유지된다 — 설치 관리자의 AI 설정 입력(`python -m app.cli configure`), 첫 설정 마법사, `PUT /api/ai/config` 는 기존 키에 기록하고 "기존 설정" 연결을 함께 갱신한다.

## 6. API

모두 관리자 전용이며, AI 모듈이 비활성화된 상태에서도 사용할 수 있다(활성화 전 구성).

| 메서드 · 경로 | 내용 |
|---|---|
| `GET /api/ai/connections` | 연결 목록·기본/고급 모델·기능별 모델·로컬 전용 여부 |
| `POST /api/ai/connections` | 연결 추가. 첫 연결이면 첫 노출 모델을 기본 모델로 지정한다 |
| `PUT /api/ai/connections/{id}` | 연결 변경. 누락 항목은 유지, `api_key: ""` 는 키 삭제 |
| `DELETE /api/ai/connections/{id}` | 연결 삭제 |
| `POST /api/ai/connections/{id}/models` | 제공자의 모델 목록 조회(저장된 키 사용) |
| `POST /api/ai/connections/{id}/test` | 연결 상태(소요 시간·누락 모델) |
| `POST /api/ai/connections/{id}/wif-test` | ID 페더레이션 토큰 교환 시험(캐시 무시) |
| `PUT /api/ai/model-defaults` | `default_ref` · `advanced_ref`(`""` = 해제) · `features` |
| `GET/PUT /api/ai/config` | 기존 단일 설정 형식(기본 모델의 연결 기준) + `features` |

사용자 API 의 `GET /api/ai/status?conversation_id=…` 는 모델 피커 선택지(`model_groups` · `personal_model` · `default_ref` · `selected_ref` · `effective_ref`)를 포함한다. 대화 생성·변경(`POST`/`PATCH /api/ai/conversations`)과 질문 전송(`POST …/chat`)은 `model_ref` 를 받는다.
