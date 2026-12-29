// 메뉴 구성 — 레일 묶음(플러그인은 manifest category), 개인 설정·관리 콘솔의 묶음, 도달할 수 없는 화면의 부재,
// 미설치 구역·비활성 모듈의 숨김, 이전 주소의 이동, 관리 셸(묶음 탭·설정 검색·모바일 칩), 명령 팔레트.
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'

const shell = vi.hoisted(() => ({ desktop: false }))
vi.mock('~/composables/useDesktopShell', async (orig) => ({
  ...await orig<typeof import('~/composables/useDesktopShell')>(),
  isDesktopShellNow: () => shell.desktop,
}))
import { fireEvent, render, renderHook, screen, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import type { ReactNode } from 'react'

const api = vi.hoisted(() => ({ calls: [] as string[] }))
vi.mock('~/lib/api', async (orig) => {
  const fake = async (url: string) => { api.calls.push(url); return {} }
  return { ...(await orig<object>()), $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})

const { platformStore } = await import('~/composables/usePlatform')
const { siteConfigStore } = await import('~/composables/useSiteConfig')
const { authStore } = await import('~/composables/useAuth')
const { adminOpsStore } = await import('~/composables/useAdminOps')
const { isMobileStore } = await import('~/composables/useIsMobile')
const { useNav, NAV_GROUPS } = await import('~/composables/useNav')
const { mergeToolItems, railToolItems } = await import('~/composables/useRailTools')
const { useSettingsNav, groupTabLabel } = await import('~/composables/useSettingsNav')
const { securityRedirect, securitySection } = await import('~/components/admin/security/securityRoutes')
const { AdminGroupChips, AdminGroupTabs } = await import('~/components/layout/AdminGroupBar')
const { LayoutSettingsNav } = await import('~/components/layout/SettingsNav')
const { LayoutMobileTabBar } = await import('~/components/layout/MobileTabBar')
const { AdminGroupCards } = await import('~/components/admin/AdminGroupCards')
const { CommandPalette } = await import('~/components/CommandPalette')
const { ROUTES } = await import('~/router/routes')
const { setAppRouter } = await import('~/lib/router')

type Mod = { id: string; name: string; icon: string; route: string; type: string; requires: string[]; enabled: boolean; category?: string; order?: number | null }
const mod = (id: string, category: string, extra: Partial<Mod> = {}): Mod => ({ id, name: id, icon: 'puzzle', route: `/${id}`, type: 'builtin', requires: [], enabled: true, category, ...extra })
const plugin = (id: string, category: string, order: number | null = null) => mod(id, category, { type: 'plugin', route: `/p/${id}`, order })
const BUILTINS = [
  mod('mail', 'communication'), mod('chat', 'communication'), mod('ai', 'ai'), mod('meetings', 'communication'), mod('files', 'content'),
  mod('calendar', 'collaboration'), mod('contacts', 'collaboration'), mod('git', 'system'), mod('board', 'collaboration'),
  mod('tasks', 'collaboration'), mod('wiki', 'collaboration'), mod('rbi', 'system'),
]
const ZONES = ['core', 'mail', 'chat', 'calendar', 'docs', 'meetings', 'git', 'ai', 'sso', 'rbi']
const OPS = {
  loaded: true, pending: 2, users: { pending: 2, active: 37, suspended: 1, open_invites: 0 }, backup: null,
  ssl: { installed: true, notAfter: null, days: 21, source: 'file', unknown: false }, services: { ok: 11, total: 12, downNames: ['git'] },
}

function renderAt(path: string, el: ReactNode) {
  const router = createMemoryRouter([{ path: '*', element: el }], { initialEntries: [path] })
  setAppRouter(router as any)
  return { router, ...render(<RouterProvider router={router} />) }
}
const nav = (scope: 'settings' | 'admin') => renderHook(() => useSettingsNav(scope)).result.current

beforeEach(() => {
  api.calls = []
  authStore.setState({ user: { id: 'u', username: 'u', is_admin: true } as any })
  platformStore.setState({ loaded: true, modules: BUILTINS as any })
  siteConfigStore.setState({ zones: ZONES })
  adminOpsStore.setState({ ops: OPS as any, fetchedAt: Date.now() })
  isMobileStore.setState({ isMobile: false })
})
afterEach(() => { setAppRouter(null); siteConfigStore.setState({ zones: null }) })

describe('레일 묶음', () => {
  it('플러그인은 category 로 묶고, 없거나 알 수 없는 값이면 기타에 표시한다', () => {
    platformStore.setState({ loaded: true, modules: [...BUILTINS, plugin('t1', 'tools', 10), plugin('c2', 'creative', 20), plugin('c1', 'creative', 10), plugin('s1', 'security'), plugin('x1', 'plugin'), plugin('x2', 'unknown')] as any })
    const { result } = renderHook(() => useNav())
    expect(NAV_GROUPS.map(g => g.key)).toEqual(['communication', 'content', 'work', 'creative', 'security', 'plugin', 'tools', 'system'])
    expect(result.current.groups.map(g => [g.key, g.items.map(i => i.id)])).toEqual([
      ['communication', ['mail', 'chat', 'calendar', 'meetings', 'contacts']], ['content', ['files', 'wiki', 'board']], ['work', ['tasks', 'git', 'ai']],
      ['creative', ['c1', 'c2']], ['security', ['s1']], ['plugin', ['x1', 'x2']], ['tools', ['t1']], ['system', ['admin']],
    ])
    // 격리 브라우저는 워크스페이스 메뉴에 표시하지 않는다(외부 출처의 링크)
    expect(result.current.flat.some(i => i.id === 'rbi')).toBe(false)
  })

  it('도구 묶음은 플러그인과 외부 링크를 order 순으로 표시한다', () => {
    const order: Record<string, number | null> = { a: 10, b: 60, c: null }
    const ext = railToolItems({ rbiUrl: 'https://rbi.example.com/', netlabUrl: 'https://lab.example.com', rbiLabel: 'R', netlabLabel: 'N' })
    expect(mergeToolItems<{ id: string }>([{ id: 'a' }, { id: 'b' }, { id: 'c' }], id => order[id], ext).map(i => i.id)).toEqual(['a', 'rbi', 'netlab', 'b', 'c'])
  })

  it('모바일 전체 시트는 레일과 같은 묶음이며 관리는 관리자에게만 표시한다', () => {
    platformStore.setState({ loaded: true, modules: [...BUILTINS, plugin('t1', 'tools')] as any })
    const open = () => { fireEvent.click(screen.getByRole('button', { name: '전체' })); return within(screen.getByRole('dialog')) }
    const first = renderAt('/', <LayoutMobileTabBar />)
    let sheet = open()
    for (const label of ['소통', '자료', '업무', '도구']) expect(sheet.getByText(label)).toBeTruthy()
    expect(sheet.getByRole('button', { name: 't1' })).toBeTruthy()
    expect(sheet.getByRole('button', { name: '관리' })).toBeTruthy()
    first.unmount()
    authStore.setState({ user: { id: 'u', username: 'u', is_admin: false } as any })
    renderAt('/', <LayoutMobileTabBar />)
    sheet = open()
    expect(sheet.queryByText('관리')).toBeNull()
    expect(sheet.getByRole('button', { name: '프로필' })).toBeTruthy()
  })
})

describe('개인 설정과 관리 콘솔의 메뉴', () => {
  it('묶음과 순서', () => {
    expect(nav('settings').groups.map(g => [g.label, g.items.map(i => i.to.replace('/settings/', ''))])).toEqual([
      ['내 계정', ['account', 'security', 'notifications', 'display']], ['연결', ['apps']], ['앱별 설정', ['mail', 'calendar', 'chat']], ['AI', ['ai', 'ai/memory', 'ai/mcp']],
    ])
    expect(nav('admin').groups.map(g => [groupTabLabel(g), g.items.map(i => i.to.replace('/admin/', ''))])).toEqual([
      ['개요', ['dashboard']],
      ['사람·권한', ['users', 'groups', 'scim']],
      ['로그인·보안', ['security/policy', 'security/sources', 'security/mfa', 'security/apps', 'security/ssl']],
      ['워크스페이스', ['settings', 'branding', 'dashboard-layout', 'modules']],
      ['AI', ['ai', 'ai-ops']],
      ['인프라', ['mail', 'storage', 'rbi', 'app-build']],
      ['시스템', ['system', 'zones', 'update', 'logs']],
    ])
  })

  it('설정·관리의 모든 화면이 메뉴에 있고, 메뉴의 모든 항목에 해당하는 화면이 있다', () => {
    // 설정 › 데스크톱 앱은 데스크톱 앱 안에서만 표시한다
    expect(nav('settings').flat.some(i => i.to === '/settings/desktop')).toBe(false)
    shell.desktop = true
    const items = [...nav('settings').flat, ...nav('admin').flat].map(i => i.to)
    shell.desktop = false
    const screens = ROUTES.filter(r => /^\/(admin|settings)\//.test(r.path) && !r.redirect).map(r => r.path.replace(/\/\*$/, ''))
    // 하위 경로가 있는 화면(/admin/security/*)은 그 아래의 항목으로 도달한다
    expect(screens.filter(p => !items.some(to => to === p || to.startsWith(p + '/')))).toEqual([])
    expect(items.filter(to => !screens.some(p => to === p || to.startsWith(p + '/')))).toEqual([])
    expect(new Set(items).size).toBe(items.length)
  })

  it('미설치 구역과 비활성 모듈의 항목은 표시하지 않는다', () => {
    siteConfigStore.setState({ zones: ['core'] })
    platformStore.setState({ loaded: true, modules: BUILTINS.map(m => ({ ...m, enabled: m.id !== 'chat' })) as any })
    expect(nav('settings').groups.map(g => g.key)).toEqual(['account', 'connect', 'modules'])
    expect(nav('settings').flat.some(i => i.to === '/settings/chat')).toBe(false)
    const admin = nav('admin')
    expect(admin.groups.some(g => g.key === 'ai')).toBe(false)
    expect(admin.flat.some(i => i.to === '/admin/rbi')).toBe(false)
    // 구역과 업데이트는 구역의 설치 여부와 무관하게 표시한다
    for (const to of ['/admin/zones', '/admin/update', '/admin/modules']) expect(admin.flat.some(i => i.to === to)).toBe(true)
  })

  it('모든 항목을 이름과 키워드로 검색할 수 있다', () => {
    for (const scope of ['settings', 'admin'] as const) {
      const n = nav(scope)
      for (const it of n.flat) for (const q of [it.label, ...it.keywords!]) expect(n.find(q).some(m => m.to === it.to), `${it.to} ${q}`).toBe(true)
    }
    const where = (q: string) => nav('admin').find(q).map(m => m.to)
    expect(where('LDAP')).toEqual(['/admin/security/sources', '/admin/zones'])
    for (const [q, to] of [['Duo', '/admin/security/mfa'], ['비상 계정', '/admin/security/policy'], ['SAML', '/admin/security/apps'], ['인증서', '/admin/security/ssl'], ['TURN', '/admin/system'], ['MCP', '/admin/ai-ops'], ['신원 확인', '/admin/users']]) expect(where(q)).toContain(to)
  })

  it('확인이 필요한 항목에만 배지를 표시한다', () => {
    const { result, rerender } = renderHook(() => useSettingsNav('admin'))
    const meta = (to: string) => result.current.flat.find(i => i.to === to)!.meta
    expect([meta('/admin/users'), meta('/admin/security/ssl'), meta('/admin/system')]).toEqual(['2', 'D-21', '1'])
    adminOpsStore.setState({ ops: { ...OPS, pending: 0, ssl: { ...OPS.ssl, days: 80 }, services: { ok: 12, total: 12, downNames: [] } } as any, fetchedAt: Date.now() })
    rerender()
    expect([meta('/admin/users'), meta('/admin/security/ssl'), meta('/admin/system')]).toEqual([undefined, undefined, undefined])
  })
})

describe('이전 주소', () => {
  it('/admin/security 와 ?tab= 은 해당 화면으로 이동하며 시험 로그인의 결과를 유지한다', () => {
    const to = (query: Record<string, string>, path = '/admin/security') => securityRedirect(path, query)
    expect(to({})).toBe('/admin/security/policy')
    expect(to({ tab: 'general' })).toBe('/admin/security/policy')
    expect(to({ tab: 'mfa' })).toBe('/admin/security/mfa')
    expect(to({ tab: 'apps' })).toBe('/admin/security/apps')
    expect(to({ tab: 'idp', idp_test: 'h 1' })).toBe('/admin/security/sources?idp_test=h%201')
    expect(to({ tab: 'toString' })).toBe('/admin/security/policy')
    expect(to({}, '/admin/security/unknown')).toBe('/admin/security/policy')
    expect(to({ tab: 'mfa' }, '/admin/security/ssl')).toBeNull()
    expect([securitySection('/admin/security/mfa/'), securitySection('/admin/security')]).toEqual(['mfa', null])
  })

  it('1.1.0 의 주소는 모두 유지된다', () => {
    const known = new Set(ROUTES.map(r => r.path.replace(/\/\*$/, '')))
    const old = ['', '/ai', '/ai-ops', '/app-build', '/branding', '/dashboard', '/dashboard-layout', '/groups', '/logs', '/mail', '/modules', '/plugins', '/rbi', '/scim', '/security', '/settings', '/storage', '/system', '/update', '/users', '/zones'].map(p => '/admin' + p)
    expect(old.filter(p => !known.has(p))).toEqual([])
  })
})

describe('관리 셸', () => {
  it('묶음 탭은 첫 항목으로 이동하고 왼쪽 메뉴는 현재 묶음만 표시한다', async () => {
    const { router } = renderAt('/admin/groups', <><AdminGroupTabs /><LayoutSettingsNav scope="admin" groupKey="people" /></>)
    const tabs = screen.getByRole('tablist', { name: '관리 묶음' })
    expect(within(tabs).getByRole('tab', { name: '사람·권한' }).getAttribute('aria-selected')).toBe('true')
    const side = screen.getByRole('navigation', { name: '사람·권한' })
    expect(within(side).getAllByRole('link').map(a => a.getAttribute('href'))).toEqual(['/admin/users', '/admin/groups', '/admin/scim'])
    expect(within(side).getByRole('link', { name: '그룹' }).getAttribute('aria-current')).toBe('page')
    fireEvent.click(within(tabs).getByRole('tab', { name: '로그인·보안' }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/admin/security/policy'))
  })

  it('설정 검색은 전체 묶음을 대상으로 하며, 결과 목록이 탭 줄의 스크롤 영역에 잘리지 않는다', async () => {
    const { router } = renderAt('/admin/users', <AdminGroupTabs />)
    const input = screen.getByRole('combobox', { name: '설정 검색' })
    fireEvent.change(input, { target: { value: 'Duo' } })
    const option = screen.getByRole('option', { name: /2단계 인증/ })
    expect(option.textContent).toContain('로그인·보안')
    expect(screen.getByRole('tablist').contains(option)).toBe(false)
    // 한글 조합을 확정하는 Enter 로는 이동하지 않는다
    fireEvent.keyDown(input, { key: 'Enter', isComposing: true })
    expect(router.state.location.pathname).toBe('/admin/users')
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(router.state.location.pathname).toBe('/admin/security/mfa'))
  })

  it('모바일은 칩과 하위 항목 선택 상자로 이동한다. 항목이 하나인 묶음에는 선택 상자가 없다', async () => {
    const { router, unmount } = renderAt('/admin/users', <AdminGroupChips />)
    fireEvent.click(screen.getByRole('button', { name: /사용자/ }))
    fireEvent.click(within(screen.getByRole('dialog', { name: '사람·권한' })).getByRole('menuitemradio', { name: /그룹/ }))
    await waitFor(() => expect(router.state.location.pathname).toBe('/admin/groups'))
    unmount()
    renderAt('/admin/dashboard', <AdminGroupChips />)
    expect(screen.getByRole('tab', { name: '개요' }).getAttribute('aria-selected')).toBe('true')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('개요의 묶음 카드는 개요를 제외한 모든 항목을 표시한다', () => {
    renderAt('/admin/dashboard', <AdminGroupCards />)
    const links = within(screen.getByRole('region', { name: '관리 묶음' })).getAllByRole('link')
    expect(links.map(a => a.getAttribute('href'))).toEqual(nav('admin').flat.map(i => i.to).filter(to => to !== '/admin/dashboard'))
    expect(links.find(a => a.getAttribute('href') === '/admin/security/ssl')!.textContent).toContain('D-21')
  })
})

describe('명령 팔레트', () => {
  const search = (q: string) => fireEvent.change(screen.getByRole('textbox'), { target: { value: q } })

  it('관리자에게만 관리 항목을 표시하며, 관리 API 를 호출하지 않는다', () => {
    adminOpsStore.setState({ fetchedAt: 0 })
    const { unmount } = renderAt('/', <CommandPalette />)
    search('SSL')
    expect(screen.getByText('SSL 인증서')).toBeTruthy()
    expect(screen.getByText('관리 · 로그인·보안')).toBeTruthy()
    // 재인증을 켠 설치에서 관리 API 를 호출하면 Ctrl+K 를 누를 때 재인증 창이 표시된다
    expect(api.calls.filter(u => u.startsWith('/api/admin'))).toEqual([])
    unmount()
    authStore.setState({ user: { id: 'u', username: 'u', is_admin: false } as any })
    renderAt('/', <CommandPalette />)
    search('SSL')
    expect(screen.queryByText('SSL 인증서')).toBeNull()
  })
})
