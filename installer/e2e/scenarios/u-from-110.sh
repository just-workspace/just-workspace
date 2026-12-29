#!/usr/bin/env bash
# U 1.1.0 에서 업데이트 — 1.1.0 으로 설치하고 데이터를 입력한 서버를 현재 소스의 빌드로 업데이트한다.
# 사용: u-from-110.sh [단계…]     인자가 없으면 전 단계(install failed update restore again down)
#
#   install   1.1.0 설치(전체 프리셋 + SSO·LDAP), 데이터 입력, 업데이트 전 상태 기록
#   failed    마지막 확인 단계에서 실패하는 릴리스로 업데이트 → 자동 롤백(모든 이미지·DB·설치 관리자가 1.1.0 으로 복귀)
#   update    현재 소스의 릴리스로 업데이트 → 로그인·메일·파일·채팅·일정·Git·관리 화면·데이터 보존·기본값 유지
#   restore   복원 지점으로 1.1.0 복원 → 1.1.0 의 화면과 데이터
#   again     다시 업데이트
#   down      모의 릴리스 환경 종료
#
# 준비: 현재 소스의 이미지(build-images.sh)와 1.1.0 의 이미지. 1.1.0 은 remote.sh push-old 로 전송한 소스(E2E_OLD_SRC)에서
# 빌드하며, 서버에 이미 있으면(localhost/just-workspace-backend:1.1.0) 생략한다.
# 환경변수(선택): E2E_OLD_VERSION(기본 1.1.0) · E2E_OLD_SRC(기본 <원격 폴더>-old) · E2E_BAD_VERSION(기본 1.1.9)
. "$(dirname "$0")/../lib.sh"
. "$(dirname "$0")/../update-lib.sh"

