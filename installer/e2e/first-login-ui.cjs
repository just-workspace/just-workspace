#!/usr/bin/env node
/**
 * 신규 설치의 첫 로그인 — 관리자의 2단계 인증이 필수인 상태에서 화면 조작만으로 OTP 앱을 등록하고 관리 화면에 들어간다.
 * 관리자가 OTP 앱을 등록하지 않은 서버(설치 직후)에서 실행한다. 등록한 비밀키는 `<비밀번호 파일>.totp` 에 기록한다(login.cjs).
 *
 *   node first-login-ui.cjs --url https://ws.e2e.example --addr 192.168.10.20 --password-file <파일> [--width 390] [--out <폴더>] [--chrome <경로>]
 *
 * 확인 항목: 로그인 → 등록 화면으로 이동 → 다른 화면으로 이동해도 등록 화면으로 돌아옴 → 틀린 코드 → 맞는 코드 → 복구 코드 10개 →
 * 관리 화면이 열림 → 로그아웃 후 비밀번호와 OTP 앱 코드로 다시 로그인. 필요 사항: playwright-core(NODE_PATH).
 */
const fs = require('fs')
const path = require('path')
const { chromium } = require('playwright-core')
const { totp } = require('./login.cjs')

const opt = { out: 'first-login-shots', width: '1280' }
for (let a = process.argv.slice(2), i = 0; i < a.length; i++) if (a[i].startsWith('--')) opt[a[i].slice(2)] = a[++i]
if (!opt.url || !opt['password-file']) { console.error('--url 과 --password-file 이 필요합니다'); process.exit(2) }
const base = opt.url.replace(/\/+$/, '')
const host = new URL(base).hostname
let pass = 0, fail = 0, shot = 0
const expect = (n, c, d) => { if (c) { pass++; console.log('  PASS ' + n) } else { fail++; console.log('  FAIL ' + n + (d ? ' — ' + d : '')) } }

;(async () => {
  fs.mkdirSync(opt.out, { recursive: true })
  const browser = await chromium.launch({
    headless: true, ...(opt.chrome ? { executablePath: opt.chrome } : {}),
    args: opt.addr ? [`--host-resolver-rules=MAP ${host} ${opt.addr}`] : [],
  })
  const ctx = await browser.newContext({ ignoreHTTPSErrors: true, viewport: { width: Number(opt.width), height: 900 }, locale: 'ko-KR' })
  const page = await ctx.newPage()
  const errors = []
  page.on('pageerror', e => { if (!/ServiceWorker/.test(String(e))) errors.push(String(e).slice(0, 200)) })
  const snap = async n => { shot++; await page.screenshot({ path: path.join(opt.out, `${String(shot).padStart(2, '0')}-${n}.png`), fullPage: true }) }
  const at = p => page.waitForURL(u => u.pathname === p, { timeout: 30000 }).then(() => true, () => false)
  const password = fs.readFileSync(opt['password-file'], 'utf8').trim()
  const signIn = async () => {
    await page.goto(base + '/login')
    await page.locator('#username').fill('admin')
    await page.locator('#password').fill(password)
    await page.locator('button[type="submit"]').click()
  }

  await signIn()
  expect('로그인하면 등록 화면으로 이동한다', await at('/settings/security'), page.url())
  const dialog = page.getByRole('dialog')
  await dialog.waitFor({ timeout: 30000 })
  expect('등록 창이 바로 열린다(QR)', (await dialog.locator('img').count()) > 0)
  await snap('enroll')
  await page.goto(base + '/admin/dashboard')
  expect('다른 화면을 열어도 등록 화면으로 돌아온다', await at('/settings/security'), page.url())
  await dialog.waitFor({ timeout: 30000 })
  // 설정 키(4글자 단위 표기)를 화면에서 읽는다 — QR 을 사용할 수 없는 경우의 경로
  const secret = (await dialog.locator('input').evaluateAll(xs => xs.map(x => x.value))).map(v => v.replace(/\s/g, '')).find(v => /^[A-Z2-7]{32}$/.test(v))
  expect('설정 키가 표시된다', !!secret)
  const code = dialog.locator('input').last()
  const next = dialog.getByRole('button', { name: /다음/ })
  await code.fill('000000'); await next.click()
  await page.waitForTimeout(1500)
  expect('틀린 코드는 거부되고 창이 유지된다', (await dialog.locator('img').count()) > 0)
  await code.fill(totp(secret)); await next.click()
  await page.getByText(/복구 코드/).first().waitFor({ timeout: 20000 })
  await page.waitForTimeout(1000)
  const codes = ((await page.getByRole('dialog').innerText()).match(/\b[a-z2-9]{4}-[a-z2-9]{4}\b/g) || [])
  expect('복구 코드 10개가 표시된다', codes.length === 10, String(codes.length))
  fs.writeFileSync(`${opt['password-file']}.totp`, secret, { mode: 0o600 })
  await snap('codes')
  await page.getByRole('dialog').getByRole('checkbox').first().click()
  await page.getByRole('dialog').getByRole('button', { name: '완료' }).click()
  await page.goto(base + '/admin/security/policy')
  expect('등록한 후 관리 화면이 열린다', await at('/admin/security/policy'), page.url())
  await page.getByText('2단계 인증 필수').first().waitFor({ timeout: 20000 }).then(() => expect('로그인 정책 화면', true), () => expect('로그인 정책 화면', false))
  await snap('policy')

  await ctx.clearCookies()
  await signIn()
  const otp = page.locator('input[autocomplete="one-time-code"], input[inputmode="numeric"]').first()
  await otp.waitFor({ timeout: 20000 })
  expect('다시 로그인하면 OTP 앱 코드를 요구한다', true)
  await snap('otp')
  await otp.fill(totp(secret))
  const submit = page.locator('button[type="submit"]').first()
  if (await submit.isVisible().catch(() => false)) await submit.click().catch(() => {})
  await page.waitForURL(u => u.pathname !== '/login', { timeout: 30000 }).catch(() => {})
  expect('코드를 입력하면 로그인된다', new URL(page.url()).pathname !== '/login', page.url())
  await snap('home')
  expect('화면 오류 없음', errors.length === 0, errors.join(' | '))
  await browser.close()
  console.log(`== 결과: 통과 ${pass} · 실패 ${fail} ==`)
  process.exit(fail ? 1 : 0)
})().catch(e => { console.error(e); process.exit(1) })
