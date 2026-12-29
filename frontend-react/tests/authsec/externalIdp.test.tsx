// 외부 IdP — 로그인 화면(버튼, 2단계 대기, 실패 안내, 비밀번호 로그인 차단), 재인증, 계정 연결, SAML 단일 로그아웃.
// 등록된 IdP 가 없는 설치의 로그인 화면은 이전과 같다
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent, cleanup } from '@testing-library/react'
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
const dialog = vi.hoisted(() => ({ confirm: vi.fn(async () => true) }))
vi.mock('~/composables/useDialog', async orig => ({ ...(await orig<object>()), confirmBox: dialog.confirm }))

const { default: Login } = await import('~/pages/login')
const { authStore, logout, samlLogout } = await import('~/composables/useAuth')
const { siteConfigStore } = await import('~/composables/useSiteConfig')
const { setAppRouter } = await import('~/lib/router')
const { hardNav } = await import('~/lib/hardNav')
const { toastStore } = await import('~/composables/useToast') as any
const { StepUpModal, firstStepUpView } = await import('~/components/auth/StepUpModal')
const { canResume } = await import('~/composables/useStepUp')
const { SettingsLinkedAccounts } = await import('~/components/settings/SettingsLinkedAccounts')

const CORP = { id: 'corp', name: '회사 계정' }
let go: ReturnType<typeof vi.spyOn>
beforeEach(() => {
  api.calls.length = 0
  api.routes = {}
  authStore.setState({ user: null, loading: false })
  siteConfigStore.setState({ appName: 'Workspace', giteaUrl: '', registrationMode: 'open', config: {}, loaded: true } as any)
  go = vi.spyOn(hardNav, 'go').mockImplementation(() => {})
  dialog.confirm.mockClear()
  window.history.replaceState(null, '', '/')
})
afterEach(() => { cleanup(); go.mockRestore(); toastStore?.setState?.({ toasts: [] }) })

function login(url = '/login', options: Record<string, unknown> = { idps: [CORP], local_login_disabled: false }) {
  api.routes['/api/auth/login-options'] = () => options
  window.history.replaceState(null, '', url)
  const router = createMemoryRouter([{ path: '*', element: <Login /> }], { initialEntries: [url] })
  setAppRouter(router)
  render(<RouterProvider router={router} />)
  return router
}
const button = (name: string | RegExp) => screen.getByRole('button', { name })