OLD="${E2E_OLD_VERSION:-1.1.0}"
OLD_SRC="${E2E_OLD_SRC:-$E2E_REPO-old}"
BAD="${E2E_BAD_VERSION:-1.1.9}"          # OLD 보다 높고 현재 소스의 버전보다 낮은 번호
NEW="$E2E_VERSION"
ZONES='["mail", "chat", "calendar", "docs", "meetings", "git", "ai", "sso"]'
ADMIN_MAIL="admin@$E2E_MAIL_DOMAIN"
STATE="$E2E_WORK/u110.env"
psql_ws() { docker exec ws-postgres psql -U workspace -d "${2:-workspace}" -Atc "$1"; }
setting() { psql_ws "SELECT value FROM system_settings WHERE key = '$1'"; }
imap() { python3 "$E2E_ROOT/imap-check.py" 127.0.0.1 "$@"; }
gitea_api() { docker exec ws-backend python -c '
import json, os, sys, urllib.request
m, p, b = sys.argv[1:4]
r = urllib.request.Request(os.environ["GITEA_URL"] + "/api/v1" + p, method=m, data=b.encode() if b else None,
                           headers={"Authorization": "token " + os.environ["GITEA_TOKEN"], "Content-Type": "application/json"})
print(urllib.request.urlopen(r, timeout=30).read().decode())' "$1" "$2" "${3:-}"; }
smtp_rcpt() { python3 - "$1" <<'PY'
import smtplib, sys
s = smtplib.SMTP("127.0.0.1", 25, timeout=30); s.ehlo("mx.example.net"); s.mail(""); print(s.rcpt(sys.argv[1])[0]); s.quit()
PY
}
all_ready() {
  local c
  for c in postgres redis backend frontend-react nginx mailserver onlyoffice livekit gitea searxng docconv sandbox sso ldap; do
    check "컨테이너 ws-$c 준비" wait_ready "ws-$c" 300
  done
}
# 실행 중인 컨테이너의 이미지(이름 → 이미지 id) — 롤백·복원 후에 업데이트 전과 같은지 비교한다
images_now() { docker ps --filter name='^ws-' --format '{{.Names}}' | sort | xargs -r docker inspect --format '{{.Name}} {{.Image}}'; }

wait_channel_publish() {     # 릴리스 하나를 빌드하여 stable 로 게시한다: <버전> <manifest 의 스키마 버전>
  check "$1 이미지·다이제스트" rel_build "$1" base
  check "$1 manifest" rel_manifest "$1" "$2" --min-upgrade-from "$OLD"
  check "$1 게시(stable)" rel_publish "$1" stable
}

run_update() {               # run_update <버전> → JOB
  expect "받을 버전" update "$(check_now)"
  expect "available.version" "$1" "$(iapi GET /status | json_get 'd["available"]["version"]')"
  probe_start "u110-$1"
  JOB="$(iapi POST /apply "{\"target\":\"$1\",\"start\":\"now\",\"actor\":{\"id\":\"e2e\",\"name\":\"검수\"}}" | json_get 'd.get("id") or d')"
  note "작업 $JOB"
  check "작업 종료" wait_ujob "$JOB" 3000
  sleep 5; probe_stop
  note "단계: $(ujob_steps "$JOB")"
}
job_log_on_failure() { [ "$(ujob "$1" 'd["status"]')" = done ] || { note "오류: $(ujob "$1" 'd.get("error")')"; sudo tail -40 "$E2E_HOST_DIR/state/update/jobs/$1.log"; }; }

# 두 버전 모두에서 확인하는 데이터
check_everything() {
  local label="$1" found="" i
  . "$E2E_WORK/seed.env"; . "$STATE"
  check_data "$label"
  contains "[$label] 일정" "1.1.0 일정" "$(ws_api GET '/api/calendar/events?start=2030-01-01T00:00:00Z&end=2030-01-31T00:00:00Z')"
  expect "[$label] Git 저장소의 파일" "from-1.1.0" "$(gitea_api GET /repos/jw-admin/e2e-upgrade/contents/README.md | json_get '__import__("base64").b64decode(d["content"]).decode().strip()')"
  expect "[$label] Git 화면 경로(/git/)" 200 "$(ws_code -L "$WS/git/api/healthz")"
  check "[$label] 사용자의 비밀번호로 IMAP 로그인" imap "e2euser@$E2E_MAIL_DOMAIN" "$E2E_WORK/user-pass" login
  check "[$label] 공용 사서함의 비밀번호로 IMAP 로그인" imap "shared@$E2E_MAIL_DOMAIN" "$E2E_WORK/shared-pass" login
  local subject="e2e-alias-$(date +%s)-$RANDOM"
  expect "[$label] 별칭으로 메일 발송" True "$(ws_api POST /api/mail/send "{\"to\":[{\"email\":\"team@$E2E_MAIL_DOMAIN\",\"name\":\"t\"}],\"subject\":\"$subject\",\"text_body\":\"hello\"}" | json_get 'd["ok"]')"
  for i in $(seq 1 20); do found="$(imap "shared@$E2E_MAIL_DOMAIN" "$E2E_WORK/shared-pass" find "$subject" 2>/dev/null)" && break; sleep 2; done
  contains "[$label] 별칭의 대상 사서함에 도착" "From:" "$found"
  expect "[$label] 사용자·공용 사서함은 수신한다" "250 250" "$(smtp_rcpt "e2euser@$E2E_MAIL_DOMAIN") $(smtp_rcpt "shared@$E2E_MAIL_DOMAIN")"
  expect "[$label] 없는 주소는 수신을 거부한다" 550 "$(smtp_rcpt "nobody-$RANDOM@$E2E_MAIL_DOMAIN")"
  check "[$label] 문서 편집기" test "$(ws_curl "$WS/onlyoffice/healthcheck")" = true
  expect "[$label] LiveKit 신호 경로" 401 "$(ws_code "$WS/livekit/rtc/validate")"
  expect "[$label] /sso/health" 200 "$(ws_code "$WS/sso/health")"
  expect "[$label] 직접 추가한 변수" 90 "$(env_value MAIL_POLL_INTERVAL)"
  expect "[$label] 암호화 키·설치 id" "$KEEP_KEYS" "$(printf '%s %s' "$(env_value SECRET_KEY)" "$(env_value JW_INSTALL_ID)" | sha256sum | cut -c1-16)"
}

stage_install() {
  e2e_reset
  rel_env_down; rm -rf "$REL"; rel_env_up
  if ! docker image inspect "localhost/just-workspace-backend:$OLD" "just-workspace-installer:$OLD" >/dev/null 2>&1; then
    say "$OLD 이미지를 소스에서 빌드 — $OLD_SRC"
    expect "소스의 버전" "$OLD" "$(tr -d '[:space:]' < "$OLD_SRC/VERSION")"
    check "$OLD 이미지 빌드" bash "$OLD_SRC/installer/e2e/build-images.sh"
  fi
  say "$OLD 설치"
  E2E_INSTALLER_IMAGE="just-workspace-installer:$OLD"
  check "설치 관리자 기동($OLD)" installer_start -e "JW_UPDATE_CHANNEL_URL=$CHANNEL_URL" -e "JW_INSTALLER_VERSION=$OLD"
  install file "$E2E_ROOT/answers/full-sso.json" || finish
  expect "설치된 버전" "$OLD" "$(env_value JW_VERSION)"
  E2E_NO_ADMIN_2FA=1 check_core
  all_ready
  sudo mkdir -p "$E2E_HOST_DIR/state/update/keys"
  sudo cp "$REL/keys/release.pub" "$E2E_HOST_DIR/state/update/keys/release.pub"

  say "$OLD 에 데이터 입력"
  seed_data
  (umask 077; printf 'Aa1!%s' "$(head -c 18 /dev/urandom | base64 | tr -d '/+=\n')" > "$E2E_WORK/user-pass"; head -c 18 /dev/urandom | base64 | tr -d '/+=\n' > "$E2E_WORK/shared-pass")
  # seed_data 가 가입시킨 사용자의 비밀번호를 알 수 있는 값으로 재설정하고 승인한다
  local uid hash; uid="$(ws_api GET '/api/admin/users?limit=200' | json_get '[u["id"] for u in d if u["username"]=="e2euser"][0]')"
  expect "사용자 승인" 200 "$(ws_api_code POST "/api/admin/users/$uid/approve")"
  hash="$(docker exec -i ws-backend python -c 'import sys; from app.auth.password import hash_password; print(hash_password(sys.stdin.read()))' < "$E2E_WORK/user-pass")"
  psql_ws "UPDATE users SET password_hash = '$hash', email_verified = true WHERE id = '$uid'" >/dev/null
  # 관리자가 메일 서버에 직접 만든 공용 사서함과 별칭
  docker exec ws-mailserver setup email add "shared@$E2E_MAIL_DOMAIN" "$(cat "$E2E_WORK/shared-pass")" >/dev/null 2>&1
  docker exec ws-mailserver setup alias add "team@$E2E_MAIL_DOMAIN" "shared@$E2E_MAIL_DOMAIN" >/dev/null 2>&1
  local cal; cal="$(ws_api GET /api/calendar/calendars | json_get 'd["calendars"][0]["id"]')"
  contains "일정 만들기" "1.1.0 일정" "$(ws_api POST /api/calendar/events "{\"calendar_id\":\"$cal\",\"title\":\"1.1.0 일정\",\"start\":\"2030-01-02T01:00:00Z\",\"end\":\"2030-01-02T02:00:00Z\"}")"
  gitea_api POST /admin/users/jw-admin/repos '{"name":"e2e-upgrade","private":true}' >/dev/null
  contains "Git 저장소와 파일" "README.md" "$(gitea_api POST /repos/jw-admin/e2e-upgrade/contents/README.md "{\"message\":\"m\",\"content\":\"$(printf 'from-1.1.0' | base64)\"}")"
  sleep 12        # 메일 서버가 계정 파일의 변경을 반영하는 시간
  # docs/CONFIG.md 의 "수동" 변수를 직접 추가한 설치
  echo 'MAIL_POLL_INTERVAL=90' | sudo tee -a "$E2E_HOST_DIR/stack/.env" >/dev/null
  images_now > "$E2E_WORK/u110-images"
  printf 'KEEP_KEYS=%q\nUSERS=%q\nNETID=%q\n' "$(printf '%s %s' "$(env_value SECRET_KEY)" "$(env_value JW_INSTALL_ID)" | sha256sum | cut -c1-16)" \
    "$(psql_ws 'SELECT count(*) FROM users')" "$(docker network inspect --format '{{.Id}}' "$E2E_NET")" > "$STATE"
  check_everything "업데이트 전"
  note "업데이트 전 스키마 $(db_schema), Gitea DB $(psql_ws 'SELECT version FROM version' gitea)"
}

stage_failed() {
  say "모든 이미지를 교체한 뒤 실패하는 업데이트 $OLD → $BAD"
  # manifest 의 스키마 번호를 실제보다 1 크게 기재한다 — 새 설치 관리자의 마지막 확인(verify)이 불일치로 실패한다
  wait_channel_publish "$BAD" "$S1"
  ws_login
  run_update "$BAD"
  expect "업데이트 작업" "failed verify schema_mismatch" "$(ujob "$JOB" '" ".join([d["status"],d["error"]["step"],d["error"]["cause"]])')"
  local rb; rb="$(ujob "$JOB" 'd["rollback_job"]')"
  expect "자동 롤백" "done $BAD $OLD" "$(ujob "$rb" '" ".join([d["status"],d["from_version"],d["target_version"]])')"
  note "롤백 단계: $(ujob_steps "$rb")"; job_log_on_failure "$rb"
  check_old "자동 롤백 뒤"
}

check_old() {      # 1.1.0 으로 복귀한 상태
  installer_wait_up
  all_ready
  expect "설치 관리자 버전" "$OLD" "$(installer_version)"
  expect "/api/health 버전" "$OLD" "$(ws_login >/dev/null; health_version)"
  expect "스키마" 5 "$(db_schema)"
  expect "모든 컨테이너의 이미지가 업데이트 전과 같다" "" "$(images_now | diff - "$E2E_WORK/u110-images" | grep '^[<>]')"
  check "비밀번호만으로 로그인" ws_login_fresh
  check_everything "$1"
}

stage_update() {
  say "현재 소스로 업데이트 $OLD → $NEW"
  wait_channel_publish "$NEW" "$S0"
  ws_login
  run_update "$NEW"
  check_new "업데이트 뒤"
}

check_new() {
  expect "작업 상태" done "$(ujob "$JOB" 'd["status"]')"; job_log_on_failure "$JOB"
  installer_wait_up
  all_ready
  expect "설치 관리자 버전" "$NEW" "$(installer_version)"
  check "세션 유지(다시 로그인하지 않음)" test "$(ws_api_code GET /api/auth/me)" = 200
  check "기존 관리자는 비밀번호만으로 로그인한다" ws_login_fresh
  check "OTP 앱을 등록하지 않았다" test ! -e "$(admin_password_file).totp"
  expect "/api/health 버전" "$NEW" "$(health_version)"
  expect "스키마 5 → $S0" "$S0" "$(db_schema)"
  expect "/api/health 의 zones" "$ZONES" "$(ws_curl "$WS/api/health" | json_get 'd["zones"]')"

  say "기존 설치의 기본값은 바뀌지 않는다"
  expect "2단계 인증 필수 정책은 기록되지 않았다" "" "$(setting auth.require_2fa)"
  expect "연속 실패 잠금의 설정도 그대로다" "" "$(setting auth.lockout_enabled)"
  expect "메일 디렉터리는 계정 파일 방식(.env)" off "$(env_value MAIL_DIRECTORY_MODE)"
  expect "메일 서버가 적용한 방식" off "$(docker exec ws-mailserver cat /etc/ws-mail-directory-mode)"
  check_everything "$1"

  say "새 구성이 빠짐없이 적용되었다"
  local want have c
  # 새 compose 의 이미지 = 실행 중인 컨테이너의 이미지
  have="$(docker exec "$INSTALLER" python -c "
from app import api, paths
import json
svc = api.build_services(paths.from_env())
print(json.dumps(json.loads(svc.docker.compose('config', '--format', 'json').out)['services']))")"
  for c in $(printf '%s' "$have" | json_get '" ".join(sorted(d))'); do
    [ "$c" = certbot ] && continue
    want="$(printf '%s' "$have" | E2E_C="$c" json_get 'd[__import__("os").environ["E2E_C"]]["image"]')"
    expect "ws-$c 의 이미지" "$want" "$(docker inspect --format '{{.Config.Image}}' "ws-$c" 2>/dev/null)"
  done
  expect "이전 compose 의 이미지를 사용하는 컨테이너 없음" "" "$(docker ps --format '{{.Names}} {{.Image}}' | grep ":$OLD\$")"
  expect "compose 에 없는 컨테이너 없음" "" "$(docker ps --filter label=com.docker.compose.project=just-workspace --format '{{.Label "com.docker.compose.service"}}' | sort | comm -23 - <(printf '%s' "$have" | json_get '"\n".join(sorted(d))'))"
  for c in nginx/nginx.conf mailserver/config/mail-directory.py mailserver/config/rspamd-lua/ws_sender_match.lua mailserver/config/user-patches.sh mailserver/config/auth-workspace.lua; do
    check "스택 파일 $c 는 새 버전의 것이다" sudo cmp -s "$E2E_REPO/$c" "$E2E_HOST_DIR/stack/$c"
  done
  contains "nginx 가 새 설정으로 동작한다(묶음 파일 경로)" "bundles" "$(docker exec ws-nginx nginx -T 2>/dev/null)"
  check "메일 서버의 발신자 검사가 적용되었다" bash -c "docker exec ws-mailserver postconf mua_sender_restrictions | grep -q reject_authenticated_sender_login_mismatch"
  expect "MCP 통합 주소" 401 "$(ws_code "$WS/api/mcp")"
  check_network
  . "$STATE"
  expect "내부망은 재생성되지 않았다" "$NETID" "$(docker network inspect --format '{{.Id}}' "$E2E_NET")"
  expect "사용자 수" "$USERS" "$(psql_ws 'SELECT count(*) FROM users')"

  say "관리 화면의 API 와 화면"
  for c in /api/admin/users /api/admin/groups /api/admin/settings/security-policy /api/admin/storage/usage /api/admin/system/zones \
           /api/admin/system/cert /api/admin/system/update/status /api/platform/modules /api/admin/auth/idp /api/admin/sso/apps /api/admin/backup; do
    expect "GET $c" 200 "$(ws_api_code GET "$c")"
  done
  for c in / /mail /chat /files /admin/dashboard /admin/security/policy /admin/update; do expect "화면 $c" 200 "$(ws_code -b "$UJAR" "$WS$c")"; done
  note "조치가 필요한 설정: $(docker exec ws-backend python -m app.cli check-config --json | tail -1 | json_get '[i["key"] for i in d]')"
  note "작업의 주의: $(ujob "$JOB" '[w["key"] for s in d["steps"] for w in (s.get("detail") or {}).get("warnings", [])]')"
  check "감사 기록의 해시 체인" docker exec ws-backend python -m app.cli verify-audit
  expect "backend 로그에 처리되지 않은 예외 없음" 0 "$(docker logs ws-backend 2>&1 | grep -c 'Traceback (most recent call last)')"
  contains "복원 지점" "pre-update $OLD" "$(iapi GET /restore-points | json_get '" ".join(p["kind"]+" "+p["version"] for p in d["points"])')"
}

stage_restore() {
  say "복원 지점으로 $OLD 복원"
  # 새 버전의 Redis 가 기준 파일을 다시 쓴 상태 — 이전 버전은 이 형식을 읽지 못한다(docs/data-safety.md 5절). 장기간 사용한 서버를 모사한다
  docker exec ws-redis redis-cli bgrewriteaof >/dev/null; sleep 3
  contains "새 버전의 Redis 가 RDB 형식의 기준 파일을 작성했다" ".base.rdb" "$(docker exec ws-redis ls /data/appendonlydir)"
  local point
  point="$(iapi GET /restore-points | json_get "[p['id'] for p in d['points'] if p['version']=='$OLD'][0]")"
  JOB="$(iapi POST /restore "{\"point\":\"$point\",\"start\":\"now\",\"actor\":{\"id\":\"e2e\",\"name\":\"검수\"}}" | json_get 'd.get("id") or d')"
  check "복원 작업 종료" wait_ujob "$JOB" 3000
  expect "작업" "restore done" "$(ujob "$JOB" 'd["kind"]+" "+d["status"]')"; job_log_on_failure "$JOB"
  contains "Redis 의 데이터를 이전 버전의 형식으로 다시 기록했다" "Redis 의 데이터를 다시 기록했습니다" "$(sudo cat "$E2E_HOST_DIR/state/update/jobs/$JOB.log")"
  check_old "복원 뒤"
}

stage_again() {
  say "다시 업데이트 $OLD → $NEW"
  ws_login
  run_update "$NEW"
  check_new "두 번째 업데이트 뒤"
  report_usage
}

stage_down() { rel_env_down; }

[ $# -gt 0 ] || set -- install failed update restore again down
for stage in "$@"; do
  type "stage_$stage" >/dev/null 2>&1 || { echo "모르는 단계: $stage" >&2; exit 2; }
  "stage_$stage"
done
finish
