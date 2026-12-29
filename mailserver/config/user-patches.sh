#!/bin/bash
# DMS user-patches.sh — runs AFTER all DMS setup scripts
# PERMIT_DOCKER=none clears mynetworks entirely; restore localhost only
postconf "mynetworks = 127.0.0.0/8 [::1]/128"

# 외부 메일 앱(삼성 메일 등)이 Message-ID/Date 없이 submission 하면 그대로 발송되어
# 수신 측에서 MISSING_MID 로 스팸 점수가 상승한다 → postfix 가 누락 헤더를 자동 보강(submission 표준).
postconf "always_add_missing_headers = yes"

# ── Docker Desktop SNAT 대응: policyd-spf 오거부 방지 ──
# Docker Desktop(Windows)은 인바운드 소스 IP 를 게이트웨이(172.28.0.1)로 SNAT 한다.
# 그 결과 모든 외부 수신 메일의 client-ip 가 172.28.0.1 로 표시되어, policyd-spf 가 발신 도메인
# SPF 를 172.28.0.1 기준으로 검사 → MS365 등 '-all'(hardfail) 도메인 메일이 오거부된다
# (예: MS365 도메인 답장이 550 SPF fail 로 반송). 실제 IP 를 확인할 수 없어 SPF 판정이 무의미하므로
# 도커 사설 대역을 skip_addresses 에 추가해 SPF 검사를 생략한다(스팸 판정은 rspamd 가 계속 수행).
SPF_CONF=/etc/postfix-policyd-spf-python/policyd-spf.conf
if [ -f "$SPF_CONF" ]; then
  if grep -q '^skip_addresses' "$SPF_CONF"; then
    grep -q '172.16.0.0/12' "$SPF_CONF" || sed -i 's#^skip_addresses.*#&,172.16.0.0/12#' "$SPF_CONF"
  else
    echo 'skip_addresses = 127.0.0.0/8,::ffff:127.0.0.0/104,::1,172.16.0.0/12' >> "$SPF_CONF"
  fi
fi

# ── 메일 디렉터리 ──
# MAIL_DIRECTORY_MODE 는 메일 사용자와 주소를 조회하는 위치이다(docs/operate.md "메일 디렉터리").
#   off(기본값): 계정 파일(postfix-accounts.cf, postfix-virtual.cf)
#   on         : 워크스페이스 백엔드. 계정 파일은 삭제하지 않는다 — DMS 의 기동 조건이며 off 로 되돌리면 다시 사용한다
MD_MODE=off
MD_SRC=/tmp/docker-mailserver/mail-directory.py
if [ "${MAIL_DIRECTORY_MODE:-off}" = "on" ]; then
  if [ -n "${INTERNAL_API_KEY:-}" ] && [ -f "$MD_SRC" ] && grep -q '__DIRECTORY_MODE__' /tmp/docker-mailserver/auth-workspace.lua 2>/dev/null; then
    MD_MODE=on
  else
    echo "mail-directory: INTERNAL_API_KEY 또는 설정 파일이 없어 계정 파일 방식(off)으로 동작합니다" >&2
  fi
fi

