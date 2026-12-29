/**
 * 화면 검수 스크립트 공용 — 관리자 로그인. 열려 있는 워크스페이스 화면(page)에서 API 로 로그인하고 상태 코드를 반환한다(성공 200).
 *
 * OTP 앱의 비밀키는 `<비밀번호 파일>.totp` 에서 읽는다(lib.sh 의 시나리오가 등록할 때 기록하는 파일 — 서버에서 비밀번호 파일과 함께 복사한다).
 * 파일이 없고 정책에 따라 등록이 필요한 계정이면 여기서 등록하고 같은 위치에 기록한다.
 */
const fs = require('fs')
const crypto = require('crypto')

function totp(secret, now = Date.now()) {
  const alphabet = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'
  let bits = ''
  for (const c of secret.trim().replace(/=+$/, '')) bits += alphabet.indexOf(c).toString(2).padStart(5, '0')
  const key = Buffer.from(bits.match(/.{8}/g).map(b => parseInt(b, 2)))
  const counter = Buffer.alloc(8)
  counter.writeBigUInt64BE(BigInt(Math.floor(now / 30000)))
  const h = crypto.createHmac('sha1', key).update(counter).digest()
  const o = h[19] & 15
  return String((h.readUInt32BE(o) & 0x7fffffff) % 1000000).padStart(6, '0')
}

async function adminLogin(page, passwordFile, username = 'admin') {
  const password = fs.readFileSync(passwordFile, 'utf8').trim()
  const keyFile = `${passwordFile}.totp`
  const post = (path, body) => page.evaluate(async ([p, b]) => {
    const r = await fetch(p, { method: 'POST', credentials: 'same-origin', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(b) })
    return { status: r.status, body: await r.json().catch(() => ({})) }
  }, [path, body])
  const first = await post('/api/auth/login', { username, password })
  if (first.status !== 200) return first.status
  if (first.body.requires_2fa) {
    const secret = fs.readFileSync(keyFile, 'utf8')
    let r = await post('/api/auth/2fa/verify', { temp_token: first.body.temp_token, code: totp(secret) })
    if (r.status === 429) {          // 2단계 확인은 분당 3회로 제한된다
      await page.waitForTimeout(61000)
      r = await post('/api/auth/2fa/verify', { temp_token: first.body.temp_token, code: totp(secret) })
    }
    return r.status
  }
  const me = await page.evaluate(async () => (await fetch('/api/auth/me', { credentials: 'same-origin' })).json())
  if (me.totp_setup_required) {
    const { body: { secret } } = await post('/api/auth/2fa/setup', {})
    const r = await post('/api/auth/2fa/enable', { secret, code: totp(secret) })
    if (r.status === 200) fs.writeFileSync(keyFile, secret, { mode: 0o600 })
    return r.status
  }
  return 200
}

module.exports = { adminLogin, totp }
