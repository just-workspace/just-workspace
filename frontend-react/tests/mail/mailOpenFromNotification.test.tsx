// 메일 화면이 표시된 상태에서 새 메일 알림(?open=)으로 이동하면 해당 메일을 연다
import { describe, it, expect, vi } from 'vitest'
import { act, render, waitFor } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'

const calls = vi.hoisted(() => [] as string[])
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const f = async (url: string) => {
    calls.push(url)
    if (url === '/api/mail/oauth/providers') return {}
    if (url === '/api/mail/accounts') return [{ id: 'acc', email: 'a@x.io', display_name: 'A', is_default: true, protocol: 'imap' }]
    if (url.startsWith('/api/mail/mailboxes')) return { mailboxes: [{ id: 'INBOX', name: 'INBOX', role: 'inbox', unread: 0, total: 0 }] }
    if (url === '/api/mail/messages' || url.endsWith('/thread')) return { messages: [], total: 0 }
    if (/^\/api\/mail\/messages\/77(\?|$)/.test(url)) {
      return { id: '77', subject: 's', from_: [], to: [], cc: [], reply_to: [], bcc: [], references: [], attachments: [], text_body: 'x', html_body: null, received_at: null, is_unread: false }
    }
    if (/scheduled|drafts|signatures/.test(url)) return []
    if (/labels/.test(url)) return { labels: [] }
    return {}
  }
  const $fetch = Object.assign(f, { raw: f, native: fetch, create: () => f })
  return { ...real, $fetch }
})

const { default: MailPage } = await import('~/pages/mail/index')
const { isMobileStore } = await import('~/composables/useIsMobile')
const { setUser } = await import('~/composables/useAuth')

describe('메일 화면 · 알림 링크', () => {
  it('?open= 이 추가되면 메일 본문을 조회한다', async () => {
    isMobileStore.setState({ isMobile: false })
    setUser({ id: 'u1', username: 'qa', display_name: 'QA', email: null } as any)
    const router = createMemoryRouter([{ path: '/mail', element: <MailPage /> }], { initialEntries: ['/mail'] })
    render(<RouterProvider router={router} />)
    await waitFor(() => expect(calls.some(u => u === '/api/mail/messages')).toBe(true))
    await act(async () => { await router.navigate('/mail?account=acc&mailbox=INBOX&open=77') })
    await waitFor(() => expect(calls.some(u => /\/api\/mail\/messages\/77/.test(u))).toBe(true))
  })
})