# ── 워크스페이스 비밀번호를 메일 비밀번호로 사용 ──
#
# dovecot 이 로그인마다 백엔드에 검증을 요청한다. 비밀번호가 한 곳에만 존재하므로
# 동기화 대상이 없다. 스크립트 본문은 auth-workspace.lua 에 있다 —
# 여기에 heredoc 으로 삽입하면 lua 의 이스케이프가 셸을 거치며 손상된다.
#
# SQL passdb 로 postgres 를 직접 조회하는 방식은 불가하다: docker-mailserver v16
# 이미지에 dovecot 의 pgsql 드라이버가 없다(dovecot-auth-lua, dovecot-ldap 만 포함).
LUA_SRC=/tmp/docker-mailserver/auth-workspace.lua
if [ -n "${INTERNAL_API_KEY:-}" ] && [ -f "$LUA_SRC" ]; then
  sed -e "s|__INTERNAL_KEY__|${INTERNAL_API_KEY}|" -e "s|__DIRECTORY_MODE__|${MD_MODE}|" "$LUA_SRC" > /etc/dovecot/auth-workspace.lua
  chmod 600 /etc/dovecot/auth-workspace.lua

  # 계정 파일로 넘기는 경우는 lua 가 NEXT 로 반환한다(백엔드 무응답, 워크스페이스 사용자가 아닌 사서함 등).
  # 거부·일시 오류는 여기서 종료한다 — 계정 파일에도 동일 비밀번호가 있어 넘기면 정지·잠금이 우회된다.
  cat > /etc/dovecot/conf.d/auth-workspace.conf.ext <<'EOF'
passdb lua {
  lua_file = /etc/dovecot/auth-workspace.lua
  result_failure      = return-fail
  result_internalfail = return-fail
}
EOF

  if [ "$MD_MODE" = "on" ]; then
    # 캐시를 사용하지 않는다. 비밀번호 변경과 정지를 즉시 반영해야 하며, userdb 캐시의 키는 서비스를 구분하지 않아 배달(lmtp)의
    # 판정이 정지 사용자의 웹메일 로그인에 재사용된다
    cat > /etc/dovecot/conf.d/auth-workspace.conf.ext <<'EOF'
passdb lua {
  lua_file = /etc/dovecot/auth-workspace.lua
  use_cache = no
}

userdb lua {
  lua_file = /etc/dovecot/auth-workspace.lua
  use_cache = no
}
EOF
    # 계정 파일의 passdb·userdb 를 제외한다. 주석으로 바꾸지 않고 줄을 삭제한다 — DMS 의 변경 감지기(helpers/accounts.sh)가
    # 계정 파일이 변경될 때마다 이 줄의 주석을 해제하여 계정 파일의 비밀번호가 다시 유효해진다
    sed -i '/!include auth-passwdfile\.inc/d' /etc/dovecot/conf.d/10-auth.conf
  fi

  # include 순서가 passdb 순서와 동일하다. 워크스페이스 비밀번호를 먼저 검사한다.
  if ! grep -q 'auth-workspace.conf.ext' /etc/dovecot/conf.d/10-auth.conf; then
    sed -i '1i !include auth-workspace.conf.ext' /etc/dovecot/conf.d/10-auth.conf
  fi
fi

if [ "$MD_MODE" = "on" ]; then
  install -m 0755 "$MD_SRC" /usr/local/bin/mail-directory
  cat > /etc/supervisor/conf.d/mail-directory.conf <<'EOF'
[program:mail-directory]
startsecs=1
stopwaitsecs=10
autostart=true
autorestart=true
stdout_logfile=/var/log/supervisor/%(program_name)s.log
stderr_logfile=/var/log/supervisor/%(program_name)s.log
command=/usr/bin/python3 /usr/local/bin/mail-directory
EOF
  supervisorctl reread >/dev/null 2>&1 || true
  supervisorctl add mail-directory >/dev/null 2>&1 || supervisorctl start mail-directory >/dev/null 2>&1 || true

  MD_MAP=socketmap:inet:127.0.0.1:10100
  postconf "virtual_mailbox_domains = $MD_MAP:domain"
  postconf "virtual_mailbox_maps = $MD_MAP:mailbox"
  # 정규식 별칭(postfix-regexp.cf)은 디렉터리로 옮기지 않으므로 계속 사용한다
  MD_ALIAS="$MD_MAP:alias"
  [ -s /tmp/docker-mailserver/postfix-regexp.cf ] && MD_ALIAS="$MD_ALIAS pcre:/etc/postfix/regexp"
  postconf "virtual_alias_maps = $MD_ALIAS"
