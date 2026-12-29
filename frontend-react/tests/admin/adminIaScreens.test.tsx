// 관리 화면 개편 — 사용자 표의 로그인 방식·2단계 인증 열, 상태 탭, 구성 요소별 사용량, 백업 구역, 로그인 정책으로 이동한 기능
import { describe, it, expect, beforeEach, vi } from 'vitest'
import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import type { ReactNode } from 'react'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[], routes: {} as Record<string, (opts?: any) => unknown> }))
vi.mock('~/lib/api', async (orig) => {
  const fake = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    return api.routes[`${opts?.method ?? 'GET'} ${url}`]?.(opts) ?? {}
  }
  return { ...(await orig<object>()), $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})
vi.mock('~/composables/useDialog', async orig => ({ ...(await orig<object>()), confirmBox: async () => true }))

const { i18n } = await import('~/i18n')
const { authStore } = await import('~/composables/useAuth')
const { AdminUsersTable } = await import('~/components/admin/AdminUsersTable')
const { mfaBadge } = await import('~/components/admin/adminUsers')
const { AdminStorageUsage, usageTiming } = await import('~/components/admin/AdminStorageUsage')
const { AdminBackup, backupItems } = await import('~/components/admin/AdminBackup')
const { AdminSecPolicy } = await import('~/components/admin/security/AdminSecPolicy')
const { default: AdminUsersPage } = await import('~/pages/admin/users')

const t = (k: string, p?: any) => i18n.t(k, p)
const USER = { id: 'a', username: 'kim', display_name: '김', email: 'k@example.com', recovery_email: null, is_admin: false, is_active: true, created_at: null, status: 'active' as const }
const show = (el: ReactNode, path = '/admin/users') => render(<RouterProvider router={createMemoryRouter([{ path: '*', element: el }], { initialEntries: [path] })} />)
const sent = (method: string, url: string) => api.calls.filter(c => c.url === url && (c.opts?.method ?? 'GET') === method)

beforeEach(() => {
  api.calls = []; api.routes = {}
  authStore.setState({ user: { id: 'me', username: 'me', is_admin: true } as any })
})

describe('사용자', () => {
  it('로그인 방식과 2단계 인증을 표시하고, 사용할 수 없는 방식을 구분한다', () => {
    const row = { ...USER, login_methods: [{ kind: 'local' as const, disabled: true }, { kind: 'idp' as const, name: '회사 계정' }], mfa: 'duo' as const, mfa_methods: ['duo' as const, 'totp' as const] }
    render(<AdminUsersTable users={[row]} selected={new Set()} sortKey="name" sortDir={1} menuItems={() => []} />)
    expect(screen.getByText('로컬').className).toContain('line-through')
    expect(screen.getByText('로컬').closest('td')!.title).toBe('로컬(사용할 수 없음) · 회사 계정')
    expect(screen.getByText('Duo').title).toBe('Duo · OTP 앱')
    // 값을 반환하지 않는 서버에서는 "없음"으로 단정하지 않는다
    expect(mfaBadge(USER, t)).toBeNull()
  })

  it('?filter=pending 은 승인 대기 탭을 열고, 관리자 필터는 유지된다', async () => {
    api.routes['GET /api/admin/users'] = () => ({ users: [USER], total: 1, page: 1 })
    show(<AdminUsersPage />, '/admin/users?filter=pending')
    await waitFor(() => expect(sent('GET', '/api/admin/users')[0]?.opts.params).toMatchObject({ status: 'pending' }))
    expect(screen.getByRole('tab', { name: /승인 대기/ }).getAttribute('aria-selected')).toBe('true')
    fireEvent.click(screen.getByRole('tab', { name: /전체/ }))
    fireEvent.click(screen.getByRole('button', { name: '관리자' }))
    await waitFor(() => {
      const p = sent('GET', '/api/admin/users').at(-1)!.opts.params
      expect([p.role, p.status]).toEqual(['admin', undefined])
    })
  })
})

