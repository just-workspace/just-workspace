// 2단계 인증 수단의 선택, Duo, 재인증 화면.
//  · 로그인: 수단 선택, Duo 이동, 남은 시도 횟수, 잠금, Duo 콜백의 실패, 비상 계정 안내. Duo 를 켜지 않은 응답은 이전과 같은 화면
//  · $fetch: 403 + X-Stepup-Required → 확인 창 → 한 번 다시 보냄. 취소·잠금·자동 요청은 원래 오류를 전달
//  · 화면을 이동하는 재인증: 비밀값이 포함된 요청은 보관하지 않는다
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent, act, cleanup } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'

const api = vi.hoisted(() => ({
  calls: [] as { url: string; opts?: Record<string, any> }[],
  routes: {} as Record<string, (opts?: Record<string, any>) => unknown>,
}))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: Record<string, any>) => {
    api.calls.push({ url, opts })
    return api.routes[url]?.(opts) ?? {}
  }
  return { ...real, $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})

const { default: Login } = await import('~/pages/login')
const { default: SettingsSecurity } = await import('~/pages/settings/security')
const { authStore } = await import('~/composables/useAuth')
const { siteConfigStore } = await import('~/composables/useSiteConfig')
const { setAppRouter } = await import('~/lib/router')
const { hardNav } = await import('~/lib/hardNav')
const { runWithStepUp, setStepUpHandler } = await import('~/lib/api')
const stepUp = await import('~/composables/useStepUp')
const { StepUpModal } = await import('~/components/auth/StepUpModal')
const { AdminDuoPanel } = await import('~/components/admin/security/AdminDuoPanel')
const { duoSavePayload, duoAdminSavePayload, duoUserBadges, duoUserAction } = await import('~/components/admin/security/duoTypes')

function httpErr(status: number, data: Record<string, unknown> = {}, headers: Record<string, string> = {}) {
  return Object.assign(new Error(String(status)), { statusCode: status, status, data, response: new Response(null, { status, headers }) })
}
const stepErr = (v: string) => httpErr(403, {}, { 'X-Stepup-Required': v })
const input = (id: string) => document.getElementById(id) as HTMLInputElement
const type = (el: HTMLElement, value: string) => fireEvent.change(el, { target: { value } })
const callsTo = (url: string) => api.calls.filter(c => c.url === url)

let go: ReturnType<typeof vi.spyOn>
beforeEach(() => {
  api.calls.length = 0
  api.routes = {}
  authStore.setState({ user: null, loading: false })
  siteConfigStore.setState({ appName: 'Workspace', giteaUrl: '', registrationMode: 'approval', config: {}, loaded: true } as any)
  go = vi.spyOn(hardNav, 'go').mockImplementation(() => {})
  sessionStorage.clear()
  window.history.replaceState(null, '', '/')
})
afterEach(() => { cleanup(); go.mockRestore(); setStepUpHandler(null); stepUp.finishStepUp(false) })

function renderPage(Page: () => React.ReactNode, url: string) {
  const router = createMemoryRouter([{ path: '*', element: <Page /> }], { initialEntries: [url] })
  setAppRouter(router)
  render(<RouterProvider router={router} />)
  return router
}
function login(reply: Record<string, unknown> | (() => never)) {
  api.routes['/api/auth/login'] = typeof reply === 'function' ? reply : () => reply
  const router = renderPage(Login, '/login')
  type(input('username'), 'hana')
  type(input('password'), 'pw')
  fireEvent.submit(input('username').closest('form')!)
  return router
}

