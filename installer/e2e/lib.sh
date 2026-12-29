#!/usr/bin/env bash
# 설치 관리자 실서버 검수 — 공용 함수. **검수 대상 서버 내에서** 실행된다(시나리오 스크립트가 source 한다).
#
# 본 스크립트들은 서버의 컨테이너·볼륨·설치 폴더를 삭제한다. 검수 전용 서버에서만 실행한다.
#
# 환경변수(전부 선택):
#   E2E_DOMAIN           접속 주소로 사용할 이름. DNS 에 없어도 무방하다(curl --resolve 로 접속)   기본 ws.e2e.example
#   E2E_MAIL_DOMAIN      메일 도메인                                                         기본 e2e.example
#   E2E_ADDR             이 서버의 주소                                                      기본 아웃바운드 경로의 주소
#   E2E_HOST_DIR         설치 폴더                                                           기본 /opt/just-workspace
#   E2E_WORK             작업 폴더(관리자 비밀번호·쿠키·결과)                                기본 ~/e2e-work
#   E2E_REGISTRY         자체 빌드 이미지의 저장소. localhost = 서버에서 빌드한 이미지       기본 localhost
#   E2E_INSTALLER_IMAGE  설치 관리자 이미지                                                  기본 just-workspace-installer:<VERSION>
#   E2E_IMAGE_TAG        자체 빌드 이미지의 태그(비우면 제품 버전)

set -u

E2E_ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
E2E_REPO="$(cd "$E2E_ROOT/../.." && pwd)"
E2E_VERSION="$(tr -d '[:space:]' < "$E2E_REPO/VERSION")"

E2E_DOMAIN="${E2E_DOMAIN:-ws.e2e.example}"
E2E_MAIL_DOMAIN="${E2E_MAIL_DOMAIN:-e2e.example}"
E2E_ADDR="${E2E_ADDR:-$(ip -4 route get 192.0.2.1 2>/dev/null | awk '{for(i=1;i<=NF;i++) if($i=="src"){print $(i+1); exit}}')}"
E2E_HOST_DIR="${E2E_HOST_DIR:-/opt/just-workspace}"
E2E_WORK="${E2E_WORK:-$HOME/e2e-work}"
E2E_REGISTRY="${E2E_REGISTRY:-localhost}"
E2E_INSTALLER_IMAGE="${E2E_INSTALLER_IMAGE:-just-workspace-installer:$E2E_VERSION}"
E2E_IMAGE_TAG="${E2E_IMAGE_TAG:-}"

INSTALLER=jw-installer
WIZARD="https://127.0.0.1:8443"
WS="https://$E2E_DOMAIN"

mkdir -p "$E2E_WORK"
chmod 700 "$E2E_WORK"

# ─── 결과 집계 ───

PASS=0
FAIL=0
FAILED=()

say()  { printf '\n\033[1m== %s ==\033[0m\n' "$*"; }
note() { printf '   %s\n' "$*"; }
ok()   { PASS=$((PASS + 1)); printf '  \033[32mPASS\033[0m %s\n' "$*"; }
bad()  { FAIL=$((FAIL + 1)); FAILED+=("$1"); printf '  \033[31mFAIL\033[0m %s\n' "$*"; }

# check "이름" 명령…  — 명령이 0 으로 종료되면 통과
check() {
  local name="$1"; shift
  if "$@" >/dev/null 2>&1; then ok "$name"; else bad "$name"; fi
}

# expect "이름" "기대값" "실제값"
expect() {
  if [ "$2" = "$3" ]; then ok "$1 ($3)"; else bad "$1 — 기대 '$2', 실제 '$3'"; fi
}

# contains "이름" "검색 문자열" "본문"
contains() {
  case "$3" in *"$2"*) ok "$1" ;; *) bad "$1 — '$2' 가 없다: $(printf '%s' "$3" | head -c 200)" ;; esac
}

finish() {
  say "결과: 통과 $PASS · 실패 $FAIL"
  if [ "$FAIL" -gt 0 ]; then printf '   실패: %s\n' "${FAILED[@]}"; exit 1; fi
  exit 0
}

