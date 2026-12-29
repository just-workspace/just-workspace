// 관리 › 인프라 › 메일 발송 — 알림 메일 카드: 서버 값 표시, 변경 후 저장 요청
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[] }))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const f = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    if (url === '/api/admin/settings/notify-email') return { enabled: true, delay_minutes: 10, delay_min: 1, delay_max: 1440 }
    if (url === '/api/setup/features') return { builtin_mailserver: true }
    return {}
  }
  const $fetch = Object.assign(f, { raw: f, native: fetch, create: () => f })
  return { ...real, $fetch }
})

const { default: AdminMailPage } = await import('~/pages/admin/mail')
const { setUser } = await import('~/composables/useAuth')

beforeEach(() => {
  api.calls = []
  setUser({ id: 'a', username: 'admin', display_name: '관리자', email: null, primary_email: null, avatar_url: null, recovery_email: null, is_admin: true, last_login_at: null })
})

describe('알림 메일 카드', () => {
  it('대기 시간을 변경해 저장한다', async () => {
    render(<RouterProvider router={createMemoryRouter([{ path: '*', element: <AdminMailPage /> }], { initialEntries: ['/admin/mail'] })} />)
    const input = await screen.findByLabelText(/알림 후 대기 시간/) as HTMLInputElement
    expect(input.value).toBe('10')
    fireEvent.change(input, { target: { value: '30' } })
    const save = screen.getAllByRole('button', { name: '저장' }).filter(b => !(b as HTMLButtonElement).disabled)
    expect(save.length).toBeGreaterThan(0)
    save.forEach(b => fireEvent.click(b))
    await waitFor(() => expect(api.calls.find(c => c.opts?.method === 'PATCH' && c.url.endsWith('/notify-email'))?.opts.body).toEqual({ enabled: true, delay_minutes: 30 }))
  })
})