describe('로그인 2단계', () => {
  it('Duo 를 켜지 않은 설치는 바로 OTP 앱 코드를 입력하고, 복구 코드로 전환할 수 있다', async () => {
    login({ requires_2fa: true, temp_token: 'tmp', methods: ['totp', 'recovery'], default: 'totp' })
    await waitFor(() => expect(input('otp')?.placeholder).toBe('000000'))
    expect(screen.queryByText(/Duo/)).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: /복구 코드 사용/ }))
    expect(input('otp').placeholder).toBe('xxxx-xxxx')
  })

  it('이전 버전의 서버 응답(수단 목록 없음)도 처리한다', async () => {
    login({ requires_2fa: true, temp_token: 'tmp' })
    await waitFor(() => expect(input('otp')?.placeholder).toBe('000000'))
  })

  it('둘 이상이면 선택하고, Duo 를 선택하면 Duo 화면으로 이동한다', async () => {
    api.routes['/api/auth/2fa/duo/start'] = () => ({ auth_url: 'https://api-x.duosecurity.com/a' })
    login({ requires_2fa: true, temp_token: 'tmp', methods: ['totp', 'duo', 'recovery'], default: 'duo' })
    await screen.findByRole('radiogroup')
    expect(screen.getByRole('radio', { name: /Duo/ }).getAttribute('aria-checked')).toBe('true')
    expect(go).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Duo로 계속' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://api-x.duosecurity.com/a'))
    expect(callsTo('/api/auth/2fa/duo/start')[0].opts!.body).toEqual({ temp_token: 'tmp', redirect: '/login?duo_done=1' })
  })

  it('틀리면 남은 시도 횟수, 잠기면 해제 시각을 표시하고 입력을 막는다', async () => {
    let n = 0
    api.routes['/api/auth/2fa/verify'] = () => { throw n++ ? httpErr(429, {}, { 'retry-after': '600' }) : httpErr(401, { remaining_attempts: 3 }) }
    login({ requires_2fa: true, temp_token: 'tmp', methods: ['totp'] })
    await waitFor(() => expect(input('otp')).toBeTruthy())
    type(input('otp'), '123456')
    fireEvent.submit(input('otp').closest('form')!)
    expect((await screen.findByRole('alert')).textContent).toContain('남은 시도 3회')
    fireEvent.submit(input('otp').closest('form')!)
    await waitFor(() => expect(screen.getByRole('alert').textContent).toMatch(/\d{2}:\d{2}부터 다시 시도할 수 있습니다/))
    expect(input('otp').disabled).toBe(true)
  })

  it('Duo 장애로 거부되면 사유를 표시한다. Duo 화면의 실패와 만료도 주소의 코드로 구분한다', async () => {
    login(() => { throw httpErr(503, { code: 'duo_unavailable' }) })
    expect((await screen.findByRole('alert')).textContent).toContain('Duo에 연결할 수 없어 로그인할 수 없습니다')
    cleanup()
    renderPage(Login, '/login?duo_error=denied&remaining=2')
    expect((await screen.findByRole('alert')).textContent).toMatch(/Duo에서 로그인을 거부했습니다.*남은 시도 2회/)
    cleanup()
    renderPage(Login, '/login?duo_error=browser')
    expect(await screen.findByText('Duo 확인을 시작한 브라우저가 아닙니다')).toBeTruthy()
  })

  it('비상 계정·장애 통과의 안내는 확인해야 이동한다(2단계를 거친 경우 포함)', async () => {
    api.routes['/api/auth/me'] = () => ({ id: 'u1', username: 'hana' })
    const r1 = login({ status: 'ok', notice: 'duo_failopen' })
    expect(await screen.findByText('Duo 확인 없이 로그인했습니다')).toBeTruthy()
    expect(r1.state.location.pathname).toBe('/login')
    fireEvent.click(screen.getByRole('button', { name: '확인하고 계속' }))
    await waitFor(() => expect(r1.state.location.pathname).toBe('/'))
    cleanup()
    authStore.setState({ user: null })
    api.routes['/api/auth/2fa/verify'] = () => ({ status: 'ok', notice: 'break_glass' })
    const r2 = login({ requires_2fa: true, temp_token: 'tmp', methods: ['totp'] })
    await waitFor(() => expect(input('otp')).toBeTruthy())
    type(input('otp'), '123456')
    fireEvent.submit(input('otp').closest('form')!)
    expect(await screen.findByText('비상 계정으로 Duo 확인 없이 로그인했습니다')).toBeTruthy()
    expect(r2.state.location.pathname).toBe('/login')
  })
})