# JSON 에서 값 하나 추출: json_get '<파이썬 식 — d 가 문서>' < 입력
json_get() { python3 -c 'import json,sys
d=json.load(sys.stdin)
try:
    v=eval(sys.argv[1])
except Exception as e:
    v=""
print(v if not isinstance(v,(dict,list)) else json.dumps(v,ensure_ascii=False))' "$1" 2>/dev/null; }

# ─── 서버 초기화 ───

# 워크스페이스·설치 관리자의 컨테이너·볼륨·네트워크·설치 폴더를 삭제한다(이미지는 보존).
e2e_reset() {
  say "초기화"
  local ids
  ids="$(docker ps -aq --filter name='^ws-' --filter name="^$INSTALLER\$")"
  [ -n "$ids" ] && docker rm -fv $ids >/dev/null 2>&1
  ids="$(docker ps -aq --filter label=com.docker.compose.project=just-workspace)"
  [ -n "$ids" ] && docker rm -fv $ids >/dev/null 2>&1
  docker network rm just-workspace_workspace >/dev/null 2>&1
  ids="$(docker volume ls -q | grep -E '^(ws-|just-workspace_)' || true)"
  [ -n "$ids" ] && docker volume rm -f $ids >/dev/null 2>&1
  docker volume prune -f >/dev/null 2>&1          # 이름 없는(컨테이너에 종속되었던) 볼륨
  sudo rm -rf "$E2E_HOST_DIR"
  rm -f "$E2E_WORK"/jar-* "$E2E_WORK"/*.json "$E2E_WORK"/*.out "$E2E_WORK"/*.totp "$E2E_WORK/mail-pass"
  note "컨테이너 $(docker ps -aq | wc -l)개, 볼륨 $(docker volume ls -q | wc -l)개 남음"
}

# ─── 설치 관리자 ───

# installer_start [docker run 에 추가할 인자…]
installer_start() {
  sudo mkdir -p "$E2E_HOST_DIR"
  docker run -d --name "$INSTALLER" --restart unless-stopped -p 8443:8443 \
    -v /var/run/docker.sock:/var/run/docker.sock -v "$E2E_HOST_DIR:/data" \
    -e "JW_HOST_DIR=$E2E_HOST_DIR" -e "JW_REGISTRY=$E2E_REGISTRY" -e "JW_PUBLIC_HOST=$E2E_ADDR" \
    ${E2E_IMAGE_TAG:+-e "JW_IMAGE_TAG=$E2E_IMAGE_TAG"} "$@" "$E2E_INSTALLER_IMAGE" >/dev/null || return 1
  local i
  for i in $(seq 1 30); do
    curl -sk -o /dev/null "$WIZARD/healthz" && return 0
    sleep 1
  done
  return 1
}

jw() { docker exec "$INSTALLER" jw "$@"; }

# 로그에 출력된 설치 토큰(가장 최근 것)
installer_token() { docker logs "$INSTALLER" 2>&1 | grep -oE 'token=[A-Z0-9]+' | tail -1 | cut -d= -f2; }

# 관리자 비밀번호 — 난수로 생성하여 작업 폴더의 파일에만 저장한다
admin_password_file() {
  local f="$E2E_WORK/admin-pass"
  if [ ! -s "$f" ]; then
    (umask 077; head -c 24 /dev/urandom | base64 | tr -d '/+=\n' | head -c 24 > "$f")
  fi
  printf '%s' "$f"
}

# 응답 파일을 설치 폴더(컨테이너의 /data/e2e/)에 배치한다. 이름·주소는 환경에 맞게 치환한다.
answers_place() {
  local src="$1" tmp
  tmp="$(mktemp)"
  sed -e "s/ws\.e2e\.example/$E2E_DOMAIN/g" -e "s/\"e2e\.example\"/\"$E2E_MAIL_DOMAIN\"/g" \
      -e "s/__E2E_ADDR__/$E2E_ADDR/g" "$src" > "$tmp"
  sudo mkdir -p "$E2E_HOST_DIR/e2e"
  sudo install -m 600 "$tmp" "$E2E_HOST_DIR/e2e/answers.json"
  rm -f "$tmp"
}

# 무인 설치: jw_apply <응답 파일> [jw apply 에 추가할 인자…]. 관리자 비밀번호는 env 파일로 전달한다.
jw_apply() {
  local src="$1"; shift
  answers_place "$src" || return 1
  local envf="$E2E_WORK/admin.env"
  (umask 077; printf 'JW_ADMIN_PASSWORD=%s\n' "$(cat "$(admin_password_file)")" > "$envf")
  docker exec --env-file "$envf" "$INSTALLER" jw apply --answers /data/e2e/answers.json "$@"
}

# ─── 마법사 API(8443) ───

WJAR="$E2E_WORK/jar-wizard"

# wapi <메서드> <경로> [본문 JSON]  → 본문을 출력하고, 상태 코드는 $E2E_WORK/wapi.code 에 기록
wapi() {
  local method="$1" path="$2" body="${3:-}"
  local args=(-sk -X "$method" -b "$WJAR" -c "$WJAR" -o "$E2E_WORK/wapi.out" -w '%{http_code}')
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
  curl "${args[@]}" "$WIZARD$path" > "$E2E_WORK/wapi.code"
  cat "$E2E_WORK/wapi.out"
}
wcode() { cat "$E2E_WORK/wapi.code"; }

wizard_login() {
  rm -f "$WJAR"
  wapi POST /api/session "{\"token\":\"$(installer_token)\"}" >/dev/null
  [ "$(wcode)" = 200 ]
}

# 적용 완료까지 대기한다(API). wait_apply_api [초]  → done 이면 0
wait_apply_api() {
  local limit="${1:-1800}" waited=0 st
  while [ "$waited" -lt "$limit" ]; do
    st="$(wapi GET /api/apply | json_get 'd["status"]')"
    # 완료 시 잠금되어 423 이 반환된다 — 이 경우 /api/state 로 확인한다
    if [ "$(wcode)" = 423 ]; then return 0; fi
    case "$st" in done) return 0 ;; failed) return 1 ;; esac
    sleep 3; waited=$((waited + 3))
  done
  return 2
}

# 적용 완료까지 대기한다(상태 파일). wait_apply_file [초]  → done 0, failed 1, 시간 초과 2
apply_status() { sudo cat "$E2E_HOST_DIR/state/apply.json" 2>/dev/null | json_get 'd["status"]'; }
apply_error()  { sudo cat "$E2E_HOST_DIR/state/apply.json" 2>/dev/null | json_get 'd["error"]'; }
wait_apply_file() {
  local limit="${1:-1800}" waited=0 st
  while [ "$waited" -lt "$limit" ]; do
    st="$(apply_status)"
    case "$st" in done) return 0 ;; failed) return 1 ;; esac
    sleep 3; waited=$((waited + 3))
  done
  return 2
}

# ─── 워크스페이스 ───

UJAR="$E2E_WORK/jar-ws"

# ws_curl <curl 인자…> — 접속 주소를 이 서버로 해석하여 접속한다(인증서 검증 생략)
ws_curl() { curl -sk --max-time 60 --resolve "$E2E_DOMAIN:443:$E2E_ADDR" --resolve "$E2E_DOMAIN:80:$E2E_ADDR" "$@"; }
ws_code() { ws_curl -o /dev/null -w '%{http_code}' "$@"; }

# ── 2단계 인증 ──
# 신규 설치(1.2.0 이상)는 관리자의 2단계 인증이 필수이다. 등록한 OTP 앱의 비밀키는 비밀번호 파일 옆의 `<비밀번호 파일>.totp` 에
# 저장하며, 화면 검수 스크립트(*.cjs)도 같은 위치에서 읽는다(PC 에서 실행하면 두 파일을 함께 복사한다).

# totp_code <비밀키 파일> — 현재의 6자리 코드
totp_code() {
  python3 -c 'import base64,hashlib,hmac,struct,sys,time
s=open(sys.argv[1]).read().strip(); k=base64.b32decode(s+"="*(-len(s)%8))
h=hmac.new(k,struct.pack(">Q",int(time.time())//30),hashlib.sha1).digest(); o=h[-1]&15
print("%06d" % ((struct.unpack(">I",h[o:o+4])[0]&0x7fffffff)%1000000))' "$1"
}

# auth_post <경로> <본문 파일> — 세션 쿠키를 갱신하고 본문을 $E2E_WORK/login.out 에 기록한다. 상태 코드를 출력하며,
# 요청 수 제한(429 — 2단계 확인은 분당 3회)이면 1분을 대기하고 다시 시도한다
auth_post() {
  local code i
  for i in 1 2 3; do
    code="$(ws_curl -b "$UJAR" -c "$UJAR" -o "$E2E_WORK/login.out" -w '%{http_code}' -H 'Content-Type: application/json' \
            -H "Origin: $WS" --data-binary "@$2" "$WS$1")"
    [ "$code" = 429 ] || break
    sleep 61
  done
  printf '%s' "$code"
}

# 비밀번호만으로 로그인한다(OTP 앱을 등록하지 않은 계정이면 세션이 발급되고, 등록한 계정이면 임시 토큰을 받는다).
# password_login [비밀번호 파일] → 상태 코드
password_login() {
  local passfile="${1:-$(admin_password_file)}" body="$E2E_WORK/login.json"
  (umask 077; python3 -c 'import json,sys; print(json.dumps({"username": sys.argv[1], "password": open(sys.argv[2]).read().strip()}))' \
      "${E2E_ADMIN:-admin}" "$passfile" > "$body")
  rm -f "$UJAR" "$UJAR.who"
  auth_post /api/auth/login "$body"
  rm -f "$body"
}

# OTP 앱을 등록한다(로그인한 상태에서). totp_enroll <비밀번호 파일>
totp_enroll() {
  local key="$1.totp" body="$E2E_WORK/login.json"
  printf '{}' > "$body"
  [ "$(auth_post /api/auth/2fa/setup "$body")" = 200 ] || return 1
  (umask 077; json_get 'd["secret"]' < "$E2E_WORK/login.out" > "$key")
  (umask 077; printf '{"secret":"%s","code":"%s"}' "$(cat "$key")" "$(totp_code "$key")" > "$body")
  local code; code="$(auth_post /api/auth/2fa/enable "$body")"
  rm -f "$body" "$E2E_WORK/login.out"
  [ "$code" = 200 ]
}

# 관리자 로그인 → 쿠키. ws_login [비밀번호 파일]
# 같은 계정의 세션이 유효하면 그대로 사용한다(2단계 확인의 요청 수 제한 때문이다). 새 로그인을 검증하려면 ws_login_fresh 를 사용한다.
# OTP 앱을 등록한 계정이면 코드를 입력하고, 정책에 따라 등록이 필요한 계정이면 등록한다.
ws_login() {
  local passfile="${1:-$(admin_password_file)}" who
  who="${E2E_ADMIN:-admin} $(sha256sum < "$passfile" | cut -c1-16)"
  if [ "$(cat "$UJAR.who" 2>/dev/null)" = "$who" ] && [ "$(ws_code -b "$UJAR" "$WS/api/auth/me")" = 200 ]; then return 0; fi
  ws_login_fresh "$passfile"
}
ws_login_fresh() {
  local passfile="${1:-$(admin_password_file)}" body="$E2E_WORK/login.json"
  [ "$(password_login "$passfile")" = 200 ] || return 1
  if [ "$(json_get 'd.get("requires_2fa")' < "$E2E_WORK/login.out")" = True ]; then
    [ -s "$passfile.totp" ] || return 1
    (umask 077; printf '{"temp_token":"%s","code":"%s"}' "$(json_get 'd["temp_token"]' < "$E2E_WORK/login.out")" \
        "$(totp_code "$passfile.totp")" > "$body")
    local code; code="$(auth_post /api/auth/2fa/verify "$body")"
    rm -f "$body"
    [ "$code" = 200 ] || return 1
  fi
  rm -f "$E2E_WORK/login.out"
  if [ "$(ws_api GET /api/auth/me | json_get 'd.get("totp_setup_required")')" = True ]; then
    totp_enroll "$passfile" || return 1
  fi
  printf '%s' "${E2E_ADMIN:-admin} $(sha256sum < "$passfile" | cut -c1-16)" > "$UJAR.who"
}

# 메일 앱용 비밀번호 파일 — OTP 앱을 등록한 계정은 비밀번호 뒤에 현재의 코드를 붙인다. 호출할 때마다 새로 작성한다
mail_password_file() {
  local passfile="${1:-$(admin_password_file)}" out="$E2E_WORK/mail-pass"
  (umask 077; cat "$passfile" > "$out"; [ -s "$passfile.totp" ] && totp_code "$passfile.totp" | tr -d '\n' >> "$out")
  printf '%s' "$out"
}

# 로그인 상태로 호출: ws_api <메서드> <경로> [본문 JSON]
ws_api() {
  local method="$1" path="$2" body="${3:-}"
  local args=(-X "$method" -b "$UJAR" -H "Origin: $WS")
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
  ws_curl "${args[@]}" "$WS$path"
}
ws_api_code() {
  local method="$1" path="$2" body="${3:-}"
  local args=(-X "$method" -b "$UJAR" -H "Origin: $WS" -o /dev/null -w '%{http_code}')
  [ -n "$body" ] && args+=(-H 'Content-Type: application/json' --data-binary "$body")
  ws_curl "${args[@]}" "$WS$path"
}

# 컨테이너 상태: running + (healthcheck 가 있으면) healthy
container_ready() {
  local st
  st="$(docker inspect --format '{{.State.Running}} {{if .State.Health}}{{.State.Health.Status}}{{end}}' "$1" 2>/dev/null)"
  [ "$st" = "true " ] || [ "$st" = "true healthy" ]
}
wait_ready() {
  local name="$1" limit="${2:-300}" waited=0
  while [ "$waited" -lt "$limit" ]; do
    container_ready "$name" && return 0
    sleep 3; waited=$((waited + 3))
  done
  return 1
}

env_value() { sudo grep -E "^$1=" "$E2E_HOST_DIR/stack/.env" | head -1 | cut -d= -f2- | sed -e "s/^'//" -e "s/'\$//"; }

# 호스트의 수신 대기 포트(도커가 게시한 것만): "25/tcp 80/tcp …"
published_ports() {
  docker ps --format '{{.Ports}}' | tr ',' '\n' | grep -- '->' | sed -E 's/^ *//' \
    | python3 -c '
import re,sys
out=set()
for line in sys.stdin:
    m=re.match(r"(\S+):(\d+)(?:-(\d+))?->\d+(?:-\d+)?/(tcp|udp)", line.strip())
    if not m: continue
    host,a,b,proto=m.groups()
    out.add((host, f"{a}-{b}" if b else a, proto))
for host,port,proto in sorted(out, key=lambda x:(int(x[1].split("-")[0]),x[2],x[0])):
    print(f"{host}:{port}/{proto}")'
}

# ─── 공통 확인 ───

# 기본 구성의 기동 여부 확인 — 시나리오마다 최초에 호출한다
check_core() {
  say "기본 구성"
  local c
  for c in ws-postgres ws-redis ws-backend ws-frontend-react ws-nginx; do
    check "컨테이너 $c 준비" wait_ready "$c" 180
  done
  expect "프런트 화면(/)" 200 "$(ws_code "$WS/")"
  contains "프런트 화면은 HTML" "<!doctype html>" "$(ws_curl "$WS/" | head -c 200)"
  expect "/api/health" 200 "$(ws_code "$WS/api/health")"
  check_first_login
  expect "로그인한 계정은 관리자" True "$(ws_api GET /api/auth/me | json_get 'd["is_admin"]')"
  # 설치 관리자로 구성한 설치 — 웹의 최초 관리자 생성은 차단되어 있다(관리자는 설치 관리자가 생성한다)
  expect "최초 설정 방식은 installer" installer "$(ws_curl "$WS/api/setup/status" | json_get 'd["setup_mode"]')"
  expect "첫 관리자 API 는 닫혀 있다(403)" 403 "$(first_admin_code)"
  expect "backend 로그에 설정 토큰이 없다" 0 "$(docker logs ws-backend 2>&1 | grep -c 'setup token:')"
  [ -n "${E2E_SKIP_NETWORK_CHECK:-}" ] || check_network
}

# 첫 관리자의 로그인 — 신규 설치는 2단계 인증이 필수이며, 등록 화면의 API 만 열린 상태에서 OTP 앱을 등록하면 관리 API 가 열린다.
# 이전 버전(E2E_NO_ADMIN_2FA=1)은 비밀번호만으로 로그인한다.
check_first_login() {
  if [ -n "${E2E_NO_ADMIN_2FA:-}" ]; then check "관리자 로그인" ws_login_fresh; return; fi
  if [ -s "$(admin_password_file).totp" ]; then check "관리자 로그인(비밀번호 + OTP 앱 코드)" ws_login_fresh; return; fi
  expect "관리자 로그인(비밀번호)" 200 "$(password_login)"
  expect "OTP 앱의 등록이 필요하다" True "$(ws_api GET /api/auth/me | json_get 'd["totp_setup_required"]')"
  expect "등록하기 전에는 관리 API 가 거부된다" 403 "$(ws_api_code GET /api/admin/users)"
  check "OTP 앱 등록" totp_enroll "$(admin_password_file)"
  expect "등록한 세션으로 관리 API 를 사용한다" 200 "$(ws_api_code GET /api/admin/users)"
  expect "신규 설치의 정책: 관리자 2단계 필수, 연속 실패 잠금" "admins True" \
    "$(ws_api GET /api/admin/settings/security-policy | json_get 'd["require_2fa"]+" "+str(d["lockout_enabled"])')"
  check "다시 로그인(비밀번호 + OTP 앱 코드)" ws_login_fresh
}

# 내부망 주소 — 설치 관리자는 예약 주소(호스트 번호 100), 연결된 컨테이너 간 주소 중복 없음
E2E_NET=just-workspace_workspace
net_address() { docker inspect --format "{{with index .NetworkSettings.Networks \"$E2E_NET\"}}{{.IPAddress}}{{end}}" "$1" 2>/dev/null; }
net_duplicates() {
  docker network inspect "$E2E_NET" --format '{{range .Containers}}{{println .IPv4Address}}{{end}}' | sed '/^$/d' | sort | uniq -d | tr '\n' ' '
}
check_network() {
  expect "설치 관리자의 내부망 주소는 예약 주소(100번)" 100 "$(net_address "$INSTALLER" | awk -F. '{print $4}')"
  expect "nginx 의 내부망 주소(2번)" 2 "$(net_address ws-nginx | awk -F. '{print $4}')"
  expect "내부망 주소 중복 없음" "" "$(net_duplicates)"
}

# 웹의 최초 관리자 생성을 호출한다(설치 관리자 설치에서는 항상 403) — 상태 코드 반환, 본문은 $E2E_WORK/first-admin.json
first_admin_code() {
  ws_curl -o "$E2E_WORK/first-admin.json" -w '%{http_code}' -H 'Content-Type: application/json' -H "Origin: $WS" \
    --data-binary '{"username":"intruder","password":"intruder-pass-12345","setup_token":"x"}' "$WS/api/setup/admin"
}

check_locked() {
  say "마법사 잠금"
  local st
  st="$(curl -sk "$WIZARD/api/state")"
  expect "/api/state phase" installed "$(printf '%s' "$st" | json_get 'd["phase"]')"
  expect "/api/state url" "$WS" "$(printf '%s' "$st" | json_get 'd["url"]')"
  expect "잠긴 뒤 답변 API" 423 "$(curl -sk -o /dev/null -w '%{http_code}' "$WIZARD/api/answers")"
  expect "잠긴 뒤 세션 발급" 423 "$(curl -sk -o /dev/null -w '%{http_code}' -X POST -H 'Content-Type: application/json' -d '{"token":"AAAAAAAAAAAA"}' "$WIZARD/api/session")"
}

# 파일 업로드 후 다운로드하여 동일 여부를 확인한다
check_files() {
  say "파일 올리기·내려받기"
  local up="$E2E_WORK/up.bin" down="$E2E_WORK/down.bin" name="e2e-$(date +%s).bin"
  head -c 300000 /dev/urandom > "$up"
  expect "올리기" 200 "$(ws_curl -b "$UJAR" -H "Origin: $WS" -o /dev/null -w '%{http_code}' -F "file=@$up;filename=$name" "$WS/api/files/upload?path=my/")"
  expect "다운로드" 200 "$(ws_curl -b "$UJAR" -o "$down" -w '%{http_code}' "$WS/api/files/download?path=my/$name")"
  check "올린 것과 내려받은 것이 같다" cmp "$up" "$down"
  E2E_LAST_UPLOAD="$name"
}

# 메모리·디스크 사용량을 출력한다(보고용)
report_usage() {
  say "사용량"
  docker stats --no-stream --format '{{.Name}}\t{{.MemUsage}}\t{{.CPUPerc}}' | sort
  free -m | sed -n 1,2p
  docker system df
  df -h / | tail -1
}

# ─── 마법사의 호출 순서대로 설치(API) ───
# api_install <응답 파일> — 토큰 → 상태 → 사전 점검 → 답변 → 접속 주소 확인 → 구역 → 요약 → 적용 → 진행 조회
api_install() {
  local src="$1" body="$E2E_WORK/answers-put.json"
  check "설치 토큰으로 세션 발급" wizard_login
  expect "GET /api/state phase" wizard "$(wapi GET /api/state | json_get 'd["phase"]')"

  local pre
  pre="$(wapi POST /api/preflight)"
  expect "POST /api/preflight" 200 "$(wcode)"
  expect "사전 점검 통과" True "$(printf '%s' "$pre" | json_get 'd["ok"]')"
  note "사전 점검: $(printf '%s' "$pre" | json_get '" ".join(i["id"]+"="+i["status"] for i in d["items"])')"

  answers_place "$src"
  (umask 077; sudo cat "$E2E_HOST_DIR/e2e/answers.json" | python3 -c 'import json,sys
d=json.load(sys.stdin); d.setdefault("admin",{})["password"]=open(sys.argv[1]).read().strip(); print(json.dumps(d))' \
      "$(admin_password_file)" > "$body")
  local put
  put="$(wapi PUT /api/answers "@$body")"
  rm -f "$body"
  expect "PUT /api/answers" 200 "$(wcode)"
  expect "답변 오류 없음" "[]" "$(printf '%s' "$put" | json_get 'd["errors"]')"
  expect "관리자 비밀번호는 응답에 없다" False "$(printf '%s' "$put" | json_get '"password" in d["answers"].get("admin",{})')"

  local dns
  dns="$(wapi POST /api/probe/dns '{}')"
  note "접속 주소 확인: $(printf '%s' "$dns" | json_get 'd["status"]')"
  check "접속 주소 확인 응답" test "$(wcode)" = 200
  wapi GET /api/zones >/dev/null; expect "GET /api/zones" 200 "$(wcode)"

  local sum
  sum="$(wapi GET /api/summary)"
  expect "GET /api/summary ready" True "$(printf '%s' "$sum" | json_get 'd["ready"]')"
  E2E_SUMMARY_PORTS="$(printf '%s' "$sum" | json_get '" ".join(d["ports"])')"
  E2E_SUMMARY_STEPS="$(printf '%s' "$sum" | json_get '" ".join(d["steps"])')"
  note "여는 포트: $E2E_SUMMARY_PORTS"
  note "단계: $E2E_SUMMARY_STEPS"

  wapi POST /api/apply >/dev/null
  expect "POST /api/apply" 202 "$(wcode)"
  wapi POST /api/apply >/dev/null
  expect "돌고 있을 때 다시 시작하면 409" 409 "$(wcode)"
  local t0; t0=$(date +%s)
  wait_apply_api 2400
  local rc=$?
  E2E_APPLY_SECONDS=$(( $(date +%s) - t0 ))
  if [ "$rc" = 0 ]; then ok "적용 완료(${E2E_APPLY_SECONDS}초)"; else bad "적용 — $(apply_error)"; fi
  return $rc
}

# 응답 파일 + jw apply (무인)
file_install() {
  local src="$1" t0 rc
  t0=$(date +%s)
  jw_apply "$src"
  rc=$?
  E2E_APPLY_SECONDS=$(( $(date +%s) - t0 ))
  if [ "$rc" = 0 ]; then ok "jw apply 완료(${E2E_APPLY_SECONDS}초)"; else bad "jw apply — $(apply_error)"; fi
  E2E_SUMMARY_PORTS=""
  return $rc
}

# install <file|api> <응답 파일>
install() {
  say "설치 ($1) — $(basename "$2")"
  if [ "$1" = api ]; then api_install "$2"; else file_install "$2"; fi
}

step_seconds() {
  sudo cat "$E2E_HOST_DIR/state/apply.json" | python3 -c '
import json,sys,datetime as dt
d=json.load(sys.stdin)
p=lambda s: dt.datetime.fromisoformat(s.replace("Z","+00:00"))
for s in d["steps"]:
    if s.get("started_at") and s.get("finished_at"):
        print("   %-9s %-7s %d초" % (s["id"], s["status"], (p(s["finished_at"])-p(s["started_at"])).total_seconds()))'
}

# ─── 내부 API(8444) — backend 의 호출 방식과 동일 ───
# backend 컨테이너 내에서, backend 가 전달받은 JW_INSTALLER_URL·JW_INSTALLER_KEY 로 호출한다.
# internal_api <메서드> <경로> [본문 JSON]  → "<상태 코드> <본문>".  E2E_KEY 지정 시 해당 키로 호출한다.
internal_api() {
  docker exec -i -e E2E_METHOD="$1" -e E2E_PATH="$2" -e E2E_BODY="${3:-}" ${E2E_KEY:+-e "E2E_KEY=$E2E_KEY"} \
    ws-backend python - < "$E2E_ROOT/internal-call.py"
}

# 구역 작업 완료까지 대기한다: wait_job <작업 id> [초] → done 0 / failed 1 / 시간 초과 2
# (활성화·비활성화 시 backend 가 재기동되므로 진행은 상태 파일로 확인한다)
job_field() { sudo cat "$E2E_HOST_DIR/state/jobs.json" 2>/dev/null | E2E_JOB="$1" json_get "d[__import__('os').environ['E2E_JOB']]$2"; }
wait_job() {
  local id="$1" limit="${2:-900}" waited=0 st
  while [ "$waited" -lt "$limit" ]; do
    st="$(job_field "$id" '["status"]')"
    case "$st" in done) return 0 ;; failed) return 1 ;; esac
    sleep 3; waited=$((waited + 3))
  done
  return 2
}

