// 관리 › 시스템 › 서비스 상태 — 회의 TURN 인증서의 자동 반영 설정
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import AdminSystemPage from '~/pages/admin/system'
import { setUser } from '~/composables/useAuth'

const state = { livekit: true, fail: false, calls: [] as { url: string; method: string; body: any }[], cert: { autoreload: true, force_days: 3 } }

beforeEach(() => {
  Object.assign(state, { livekit: true, fail: false, calls: [], cert: { autoreload: true, force_days: 3 } })
  setUser({ id: 'a1', username: 'admin', display_name: '관리자', email: null, primary_email: null, avatar_url: null, recovery_email: null, is_admin: true, last_login_at: null })
  vi.stubGlobal('fetch', vi.fn(async (input: any, init?: any) => {
    const url = typeof input === 'string' ? input : input?.url ?? String(input)
    const method = (init?.method || input?.method || 'GET').toUpperCase()
    const body = typeof init?.body === 'string' ? JSON.parse(init.body) : init?.body
    const json = (b: unknown, status = 200) => new Response(JSON.stringify(b), { status, headers: { 'content-type': 'application/json' } })
    if (url.includes('/ops/livekit-cert')) {
      if (method === 'PUT') {
        state.calls.push({ url, method, body })
        if (state.fail) return json({ detail: '저장 오류' }, 400)
        Object.assign(state.cert, body)
      }
      return json(state.cert)
    }
    if (url.includes('/api/setup/services')) return json({ services: state.livekit ? [{ service: 'livekit', present: true, running: true, status: 'Up' }] : [] })
    return json({ services: [] })
  }))
})

const show = () => render(<RouterProvider router={createMemoryRouter([{ path: '/', element: <AdminSystemPage /> }])} />)

describe('회의 TURN 인증서의 자동 반영', () => {
  it('자동 재시작을 끄면 저장하고 기한 선택을 비활성화한다', async () => {
    show()
    fireEvent.click(await screen.findByRole('switch', { name: '자동 재시작' }))
    await waitFor(() => expect(state.calls.map(c => c.body)).toEqual([{ autoreload: false }]))
    await waitFor(() => expect(screen.getByRole('switch', { name: '자동 재시작' }).getAttribute('aria-checked')).toBe('false'))
  })

  it('저장에 실패하면 이전 값을 유지한다', async () => {
    state.fail = true
    show()
    fireEvent.click(await screen.findByRole('switch', { name: '자동 재시작' }))
    await waitFor(() => expect(state.calls).toHaveLength(1))
    expect(screen.getByRole('switch', { name: '자동 재시작' }).getAttribute('aria-checked')).toBe('true')
  })

  it('회의 서버가 없는 설치에는 표시하지 않는다', async () => {
    state.livekit = false
    show()
    await screen.findByText('관리할 컨테이너가 없습니다')
    expect(screen.queryByText('회의 TURN 인증서의 자동 반영')).toBeNull()
  })
})
