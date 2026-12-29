// 관리 › 사람·권한 › 사용자 › Git 계정 연결 — 상태 표시 · 지정(PUT) · 해제 · 토큰 범위 부족 안내. $fetch 는 가짜.
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[], state: {} as any, fail: null as string | null }))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const f = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    if (opts?.method === 'PUT') {
      if (api.fail) throw Object.assign(new Error('409'), { status: 409, data: { detail: api.fail } })
      const login = opts.body.login
      api.state = { ...api.state, gitea_login: login, resolved: login, via: login ? 'explicit' : null }
    }
    return api.state
  }
  return { ...real, $fetch: Object.assign(f, { raw: f, native: fetch, create: () => f }) }
})
const { AdminUserGitModal } = await import('~/components/admin/AdminUserGitModal')
const { i18n } = await import('~/i18n')
const t = (k: string) => i18n.t(k)

beforeEach(() => {
  api.calls = []; api.fail = null
  api.state = { gitea_configured: true, gitea_login: null, resolved: null, via: null, error: null, token_scopes_missing: [], scope_warning: null }
})
const open = () => render(<AdminUserGitModal user={{ id: 'u1', username: 'kim' }} />)

describe('Git 계정 연결', () => {
  it('연결 없음 → 지정 → 해제', async () => {
    open()
    await screen.findByText(t('admin.users.git.none'))
    fireEvent.change(screen.getByPlaceholderText('gitea-login'), { target: { value: ' kim-dev ' } })
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    await screen.findByText('kim-dev')
    expect(api.calls.at(-1)).toMatchObject({ url: '/api/admin/users/u1/gitea', opts: { method: 'PUT', body: { login: 'kim-dev' } } })
    fireEvent.click(screen.getByRole('button', { name: t('admin.users.git.unlink') }))
    await waitFor(() => expect(api.calls.at(-1)?.opts?.body).toEqual({ login: null }))
    await screen.findByText(t('admin.users.git.none'))
  })

  it('서버의 거부 사유와 토큰 범위 부족 안내를 표시한다', async () => {
    api.state = { ...api.state, scope_warning: '범위 부족' }
    api.fail = '이미 다른 사용자(lee)에 연결되어 있습니다'
    open()
    await screen.findByText('범위 부족')
    fireEvent.change(screen.getByPlaceholderText('gitea-login'), { target: { value: 'lee-dev' } })
    fireEvent.click(screen.getByRole('button', { name: t('common.save') }))
    await screen.findByText(api.fail)
  })
})