fi
echo "$MD_MODE" > /etc/ws-mail-directory-mode

# ── 제출(587/465) 발신자 사칭 방지 ──
# 인증 사용자는 본인 로그인이 소유한 발신 주소(MAIL FROM)로만 발송한다. 소유 판정은 계정 파일 방식에 맞춘다:
#   본인 주소(태그 주소 user+tag@ 포함), 별칭(setup alias, postfix-virtual.cf)의 대상 사서함, 시스템 발신 로그인.
# DMS 의 SPOOF_PROTECTION=1 은 첫 번째로 일치한 표만 사용하여 별칭이 있는 사서함이 본인 주소로 발송하지 못하고,
# 태그 주소도 거부하므로 표를 합산(unionmap)하여 직접 지정한다.
# 시스템 발신 로그인(MAIL_SYSTEM_LOGINS, 기본 SMTP_USER)은 관리 화면에서 지정한 발신 주소로 발송해야 하므로 주소를 제한하지 않는다.
# 머리글 From 은 rspamd 규칙이 봉투 발신자와 대조한다. 포트 25 는 SASL 이 비활성이므로 영향이 없다.
if [ "${MAIL_SENDER_LOGIN_CHECK:-on}" != "off" ]; then
  {
    echo '/^([^+@]+)\+[^@]*(@.+)$/ ${1}${2}'
    echo '/^(.+)$/ ${1}'
  } > /etc/postfix/ws-sender-login.pcre
  : > /etc/postfix/ws-sender-system.pcre
  SYS_LOGINS=$(printf '%s' "${MAIL_SYSTEM_LOGINS:-}" | tr -cd 'A-Za-z0-9._%+@,-')
  [ -n "$SYS_LOGINS" ] && echo "/./ $SYS_LOGINS" > /etc/postfix/ws-sender-system.pcre
  if [ "$MD_MODE" = "on" ]; then
    # 소유 판정은 디렉터리가 수행한다(backend/app/mail/directory.py lookup_sender). 시스템 발신 로그인도 개인 주소로는 발송할 수 없다
    postconf "smtpd_sender_login_maps = $MD_MAP:sender"
  else
    postconf 'smtpd_sender_login_maps = unionmap:{ texthash:/etc/postfix/virtual, pcre:/etc/postfix/ws-sender-login.pcre, pcre:/etc/postfix/ws-sender-system.pcre }'
  fi
  postconf 'mua_sender_restrictions = reject_authenticated_sender_login_mismatch, $dms_smtpd_sender_restrictions'
  if [ -f /tmp/docker-mailserver/rspamd-lua/ws_sender_match.lua ] && [ -d /etc/rspamd/lua.local.d ]; then
    cp /tmp/docker-mailserver/rspamd-lua/ws_sender_match.lua /etc/rspamd/lua.local.d/ws_sender_match.lua
    chmod 644 /etc/rspamd/lua.local.d/ws_sender_match.lua
  fi
else
  rm -f /etc/rspamd/lua.local.d/ws_sender_match.lua
  postconf 'mua_sender_restrictions = $dms_smtpd_sender_restrictions'
fi

# ── rspamd local.d 추가 파일 ──
# DMS 는 rspamd/override.d 만 복사한다. local.d(기본 설정과 병합)에 둘 파일이 있으면 여기서 배치한다.
if [ -d /tmp/docker-mailserver/rspamd/local.d ]; then
  for f in /tmp/docker-mailserver/rspamd/local.d/*; do
    if [ -f "$f" ]; then cp "$f" /etc/rspamd/local.d/; fi
  done
fi

# ── 사이트 전용 패치 ──
# 게이트웨이 경유 수신 등 해당 설치 고유의 조정은 user-patches.d/*.sh 에 둔다(코어 리포에 없음).
for p in /tmp/docker-mailserver/user-patches.d/*.sh; do
  if [ -f "$p" ]; then . "$p"; fi
done