describe('저장소·백업', () => {
  it('사용량은 측정이 끝날 때까지 다시 조회하며, 확인할 수 없는 항목을 표시한다', async () => {
    usageTiming.pollMs = 5
    let n = 0
    api.routes['GET /api/admin/storage/usage'] = () => (++n < 3
      ? { components: null, measured_at: null, measuring: true }
      : { components: [{ key: 'storage', bytes: 2048 }, { key: 'gitea', bytes: null }], measured_at: 1, measuring: false })
    render(<AdminStorageUsage />)
    expect(await screen.findByText('2.0 KB')).toBeTruthy()
    expect(screen.getByText('확인할 수 없음')).toBeTruthy()
    // 자동 조회는 재인증 창을 표시하지 않는다
    expect(sent('GET', '/api/admin/storage/usage')[1].opts.headers).toEqual({ 'X-Background': '1' })
    fireEvent.click(screen.getByRole('button', { name: '다시 측정' }))
    await waitFor(() => expect(sent('GET', '/api/admin/storage/usage').at(-1)!.opts.params).toEqual({ refresh: 1 }))
  })

  it('측정에 실패하면 반복하여 조회하지 않고 오류를 표시한다', async () => {
    api.routes['GET /api/admin/storage/usage'] = () => ({ components: [], measured_at: 1, measuring: false })
    render(<AdminStorageUsage />)
    expect(await screen.findByText('사용량을 측정하지 못했습니다')).toBeTruthy()
    expect(api.calls).toHaveLength(1)
  })

  it('예약 설정은 변경한 값만 바로 저장하고, 거부되면 되돌린다', async () => {
    api.routes['GET /api/admin/backup'] = () => ({ backups: [{ id: 'b', created_at: '2026-12-01T00:00:00Z', status: 'partial', kind: 'scheduled', size_bytes: 1, error: '메일: 시간 초과', components: { files: 'skip: network', mail: 'fail', db: 'ok' } }] })
    api.routes['GET /api/admin/backup/schedule/config'] = () => ({ enabled: true, hour_utc: 18, retention_days: 30, include_files: true, target: '/backups' })
    render(<AdminBackup />)
    const files = await screen.findByRole('switch', { name: /파일 저장소 포함/ })
    fireEvent.click(files)
    await waitFor(() => expect(sent('PUT', '/api/admin/backup/schedule/config').map(c => c.opts.body)).toEqual([{ include_files: false }]))
    await waitFor(() => expect((files as HTMLButtonElement).disabled).toBe(false))
    expect(files.getAttribute('aria-checked')).toBe('false')
    api.routes['PUT /api/admin/backup/schedule/config'] = () => { throw new Error('403') }
    const daily = screen.getByRole('switch', { name: /예약 백업/ })
    fireEvent.click(daily)
    await waitFor(() => expect(sent('PUT', '/api/admin/backup/schedule/config')).toHaveLength(2))
    await waitFor(() => expect(daily.getAttribute('aria-checked')).toBe('true'))
    expect(screen.getByText(/메일 · 실패/)).toBeTruthy()
    expect(screen.getByText('메일: 시간 초과')).toBeTruthy()
    expect(backupItems({ files: 'skip: x', other: 'ok', mail: 'fail', db: 'ok' }).map(i => `${i.key}:${i.state}`)).toEqual(['db:ok', 'mail:fail', 'files:skip', 'other:ok'])
  })
})

describe('로그인 정책', () => {
  it('비밀번호 로그인 차단과 전체 강제 로그아웃이 있다', async () => {
    api.routes['GET /api/admin/auth/local-login'] = () => ({ disabled: false, break_glass: [], break_glass_unusable: [] })
    api.routes['GET /api/admin/settings/security-policy'] = () => ({ require_2fa: 'off', idle_timeout_minutes: 0 })
    api.routes['POST /api/admin/sessions/logout-all'] = () => ({ users_affected: 3 })
    show(<AdminSecPolicy />, '/admin/security/policy')
    expect(await screen.findByRole('switch', { name: /비밀번호 로그인 차단|모든 사용자/ })).toBeTruthy()
    const box = screen.getByRole('region', { name: t('admin.users.logoutAllButton') })
    fireEvent.click(within(box).getByRole('button'))
    await waitFor(() => expect(sent('POST', '/api/admin/sessions/logout-all')).toHaveLength(1))
  })
})