# ─── 실패·재시도 시나리오용 ───

# 세션 → 사전 점검 → 답변 → 접속 주소 확인까지 수행(적용은 시작하지 않는다). api_prepare <응답 파일>
api_prepare() {
  local src="$1" body="$E2E_WORK/answers-put.json"
  wizard_login || return 1
  wapi POST /api/preflight >/dev/null
  answers_place "$src"
  (umask 077; sudo cat "$E2E_HOST_DIR/e2e/answers.json" | python3 -c 'import json,sys
d=json.load(sys.stdin); d.setdefault("admin",{})["password"]=open(sys.argv[1]).read().strip(); print(json.dumps(d))' \
      "$(admin_password_file)" > "$body")
  wapi PUT /api/answers "@$body" >/dev/null
  local code; code="$(wcode)"
  rm -f "$body"
  [ "$code" = 200 ] || return 1
  wapi POST /api/probe/dns '{}' >/dev/null
  [ "$(wapi GET /api/summary | json_get 'd["ready"]')" = True ]
}

# 적용 상태에서 값 하나 추출: apply_get '<식 — d 가 GET /api/apply 응답>'
apply_get() { wapi GET /api/apply | json_get "$1"; }

# 현재 단계가 <단계> 가 될 때까지(또는 종료될 때까지) 대기한다
wait_step() {
  local step="$1" limit="${2:-600}" waited=0 cur st
  while [ "$waited" -lt "$limit" ]; do
    st="$(sudo cat "$E2E_HOST_DIR/state/apply.json" 2>/dev/null | json_get 'd["status"]')"
    cur="$(sudo cat "$E2E_HOST_DIR/state/apply.json" 2>/dev/null | json_get 'd["current"]')"
    [ "$cur" = "$step" ] && [ "$st" = running ] && return 0
    case "$st" in done|failed) return 1 ;; esac
    sleep 1; waited=$((waited + 1))
  done
  return 2
}

installer_wait_up() {
  local i
  for i in $(seq 1 40); do curl -sk -o /dev/null "$WIZARD/healthz" && return 0; sleep 1; done
  return 1
}
