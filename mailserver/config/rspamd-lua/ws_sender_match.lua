-- 제출(인증 사용자) 메일의 머리글 From 이 허용된 발신 주소가 아니면 거부한다.
--
-- Postfix 의 reject_authenticated_sender_login_mismatch 는 봉투 발신자가 로그인 소유의 주소인지만 검사한다
-- (smtpd_sender_login_maps, user-patches.sh). 머리글 From 은 검사하지 않으므로, 봉투는 본인 주소로 두고 머리글만
-- 다른 사용자 주소로 변경하면 rspamd 가 해당 도메인 키로 DKIM 서명하여 DMARC 를 통과한다.
--
-- 1. 봉투 발신자가 있으면 머리글 From 은 봉투 발신자와 일치해야 한다.
-- 2. 봉투 발신자가 비어 있으면(MAIL FROM:<>) 머리글 From 은 SASL 로그인(사서함 주소)과 일치해야 한다. Postfix 의
--    로그인 일치 검사는 빈 발신자를 대상으로 하지 않는다. 마스터 로그인(user*master)은 * 앞을 로그인으로 본다.
--
-- user-patches.sh 가 /etc/rspamd/lua.local.d/ 로 복사한다(MAIL_SENDER_LOGIN_CHECK=off 이면 제거). DMS 의 인증 사용자
-- 설정(groups_enabled = [dkim])에서도 실행되도록 dkim 그룹에 둔다. 수신 메일(비인증)은 대상이 아니다.
-- 판정 함수(decide)는 rspamd 외부에서도 시험할 수 있도록 분리한다(backend/tests/test_audit1211_mail.py).

local M = {}

local function norm(s)
  local v = string.lower(tostring(s or '')):gsub('^%s+', ''):gsub('%s+$', '')
  return v
end

-- SASL 로그인 이름의 사서함 주소. 마스터 로그인(user*master)은 * 앞이 실제 사용자이다.
function M.login_address(user)
  local u = norm(user)
  local star = u:find('*', 1, true)
  if star then
    u = u:sub(1, star - 1)
  end
  return u
end

-- user: SASL 로그인, env: 봉투 발신자 주소(빈 문자열 = <>), mime: 머리글 From 주소 목록.
-- 거부 시 사유 문자열, 통과 시 nil 을 반환한다.
function M.decide(user, env, mime)
  if user == nil or norm(user) == '' then
    return nil
  end
  local want = norm(env)
  local by_login = false
  if want == '' then
    want = M.login_address(user)
    by_login = true
  end
  if not mime or #mime == 0 then
    return 'From header is required'
  end
  for _, got in ipairs(mime) do
    if norm(got) ~= want or want == '' then
      if by_login then
        return 'From header must match the authenticated login when the envelope sender is empty'
      end
      return 'From header must match the authenticated sender address'
    end
  end
  return nil
end

if rspamd_config then
  local rspamd_logger = require 'rspamd_logger'

  rspamd_config:register_symbol({
    name = 'WS_AUTH_FROM_MISMATCH',
    type = 'prefilter',
    group = 'dkim',
    description = 'Authenticated submission: From header differs from envelope sender or login',
    callback = function(task)
      local user = task:get_user()
      if not user then
        return false
      end
      local env = task:get_from('smtp')
      local env_addr = ''
      if env and env[1] and env[1].addr then
        env_addr = env[1].addr
      end
      local mime_addrs = {}
      for _, m in ipairs(task:get_from('mime') or {}) do
        table.insert(mime_addrs, m.addr or '')
      end
      local reason = M.decide(user, env_addr, mime_addrs)
      if reason then
        task:set_pre_result('reject', reason, 'ws_sender_match')
        rspamd_logger.infox(task, 'WS_AUTH_FROM_MISMATCH: user=%s envelope=%s from=%s', user, env_addr,
          table.concat(mime_addrs, ','))
        return true
      end
      return false
    end,
  })
end

return M