describe('$fetch 의 재인증 처리', () => {
  const req = { method: 'POST', url: '/api/x', resumable: true }

  it('확인되면 한 번만 다시 보낸다. 취소하거나 잠겼으면 원래 오류를 전달한다', async () => {
    const handler = vi.fn(async () => true)
    setStepUpHandler(handler)
    const ok = vi.fn().mockRejectedValueOnce(stepErr('1')).mockResolvedValueOnce('A')
    await expect(runWithStepUp(ok, req)).resolves.toBe('A')
    const again = vi.fn().mockRejectedValue(stepErr('1'))
    await expect(runWithStepUp(again, req)).rejects.toBeTruthy()
    expect([ok.mock.calls.length, again.mock.calls.length, handler.mock.calls.length]).toEqual([2, 2, 2])
    const locked = vi.fn().mockRejectedValue(stepErr('locked'))
    await expect(runWithStepUp(locked, req)).rejects.toBeTruthy()
    expect(handler).toHaveBeenLastCalledWith({ ...req, locked: true })
    setStepUpHandler(async () => false)
    const e = stepErr('1')
    await expect(runWithStepUp(() => Promise.reject(e), req)).rejects.toBe(e)
    expect(locked).toHaveBeenCalledTimes(1)
  })

  it('다른 403·재인증 API·OAuth 토큰의 거부(session)에는 창을 표시하지 않는다', async () => {
    const handler = vi.fn(async () => true)
    setStepUpHandler(handler)
    for (const [e, url] of [[httpErr(403), '/api/x'], [stepErr('session'), '/api/x'], [stepErr('1'), '/api/auth/stepup/totp']] as const) {
      await expect(runWithStepUp(() => Promise.reject(e), { ...req, url })).rejects.toBe(e)
    }
    expect(handler).not.toHaveBeenCalled()
  })

  it('동시에 거부된 요청은 하나의 창을 함께 기다린다', async () => {
    const off = stepUp.installStepUp()
    const send = (v: string) => runWithStepUp(vi.fn().mockRejectedValueOnce(stepErr('1')).mockResolvedValueOnce(v), { ...req, url: `/api/${v}` })
    const both = Promise.all([send('a'), send('b')])
    await waitFor(() => expect(stepUp.stepUpStore.getState().request?.url).toBe('/api/a'))
    act(() => { stepUp.finishStepUp(true) })
    await expect(both).resolves.toEqual(['a', 'b'])
    off()
  })
})