describe('로그인 화면', () => {
  it('등록된 IdP 가 없으면 버튼을 표시하지 않는다', async () => {
    login('/login', { idps: [], local_login_disabled: false })
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/auth/login-options')).toBe(true))
    expect(screen.queryByRole('button', { name: '회사 계정' })).toBeNull()
    expect(document.getElementById('password')).not.toBeNull()
    expect(screen.getAllByText('또는')).toHaveLength(1)
  })

  it('버튼을 누르면 돌아올 경로와 로그인 유지 여부를 전달한다', async () => {
    login('/login?redirect=%2Fmail')
    fireEvent.click(await screen.findByRole('button', { name: '회사 계정' }))
    expect(go).toHaveBeenLastCalledWith('/api/auth/idp/corp/start?redirect=%2Fmail')
    fireEvent.click(document.getElementById('rememberMe')!)
    fireEvent.click(button('회사 계정'))
    expect(go).toHaveBeenLastCalledWith('/api/auth/idp/corp/start?redirect=%2Fmail&remember=1')
  })

  it('연동 앱이 재로그인을 요구한 경우 IdP 의 기존 세션을 사용하지 않는다', async () => {
    login('/login?force=1&redirect=%2Foauth%2Fauthorize')
    fireEvent.click(await screen.findByRole('button', { name: '회사 계정' }))
    expect(go).toHaveBeenCalledWith('/api/auth/idp/corp/start?redirect=%2Foauth%2Fauthorize&reauth=1')
  })

  it('2단계 인증이 남아 있으면 코드 입력으로 전환하고 주소에서 한 번만 쓰는 값을 삭제한다', async () => {
    api.routes['/api/auth/idp/pending/h1'] = () => ({ requires_2fa: true, temp_token: 'tmp', methods: ['totp'], default: 'totp' })
    login('/login?pending=h1&redirect=%2Fmail')
    await waitFor(() => expect((document.getElementById('otp') as HTMLInputElement)?.placeholder).toBe('000000'))
    expect(screen.getByText(/회사 계정|외부 IdP/)).toBeTruthy()
    expect(window.location.search).toBe('?redirect=%2Fmail')
  })

  it('실패 사유를 안내한다', async () => {
    login('/login?idp_error=account_exists')
    expect(await screen.findByText('같은 이메일을 사용하는 계정이 이미 있습니다')).toBeTruthy()
    expect(screen.getByText(/설정 › 보안에서 연결하십시오/)).toBeTruthy()
    cleanup()
    login('/login?idp_error=something-new')
    expect(await screen.findByText('외부 계정 로그인을 완료하지 못했습니다')).toBeTruthy()
  })

  it('비밀번호 로그인이 차단되면 입력란을 비상 계정용으로 접어 둔다', async () => {
    login('/login', { idps: [CORP], local_login_disabled: true })
    const open = await screen.findByRole('button', { name: '비상 계정으로 로그인' })
    expect(document.getElementById('password')).toBeNull()
    expect(screen.queryByText('회원가입')).toBeNull()
    fireEvent.click(open)
    expect(document.getElementById('password')).not.toBeNull()
    expect(screen.getByText('비상 계정만 비밀번호로 로그인할 수 있습니다')).toBeTruthy()
  })

  it('로그인 직후의 안내는 확인한 후 이동한다', async () => {
    authStore.setState({ user: { id: 'u' } as any })
    const router = login('/login?notice=duo_failopen&redirect=%2Fmail')
    fireEvent.click(await screen.findByRole('button', { name: '확인하고 계속' }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/mail'))
  })
})

describe('재인증', () => {
  it('비밀번호가 없는 계정은 IdP 에 다시 로그인한다', async () => {
    expect(firstStepUpView(['idp'])).toBe('idp')
    api.routes['/api/auth/stepup/status'] = () => ({ enabled: true, fresh: false, methods: ['idp'], idps: [CORP], locked_seconds: 0, remaining_attempts: 5 })
    api.routes['/api/auth/stepup/idp'] = () => ({ auth_url: 'https://sso.example.com/auth' })
    window.history.replaceState(null, '', '/settings/security')
    render(<StepUpModal request={{ method: 'PUT', url: '/api/x', body: { a: 1 }, resumable: true }} onDone={() => {}} onCancel={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: '회사 계정에 다시 로그인' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://sso.example.com/auth'))
    expect(api.calls.find(c => c.url === '/api/auth/stepup/idp')?.opts?.body).toEqual({ provider_id: 'corp', return_to: '/settings/security' })
  })

  it('응답을 한 번만 표시하는 요청은 자동으로 다시 보내지 않는다', () => {
    const req = (method: string, url: string) => ({ method, url, body: { name: 'x' }, resumable: true })
    for (const url of ['/api/auth/me/app-passwords', '/api/ai-connect/tokens', '/api/admin/sso/apps', '/api/admin/sso/apps/a1/secret',
      '/api/auth/idp/links/corp', '/api/admin/auth/idp/corp/test', '/api/admin/users/u1/password-reset-link']) expect(canResume(req('POST', url)), url).toBe(false)
    expect(canResume(req('PUT', '/api/admin/sso/apps/a1'))).toBe(true)
    expect(canResume(req('POST', '/api/admin/groups'))).toBe(true)
  })
})

describe('연결된 외부 계정', () => {
  it('IdP 도 연결된 계정도 없으면 표시하지 않는다', async () => {
    api.routes['/api/auth/idp/links'] = () => ({ links: [], available: [] })
    const { container } = render(<SettingsLinkedAccounts />)
    await waitFor(() => expect(api.calls).toHaveLength(1))
    expect(container.textContent).toBe('')
  })

  it('연결은 POST 로 시작하고, 해제할 수 없는 연결에는 버튼을 표시하지 않는다', async () => {
    api.routes['/api/auth/idp/links'] = () => ({
      links: [{ provider_id: 'a', name: 'A', email: 'a@x', enabled: true, can_unlink: true }, { provider_id: 'b', name: 'B', email: null, enabled: false, can_unlink: false }],
      available: [CORP],
    })
    api.routes['/api/auth/idp/links/corp'] = () => ({ auth_url: 'https://sso.example.com/link' })
    render(<SettingsLinkedAccounts />)
    fireEvent.click(await screen.findByRole('button', { name: '연결' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://sso.example.com/link'))
    expect(api.calls.at(-1)?.opts?.method).toBe('POST')
    expect(screen.getAllByRole('button', { name: '연결 해제' })).toHaveLength(1)
    expect(screen.getByText('현재 사용할 수 없음 · 관리자만 해제할 수 있음')).toBeTruthy()
    fireEvent.click(button('연결 해제'))
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/auth/idp/links/a' && c.opts?.method === 'DELETE')).toBe(true))
  })
})

describe('SAML 단일 로그아웃', () => {
  it('켜져 있을 때만 ws-sso 를 거쳐 로그아웃한다', async () => {
    const submit = vi.spyOn(samlLogout, 'submit').mockImplementation(() => {})
    api.routes['/api/auth/login-options'] = () => ({ saml_slo: false })
    setAppRouter(createMemoryRouter([{ path: '*', element: null }]))
    expect(await logout()).toBe(true)
    expect(submit).not.toHaveBeenCalled()
    expect(api.calls.some(c => c.url === '/api/auth/logout')).toBe(true)
    api.calls.length = 0
    api.routes['/api/auth/login-options'] = () => ({ saml_slo: true })
    expect(await logout()).toBe(true)
    expect(submit).toHaveBeenCalledOnce()
    expect(api.calls.some(c => c.url === '/api/auth/logout')).toBe(false)
    submit.mockRestore()
  })
})
