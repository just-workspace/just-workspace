// 전역 가드 — 인증(auth) · 모듈 켜짐(module-guard) · 초기 설정(setup) 판정.
import { describe, it, expect, vi, beforeEach } from 'vitest'

const api = vi.hoisted(() => ({
  calls: [] as string[],
  setup: { needs_setup: false } as { needs_setup: boolean } | Error,
  demo: false,
  demoLogin: 'ok' as 'ok' | 'fail',
  me: null as Record<string, unknown> | null,
  modules: {} as Record<string, unknown> | Error,
  // 지정하면 목록 요청이 이 Promise 가 해결될 때까지 대기한다
  modulesGate: null as Promise<void> | null,
}))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string) => {
    api.calls.push(url)
    if (url === '/api/setup/status') { if (api.setup instanceof Error) throw api.setup; return api.setup }
    if (url === '/api/health') return { service: 'WS', demo_mode: api.demo, config: {} }
    if (url === '/api/auth/demo-login') { if (api.demoLogin === 'fail') throw new Error('no'); api.me = { id: 'd', is_admin: false }; return {} }
    if (url === '/api/platform/modules') { if (api.modulesGate) await api.modulesGate; if (api.modules instanceof Error) throw api.modules; return api.modules }
    if (url === '/api/auth/me') { if (!api.me) throw Object.assign(new Error('401'), { statusCode: 401 }); return api.me }
    return {}
  }
  return { ...real, $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})

const { authGuard, moduleGuard, setupGuard, runGuards, _resetGuards, _resetModuleRetry, loginRedirect } = await import('~/router/guards')
const { authStore } = await import('~/composables/useAuth')
const { platformStore, fetchModules, isModuleEnabled } = await import('~/composables/usePlatform')
const { siteConfigStore } = await import('~/composables/useSiteConfig')
const { resetSharedState } = await import('~/lib/state')

const user = (extra: Record<string, unknown> = {}) => ({ id: 'u', username: 'a', display_name: null, email: null, primary_email: null, avatar_url: null, recovery_email: null, is_admin: false, last_login_at: null, ...extra })

beforeEach(() => {
  api.calls = []; api.modules = {}; api.modulesGate = null; _resetModuleRetry(); api.setup = { needs_setup: false }; api.demo = false; api.demoLogin = 'ok'; api.me = null
  _resetGuards(); resetSharedState()
  authStore.setState({ user: null, loading: false })
  platformStore.setState({ modules: [], loaded: false })
  siteConfigStore.setState({ loaded: false, demoMode: false, zones: null })
})

describe('auth.global', () => {
  it('공개 화면·회의 참가·공유 링크·없는 주소는 그대로', async () => {
    for (const p of ['/login', '/register', '/setup', '/forgot-password', '/reset-password', '/verify-email', '/meetings/join/x', '/meetings/room/r', '/s/t']) {
      expect(await authGuard({ path: p, matched: true })).toBeNull()
    }
    expect(await authGuard({ path: '/nope', matched: false })).toBeNull()
  })

  it('로그인 안 했으면 복귀할 주소(경로 + 쿼리)를 포함하여 /login(감사 #94)', async () => {
    expect(await authGuard({ path: '/mail', matched: true })).toBe('/login?redirect=%2Fmail')
    expect(await authGuard({ path: '/files', search: '?path=%2Fa%20b', matched: true })).toBe(`/login?redirect=${encodeURIComponent('/files?path=%2Fa%20b')}`)
    expect(await authGuard({ path: '/', search: '', matched: true })).toBe('/login')
    expect(loginRedirect({ path: '/', search: '?x=1', matched: true })).toBe(`/login?redirect=${encodeURIComponent('/?x=1')}`)
  })

  it('데모 모드면 자동 로그인 후 통과, 실패하면 /login', async () => {
    api.demo = true
    expect(await authGuard({ path: '/mail', matched: true })).toBeNull()
    expect(api.calls).toContain('/api/auth/demo-login')
    expect(authStore.getState().user).not.toBeNull()

    authStore.setState({ user: null }); siteConfigStore.setState({ loaded: false }); api.demoLogin = 'fail'
    expect(await authGuard({ path: '/mail', matched: true })).toBe('/login?redirect=%2Fmail')
  })

  it('2단계 인증 필수 미등록이면 설정 › 보안(enroll=1), 그 화면은 통과', async () => {
    authStore.setState({ user: user({ totp_setup_required: true }) })
    expect(await authGuard({ path: '/mail', matched: true })).toBe('/settings/security?enroll=1')
    expect(await authGuard({ path: '/settings/security', matched: true })).toBeNull()
  })
})

