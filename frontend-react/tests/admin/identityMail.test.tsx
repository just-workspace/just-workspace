// 관리 › 사람·권한 › 사용자 ⋮ › 신원 확인 메일 — 양식, 받는 주소, 이전 발송, 발송과 양식 저장
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const api = vi.hoisted(() => ({
  calls: [] as { url: string; method: string; body: any }[], to: 'applicant@example.net' as string | null, fail: false,
  template: { subject: null as string | null, body: null as string | null },
}))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: any) => {
    const method = opts?.method || 'GET'
    api.calls.push({ url, method, body: opts?.body })
    if (method === 'GET') return { to: api.to, status: 'pending', reply_to: 'admin@example.com', template: api.template, last_sent_at: '2026-12-28T00:00:00Z', sent_count: 2 }
    if (method === 'POST' && api.fail) throw Object.assign(new Error('x'), { data: { detail: 'SMTP 오류' } })
    return { message: '보냈습니다' }
  }
  const $fetch = Object.assign(fake, { raw: fake, native: fetch, create: () => fake })
  return { ...real, $fetch }
})

import { AdminIdentityMailModal } from '~/components/admin/AdminIdentityMailModal'

const user = { id: 'p1', username: 'applicant', display_name: '신청자' }
const send = () => screen.getByRole('button', { name: '보내기' }) as HTMLButtonElement

describe('AdminIdentityMailModal', () => {
  beforeEach(() => { Object.assign(api, { calls: [], to: 'applicant@example.net', fail: false, template: { subject: null, body: null } }) })

  it('저장된 양식이 없으면 기본 문구를 치환 항목 그대로 표시하고, 수정한 내용을 보낸 뒤 양식으로 저장한다', async () => {
    const onClose = vi.fn()
    render(<AdminIdentityMailModal user={user} onClose={onClose} />)
    expect(await screen.findByText('applicant@example.net')).toBeTruthy()
    expect(screen.getByText(/2회/)).toBeTruthy()
    const subject = (screen.getByLabelText('제목') as HTMLInputElement).value
    expect(subject).toContain('{site}')
    expect((screen.getByLabelText('본문') as HTMLTextAreaElement).value).toContain('{name}')
    fireEvent.change(screen.getByLabelText('본문'), { target: { value: '수정한 본문' } })
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(send())
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(api.calls.filter(c => c.method !== 'GET')).toEqual([
      { url: '/api/admin/users/p1/identity-mail', method: 'POST', body: { subject, body: '수정한 본문', reply_to: 'admin@example.com' } },
      { url: '/api/admin/identity-mail/template', method: 'PUT', body: { subject: null, body: '수정한 본문' } },
    ])
  })

  it('저장된 양식을 사용한다', async () => {
    api.template = { subject: '저장한 제목', body: null }
    render(<AdminIdentityMailModal user={user} />)
    expect(((await screen.findByLabelText('제목')) as HTMLInputElement).value).toBe('저장한 제목')
    fireEvent.click(screen.getByRole('button', { name: '기본 문구로 되돌리기' }))
    expect((screen.getByLabelText('제목') as HTMLInputElement).value).toContain('{site}')
  })

  it('복구 이메일이 없으면 보낼 수 없다', async () => {
    api.to = null
    render(<AdminIdentityMailModal user={user} />)
    await screen.findByText('사용할 수 있는 복구 이메일이 없습니다')
    expect(send().disabled).toBe(true)
  })

  it('발송에 실패하면 사유를 표시하고 창을 유지한다', async () => {
    api.fail = true
    const onClose = vi.fn()
    render(<AdminIdentityMailModal user={user} onClose={onClose} />)
    await screen.findByText('applicant@example.net')
    fireEvent.click(send())
    expect((await screen.findByRole('alert')).textContent).toContain('SMTP 오류')
    expect(onClose).not.toHaveBeenCalled()
  })
})