describe('재인증 창', () => {
  const status = (over: Record<string, unknown>) => () => ({ enabled: true, window_minutes: 10, fresh: false, fresh_until: null, methods: [], duo_down: false, locked_seconds: 0, remaining_attempts: 5, ...over })
  const open = (request: any = null) => {
    const onDone = vi.fn()
    render(<StepUpModal request={request} onDone={onDone} onCancel={() => {}} />)
    return onDone
  }

  it('OTP 앱 코드 — 틀리면 남은 시도 횟수, 마지막 실패에는 해제 시각', async () => {
    let locked = 0
    let left = 4
    api.routes['/api/auth/stepup/status'] = () => status({ methods: ['totp', 'recovery'], locked_seconds: locked })()
    api.routes['/api/auth/stepup/totp'] = () => { if (left === 0) locked = 600; throw httpErr(401, { remaining_attempts: left }) }
    const onDone = open()
    type(await screen.findByLabelText('OTP 앱 코드'), '111111')
    fireEvent.click(screen.getByRole('button', { name: '확인' }))
    expect((await screen.findByRole('alert')).textContent).toContain('남은 시도 4회')
    left = 0
    fireEvent.click(screen.getByRole('button', { name: '확인' }))
    expect(await screen.findByText(/\d{2}:\d{2}까지 이 작업을 할 수 없습니다/)).toBeTruthy()
    expect(onDone).not.toHaveBeenCalled()
  })

  it('2단계 수단이 없는 계정은 비밀번호로 확인한다. Duo 문구는 표시하지 않는다', async () => {
    api.routes['/api/auth/stepup/status'] = status({ methods: ['password'] })
    const onDone = open()
    type(await screen.findByLabelText('비밀번호'), 'pw')
    expect(document.body.textContent).not.toMatch(/Duo|OTP/)
    fireEvent.click(screen.getByRole('button', { name: '확인' }))
    await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
    expect(callsTo('/api/auth/stepup/password')[0].opts!.body).toEqual({ password: 'pw' })
  })

  it('Duo Mobile 푸시 — 응답이 없으면 다시 보낼 수 있고, 패스코드로 전환할 수 있다', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      api.routes['/api/auth/stepup/status'] = status({ methods: ['duo', 'duo_push', 'recovery'] })
      api.routes['/api/auth/stepup/duo/push'] = () => ({ txid: 't1' })
      api.routes['/api/auth/stepup/duo/push/t1'] = () => ({ state: 'timeout' })
      const onDone = open()
      fireEvent.click(await screen.findByRole('button', { name: 'Duo Mobile 푸시 보내기' }))
      await screen.findByText('승인 대기 중')
      await act(async () => { await vi.advanceTimersByTimeAsync(2100) })
      expect(await screen.findByText('승인 시간이 만료되었습니다')).toBeTruthy()
      fireEvent.click(screen.getByRole('button', { name: /^Duo Mobile 패스코드로 확인/ }))
      type(await screen.findByLabelText('Duo Mobile 패스코드'), '222 222')
      fireEvent.click(screen.getByRole('button', { name: '확인' }))
      await waitFor(() => expect(onDone).toHaveBeenCalledTimes(1))
      expect(callsTo('/api/auth/stepup/duo/passcode')[0].opts!.body).toEqual({ code: '222222' })
    } finally { vi.useRealTimers() }
  })

  it('사용할 수 있는 수단이 없으면 Duo 장애 여부에 따라 안내한다', async () => {
    api.routes['/api/auth/stepup/status'] = status({ duo_down: true })
    open()
    expect(await screen.findByText(/Duo에 연결할 수 없어 확인할 수 없습니다/)).toBeTruthy()
    expect(screen.queryByRole('button', { name: '확인' })).toBeNull()
  })

  it('Duo 화면으로 이동 — 원래 요청을 보관하고, 확인되어 돌아오면 한 번 다시 보낸다', async () => {
    window.history.replaceState(null, '', '/settings/apps')
    let fresh = false
    api.routes['/api/auth/stepup/status'] = () => status({ methods: ['duo'], fresh })()
    api.routes['/api/auth/stepup/duo/start'] = () => ({ auth_url: 'https://duo.example/s' })
    open({ method: 'POST', url: '/api/x', body: { name: 'phone' }, resumable: true })
    fireEvent.click(await screen.findByRole('button', { name: 'Duo로 이동' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://duo.example/s'))
    expect(callsTo('/api/auth/stepup/duo/start')[0].opts!.body).toEqual({ return_to: '/settings/apps' })
    const saved = sessionStorage.getItem(stepUp.PENDING_KEY)!
    // 확인하지 않고 뒤로 돌아온 경우에는 보내지 않는다
    const send = vi.fn(async () => ({}))
    await expect(stepUp.resumePendingStepUp(send)).resolves.toBe('none')
    sessionStorage.setItem(stepUp.PENDING_KEY, saved)
    fresh = true
    await expect(stepUp.resumePendingStepUp(send)).resolves.toBe('resumed')
    expect(send).toHaveBeenCalledWith(expect.objectContaining({ method: 'POST', url: '/api/x', body: { name: 'phone' } }))
    await expect(stepUp.resumePendingStepUp(send)).resolves.toBe('none')
    expect(send).toHaveBeenCalledTimes(1)
  })

  it('비밀값이 포함된 요청과 파일 업로드는 보관하지 않고, 돌아온 후 다시 실행하도록 안내한다', async () => {
    window.history.replaceState(null, '', '/settings/security')
    api.routes['/api/auth/stepup/status'] = status({ fresh: true })
    for (const r of [
      { method: 'POST', url: '/api/auth/change-password', body: { current_password: 'old-pw', new_password: 'new-pw' }, resumable: true },
      { method: 'PUT', url: '/api/admin/auth/duo', body: { client_secret: 'old-pw' }, resumable: true },
      { method: 'POST', url: '/api/x', body: { list: [{ api_key: 'old-pw' }] }, resumable: true },
      { method: 'POST', url: '/api/auth/2fa/disable', body: { code: 'old-pw' }, resumable: true },
      { method: 'POST', url: '/api/x', body: new FormData(), resumable: false },
    ]) {
      stepUp.savePendingStepUp(r)
      expect(sessionStorage.getItem(stepUp.PENDING_KEY)).not.toMatch(/old-pw|\/api\//)
      const send = vi.fn(async () => ({}))
      await expect(stepUp.resumePendingStepUp(send)).resolves.toBe('verified')
      expect(send).not.toHaveBeenCalled()
    }
  })

  it('Duo 에서 거부되어 돌아오면 창을 다시 연다', async () => {
    window.history.replaceState(null, '', '/settings/apps?stepup_error=denied&remaining=2')
    const send = vi.fn(async () => ({}))
    const p = stepUp.resumePendingStepUp(send)
    await waitFor(() => expect(stepUp.stepUpStore.getState().initialError).toEqual({ reason: 'denied', remaining: 2 }))
    expect(window.location.search).toBe('')
    act(() => { stepUp.finishStepUp(false) })
    await expect(p).resolves.toBe('none')
    expect(send).not.toHaveBeenCalled()
  })
})

describe('설정 › 보안', () => {
  beforeEach(() => {
    authStore.setState({ user: { id: 'u1', username: 'hana' } as any })
    api.routes['/api/auth/2fa/status'] = () => ({ enabled: false, recovery_total: 10, recovery_remaining: 0, required: false })
    api.routes['/api/auth/me/sessions'] = () => ({ sessions: [] })
    api.routes['/api/auth/stepup/status'] = () => ({ enabled: false, methods: ['password'] })
  })

  it('Duo 와 재인증을 켜지 않은 설치에는 새 카드를 표시하지 않는다', async () => {
    api.routes['/api/auth/mfa/methods'] = () => ({ totp: false, duo: false, duo_required: false, duo_used: false, policy_required: false, recovery_remaining: 0, preference: null })
    renderPage(SettingsSecurity, '/settings/security')
    await waitFor(() => expect(callsTo('/api/auth/mfa/methods').length).toBe(1))
    expect(screen.queryByText('2단계 인증 방법')).toBeNull()
    expect(screen.queryByText('재인증이 필요한 작업')).toBeNull()
  })

  it('Duo 와 OTP 앱을 모두 사용할 수 있으면 기본 방법을 변경할 수 있다', async () => {
    let preference: string | null = null
    api.routes['/api/auth/mfa/methods'] = () => ({ totp: true, duo: true, duo_required: false, duo_used: true, policy_required: false, recovery_remaining: 8, preference })
    api.routes['/api/auth/mfa/preference'] = (o) => { preference = o!.body.method; return {} }
    renderPage(SettingsSecurity, '/settings/security')
    expect(await screen.findByText('8개 남음')).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: '기본으로 지정' }))
    await waitFor(() => expect(callsTo('/api/auth/mfa/preference')[0]?.opts!.body).toEqual({ method: 'duo' }))
  })
})