describe('module-guard.global', () => {
  it('모듈 목록을 받기 전에는 막지 않는다', () => {
    expect(moduleGuard({ path: '/mail', matched: true })).toBeNull()
  })
  it('꺼진 모듈·플러그인 화면은 /', () => {
    platformStore.setState({ loaded: true, modules: [
      { id: 'mail', name: 'm', icon: '', route: '/mail', type: 'core', requires: [], enabled: false },
      { id: 'git', name: 'g', icon: '', route: '/code', type: 'core', requires: [], enabled: false },
      { id: 'notes', name: 'n', icon: '', route: '/p/notes', type: 'plugin', requires: [], enabled: false },
    ] })
    expect(moduleGuard({ path: '/mail/12', matched: true })).toBe('/')
    expect(moduleGuard({ path: '/mailbox', matched: true })).toBeNull()
    expect(moduleGuard({ path: '/code/a/b', matched: true })).toBe('/')
    expect(moduleGuard({ path: '/p/notes', matched: true })).toBe('/')
    expect(moduleGuard({ path: '/chat', matched: true })).toBe('/') // 목록에 없으면 비활성(미설치 구역)
  })
  it('목록에 없는 모듈 화면은 / — 코어 화면·켜진 모듈·켜진 플러그인은 그대로', () => {
    platformStore.setState({ loaded: true, modules: [
      { id: 'files', name: 'f', icon: '', route: '/files', type: 'builtin', requires: [], enabled: true },
      { id: 'notes', name: 'n', icon: '', route: '/p/notes', type: 'plugin', requires: [], enabled: true },
    ] })
    for (const p of ['/mail', '/chat', '/calendar', '/contacts', '/meetings', '/code/a/b', '/git', '/board/1', '/tasks', '/wiki', '/ai', '/rbi', '/settings/mail', '/settings/chat', '/settings/calendar', '/p/ghost']) {
      expect(moduleGuard({ path: p, matched: true }), p).toBe('/')
    }
    for (const p of ['/', '/files', '/p/notes', '/activity', '/settings/account', '/settings/security', '/admin/users', '/admin/modules', '/aide']) {
      expect(moduleGuard({ path: p, matched: true }), p).toBeNull()
    }
  })
  it('구역으로 판정하는 화면 — 구역 목록을 모르면 보류, 알면 미설치 구역 화면은 /', () => {
    platformStore.setState({ loaded: true, modules: [] })
    siteConfigStore.setState({ zones: null })
    for (const p of ['/office/open', '/approvals', '/settings/ai/mcp', '/admin/ai', '/admin/ai-ops/usage', '/admin/rbi']) {
      expect(moduleGuard({ path: p, matched: true }), p).toBeNull()
    }
    siteConfigStore.setState({ zones: ['docs'] })
    expect(moduleGuard({ path: '/office/open', matched: true })).toBeNull()
    for (const p of ['/approvals', '/settings/ai', '/settings/ai/mcp', '/admin/ai', '/admin/ai-ops/usage', '/admin/rbi']) {
      expect(moduleGuard({ path: p, matched: true }), p).toBe('/')
    }
    siteConfigStore.setState({ zones: ['ai', 'rbi'] })
    expect(moduleGuard({ path: '/office/open', matched: true })).toBe('/')
    expect(moduleGuard({ path: '/approvals', matched: true })).toBeNull()
    expect(moduleGuard({ path: '/admin/rbi', matched: true })).toBeNull()
  })
  it('가드에 등록한 화면은 라우트 표에 실제로 있는 경로다', async () => {
    const { ROUTES } = await import('~/router/routes')
    const { MODULE_ROUTES, ZONE_ROUTES } = await import('~/router/guards')
    const paths = ROUTES.map(r => r.path.replace(/\/\*$/, ''))
    for (const prefix of [...Object.keys(MODULE_ROUTES), ...Object.keys(ZONE_ROUTES)]) {
      expect(paths.some(p => p === prefix || p.startsWith(prefix + '/')), prefix).toBe(true)
    }
  })
  it('주소를 직접 치고 들어온 첫 이동 — 로그인한 사용자면 모듈 목록을 받아 판정한다', async () => {
    api.me = user()
    api.modules = { modules: [{ id: 'files', name: 'f', icon: '', route: '/files', type: 'builtin', requires: [], enabled: true }] }
    expect(await runGuards({ path: '/wiki', matched: true })).toBe('/')
    expect(api.calls).toContain('/api/platform/modules')
    expect(await runGuards({ path: '/files', matched: true })).toBeNull()
  })
  it('모듈 목록을 못 받으면(일시 오류) 판정을 미루고 그대로 보낸다', async () => {
    api.me = user()
    api.modules = new Error('503')
    expect(await runGuards({ path: '/wiki', matched: true })).toBeNull()
    expect(platformStore.getState().loaded).toBe(false)
  })
})

