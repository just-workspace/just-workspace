// 관리 › 사람·권한 › SCIM 프로비저닝 — 대상 목록(상태·건수) · 추가 모달(토큰·범위·그룹) · 수정 시 토큰 유지 · 연결 확인 결과 ·
// 지금 동기화 · 삭제 확인. $fetch 는 가짜.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor, within } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[], fail: null as string | null }))
const dlg = vi.hoisted(() => ({ answer: true, asked: [] as string[] }))

const TARGET = {
  id: 't1', name: '사내 IdP', base_url: 'https://idp.example.com/scim/v2', has_token: true, enabled: true,
  scope: 'all', group_ids: [], push_groups: false, deactivate_on_remove: true,
  last_run_at: '2026-11-30T01:02:00Z', last_status: 'partial', last_error: 'POST /Users → HTTP 400: bad',
  last_counts: { created: 2, failed: 1 },
  counts: { users_active: 5, users_inactive: 1, user_errors: 1, groups: 0, group_errors: 0 },
}

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const f = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    if (url === '/api/admin/scim/targets' && !opts?.method) return { targets: [TARGET], running: false, allow_internal: false, interval_minutes: 15 }
    if (url === '/api/admin/groups') return { groups: [{ id: 'g1', name: '개발팀' }, { id: 'g2', name: '운영팀' }] }
    if (url.startsWith('/api/admin/scim/targets') && opts?.method && api.fail) {
      throw Object.assign(new Error('400'), { status: 400, data: { detail: api.fail } })
    }
    if (url === '/api/admin/scim/targets/t1/test') {
      return { ok: false, error: 'GET /Users → HTTP 401', steps: [{ step: 'service_provider_config', ok: true }, { step: 'users', ok: false, error: 'GET /Users → HTTP 401' }] }
    }
    if (url === '/api/admin/scim/targets/t1/sync') return { queued: true, running: false }
    if (url === '/api/admin/scim/targets/t1' && !opts?.method) {
      return { ...TARGET, recent_errors: [{ at: null, kind: 'user', ref: 'alice', message: 'POST /Users → HTTP 400: bad' }], failing: [{ kind: 'user', ref: 'alice', error: 'HTTP 400', at: null }] }
    }
    return { ...TARGET }
  }
  const $fetch = Object.assign(f, { raw: f, native: fetch, create: () => f })
  return { ...real, $fetch }
})
vi.mock('~/composables/useDialog', () => ({ confirmBox: async (m: string) => { dlg.asked.push(m); return dlg.answer }, promptBox: async () => null, alertBox: async () => true }))

const { default: AdminScimPage } = await import('~/pages/admin/scim')
const { setUser } = await import('~/composables/useAuth')
const { toastStore } = await import('~/composables/useToast')

function renderPage() {
  const router = createMemoryRouter([{ path: '*', element: <AdminScimPage /> }], { initialEntries: ['/admin/scim'] })
  return render(<RouterProvider router={router} />)
}
const toasts = () => toastStore.getState().toasts.map((x: any) => `${x.type}:${x.message ?? x.title}`)

beforeEach(() => {
  api.calls = []; api.fail = null
  dlg.answer = true; dlg.asked = []
  toastStore.setState({ toasts: [] } as any)
  setUser({ id: 'a', username: 'admin', display_name: '관리자', email: null, primary_email: null, avatar_url: null, recovery_email: null, is_admin: true, last_login_at: null })
})

describe('관리 › 사람·권한 › SCIM 프로비저닝', () => {
  it('대상 목록: 주소 · 상태 · 건수 · 마지막 오류', async () => {
    renderPage()
    const row = await screen.findByTestId('scim-target-t1')
    expect(row.textContent).toContain('https://idp.example.com/scim/v2')
    expect(row.textContent).toContain('일부 실패')
    expect(row.textContent).toContain('활성 5 · 비활성 1 · 그룹 0')
    expect(row.textContent).toContain('실패 1건')
    expect(row.textContent).toContain('POST /Users → HTTP 400: bad')
  })

  it('대상 추가: 토큰·그룹 범위를 보낸다', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: '대상 추가' }))
    const form = screen.getByRole('form', { name: 'SCIM 대상 설정' })
    const inputs = form.querySelectorAll('input')
    fireEvent.change(inputs[0], { target: { value: 'IdP2' } })
    fireEvent.change(inputs[1], { target: { value: 'https://scim.example.com/v2' } })
    fireEvent.change(form.querySelector('input[type="password"]')!, { target: { value: 'tok' } })
    fireEvent.click(screen.getByLabelText('선택한 그룹의 구성원'))
    fireEvent.click(await screen.findByLabelText('운영팀'))
    fireEvent.click(screen.getByRole('button', { name: '추가' }))
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/admin/scim/targets' && c.opts?.method === 'POST')).toBe(true))
    const body = api.calls.find(c => c.opts?.method === 'POST')!.opts.body
    expect(body).toMatchObject({ name: 'IdP2', base_url: 'https://scim.example.com/v2', token: 'tok', scope: 'groups', group_ids: ['g2'], deactivate_on_remove: true })
  })

  it('수정: 토큰을 건드리지 않으면 보내지 않는다 · 거부 사유는 서버 문구 그대로', async () => {
    renderPage()
    const row = await screen.findByTestId('scim-target-t1')
    fireEvent.click(within(row).getByRole('button', { name: '수정' }))
    expect(await screen.findByText('저장됨')).toBeTruthy()
    api.fail = 'https 주소만 쓸 수 있습니다'
    fireEvent.click(screen.getByRole('button', { name: '저장' }))
    await waitFor(() => expect(toasts()).toContain('error:https 주소만 쓸 수 있습니다'))
    const put = api.calls.find(c => c.url === '/api/admin/scim/targets/t1' && c.opts?.method === 'PUT')!
    expect(put.opts.body.token).toBeUndefined()
    expect(put.opts.body.clear_token).toBeUndefined()
  })

  it('연결 확인 결과 · 지금 동기화 · 삭제는 확인 뒤', async () => {
    renderPage()
    fireEvent.click(await screen.findByRole('button', { name: '연결 확인' }))
    const res = await screen.findByTestId('scim-test-t1')
    expect(res.textContent).toContain('연결 실패')
    expect(res.textContent).toContain('GET /Users → HTTP 401')

    fireEvent.click(screen.getByRole('button', { name: '지금 동기화' }))
    await waitFor(() => expect(toasts()).toContain('success:동기화를 요청했습니다. 잠시 뒤 새로 고침하십시오.'))

    fireEvent.click(screen.getByRole('button', { name: '상태' }))
    expect((await screen.findByTestId('scim-detail-t1')).textContent).toContain('alice')

    dlg.answer = false
    fireEvent.click(screen.getByRole('button', { name: '삭제' }))
    await waitFor(() => expect(dlg.asked.length).toBe(1))
    expect(api.calls.some(c => c.opts?.method === 'DELETE')).toBe(false)
    dlg.answer = true
    fireEvent.click(screen.getByRole('button', { name: '삭제' }))
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/admin/scim/targets/t1' && c.opts?.method === 'DELETE')).toBe(true))
  })
})