describe('관리 › 보안 › 2단계 인증(Duo)', () => {
  const CFG = {
    enabled: true, client_id: 'DIAAA', client_secret: '***', has_client_secret: true, api_host: 'api-1.duosecurity.com', scope: 'all', groups: [],
    mode: 'required', failmode: 'closed', username_attr: 'username', break_glass: ['bg'], break_glass_unusable: ['bg'],
    auth_api_ikey: 'DIBBB', auth_api_skey: '***', has_auth_api_skey: true, redirect_uri: 'https://ws/api/auth/duo/callback',
  } as any

  it('저장 본문에는 변경한 항목과 새로 입력한 비밀값만 포함한다', () => {
    const none = { client_secret: '', auth_api_skey: '' }
    expect(duoSavePayload(CFG, { ...CFG }, none)).toEqual({})
    expect(duoSavePayload(CFG, { ...CFG, client_id: 'DINEW', groups: ['g1'] }, { ...none, client_secret: ' s ' })).toEqual({ client_id: 'DINEW', groups: ['g1'], client_secret: 's' })
    const admin = { ikey: 'DI1', skey: '***', has_skey: true, api_host: 'h', api_host_override: '', collect_enabled: false, interval_minutes: 5, deprovision_action: 'off', collector: null } as any
    // 화면의 입력란(api_host_override)은 서버의 api_host 로 저장한다
    expect(duoAdminSavePayload(admin, { ...admin, collect_enabled: true, api_host_override: 'api-2.duosecurity.com' }, 'k')).toEqual({ collect_enabled: true, api_host: 'api-2.duosecurity.com', skey: 'k' })
  })

  it('사용할 수 없는 비상 계정을 표시하고, 끄기 전에 영향을 확인한다', async () => {
    api.routes['/api/admin/auth/duo'] = o => ({ ...CFG, ...o?.body })
    api.routes['/api/admin/auth/duo/impact'] = () => ({ duo_only_users: 7, forced_totp_setup: 2 })
    api.routes['/api/admin/groups'] = () => ({ groups: [] })
    api.routes['/api/admin/users'] = () => ({ users: [] })
    render(<AdminDuoPanel summary={null} />)
    expect((await screen.findByRole('alert')).textContent).toContain('비상 계정 bg')
    expect(document.body.innerHTML).not.toContain('***')
    fireEvent.click(screen.getByRole('switch', { name: 'Duo 2단계 인증' }))
    expect(await screen.findByText(/사용자 7명은 비밀번호만으로.*2명은 2단계 필수 정책/)).toBeTruthy()
    fireEvent.click(screen.getByRole('button', { name: 'Duo 끄기' }))
    await waitFor(() => expect(callsTo('/api/admin/auth/duo').at(-1)!.opts).toMatchObject({ method: 'PUT', body: { enabled: false } }))
  })

  it('사용자의 상태와 작업', () => {
    const u = { user_id: '1', username: 'a', display_name: 'a', duo_username: 'a', workspace_locked_seconds: 0, in_scope: true, in_duo: true, is_enrolled: true, status: 'active' }
    const cases: [Partial<typeof u>, string[], string | null][] = [
      [{}, ['enrolled'], null], [{ in_duo: false }, ['unenrolled'], 'enroll'], [{ status: 'locked out' }, ['lockedDuo'], 'unlockDuo'],
      [{ workspace_locked_seconds: 30 }, ['lockedWs', 'enrolled'], 'unlockWs'], [{ status: 'bypass' }, ['bypass'], 'bypassOff'], [{ status: 'disabled' }, ['disabled'], 'reenable'],
    ]
    for (const [over, badges, action] of cases) {
      expect(duoUserBadges({ ...u, ...over })).toEqual(badges)
      expect(duoUserAction({ ...u, ...over })).toBe(action)
    }
  })
})