describe('모듈 목록 — 실패·지연·사용자 변경(감사 #93·#97)', () => {
  const mods = (ids: string[]) => ({ modules: ids.map(id => ({ id, name: id, icon: '', route: `/${id}`, type: 'builtin', requires: [], enabled: true })) })
  const asked = () => api.calls.filter(c => c === '/api/platform/modules').length

  it('실패하면 오류를 다시 발생시키고(레이아웃이 안내), 가드는 30초 동안 다시 대기하지 않는다', async () => {
    api.modules = new Error('down')
    await expect(fetchModules()).rejects.toThrow('down')
    api.calls = []; api.me = user()
    expect(await runGuards({ path: '/chat', matched: true })).toBeNull()
    expect(await runGuards({ path: '/chat', matched: true })).toBeNull()
    expect(asked()).toBe(1)
  })

  it('응답이 지연되면 제한 시간 후 판정 없이 이동하고, 뒤늦게 도착한 목록으로 이후 이동을 판정한다', async () => {
    let release!: () => void
    api.modulesGate = new Promise<void>((r) => { release = r })
    api.me = user(); api.modules = mods(['files'])
    _resetModuleRetry(20)
    expect(await runGuards({ path: '/chat', matched: true })).toBeNull()
    expect(platformStore.getState().loaded).toBe(false)
    release()
    await vi.waitFor(() => expect(platformStore.getState().loaded).toBe(true))
    expect(await runGuards({ path: '/chat', matched: true })).toBe('/')
    expect(asked()).toBe(1)
  })

  it('동시에 호출해도 요청은 하나다', async () => {
    api.modules = mods(['files'])
    await Promise.all([fetchModules(), fetchModules()])
    expect(asked()).toBe(1)
  })

  it('같은 탭에서 다른 사용자가 로그인하면 이전 사용자의 목록을 비우고, 지연된 이전 응답을 저장하지 않는다', async () => {
    authStore.setState({ user: user({ id: 'admin', is_admin: true }) as any })
    api.modules = mods(['files', 'chat'])
    await fetchModules()
    expect(isModuleEnabled('chat')).toBe(true)
    authStore.setState({ user: null })
    expect(platformStore.getState()).toMatchObject({ modules: [], loaded: false })
    authStore.setState({ user: user({ id: 'a' }) as any })
    const late = fetchModules()
    authStore.setState({ user: user({ id: 'b' }) as any })
    await late
    expect(platformStore.getState().loaded).toBe(false)
    api.modules = mods(['files'])
    await fetchModules()
    expect(isModuleEnabled('chat')).toBe(false)
    authStore.setState({ user: user({ id: 'b', display_name: 'B' }) as any })     // 같은 사용자의 정보 갱신
    expect(platformStore.getState().loaded).toBe(true)
  })
})

describe('setup.global', () => {
  it('최초 설정 전이면 /setup, 끝났으면 /setup → /', async () => {
    api.setup = { needs_setup: true }
    expect(await setupGuard({ path: '/', matched: true })).toBe('/setup')
    expect(await setupGuard({ path: '/setup', matched: true })).toBeNull()
    resetSharedState(); api.setup = { needs_setup: false }
    expect(await setupGuard({ path: '/setup', matched: true })).toBe('/')
  })
  it('상태는 한 번만 묻고, 실패하면 설정 끝난 것으로', async () => {
    api.setup = new Error('down')
    expect(await setupGuard({ path: '/setup', matched: true })).toBe('/')
    // 실패한 응답은 캐시하지 않음(일시 오류일 수 있음) — 다음 이동에서 재조회
    await setupGuard({ path: '/', matched: true })
    expect(api.calls.filter(c => c === '/api/setup/status').length).toBe(2)
  })
})

describe('순서(auth → module → setup)', () => {
  it('첫 이동에서 사용자 정보를 먼저 읽는다(plugins/auth.ts)', async () => {
    api.me = user()
    authStore.setState({ user: null, loading: true })
    expect(await runGuards({ path: '/mail', matched: true })).toBeNull()
    expect(api.calls[0]).toBe('/api/auth/me')
  })
  it('로그인 안 한 상태로 최초 설정 전이면: /mail → /login, 그다음 /login → /setup', async () => {
    api.setup = { needs_setup: true }
    expect(await runGuards({ path: '/mail', matched: true })).toBe('/login?redirect=%2Fmail')
    expect(await runGuards({ path: '/login', matched: true })).toBe('/setup')
  })
})
