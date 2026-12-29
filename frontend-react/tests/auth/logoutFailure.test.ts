// 로그아웃 요청 실패 — 서버 세션이 남았으면 알리고 화면·소켓은 그대로, 401 은 이미 로그아웃된 것으로 진행.
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { createMemoryRouter } from 'react-router'

const api = vi.hoisted(() => ({
  calls: [] as { url: string; opts?: Record<string, any> }[],
  routes: {} as Record<string, (opts?: Record<string, any>) => unknown>,
}))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: Record<string, any>) => {
    api.calls.push({ url, opts })
    const h = api.routes[url]
    if (!h) return {}
    return h(opts)
  }
  const $fetch = Object.assign(fake, { raw: fake, native: fetch, create: () => fake })
  return { ...real, $fetch }
})

const push = vi.hoisted(() => ({
  webReleased: false,
  calls: [] as string[],
}))
vi.mock('~/composables/usePwa', () => ({
  releasePushOnLogout: async () => { push.calls.push('web-release'); return push.webReleased },
  subscribePush: async () => { push.calls.push('web-subscribe'); return true },
}))

const { authStore, logout, onBeforeLogout } = await import('~/composables/useAuth')
const { toastStore } = await import('~/composables/useToast')
const { setAppRouter } = await import('~/lib/router')

const ME = { id: 'u1', username: 'qa', display_name: null, email: null, primary_email: null, avatar_url: null, recovery_email: null, is_admin: false, last_login_at: null }
const fail = (status?: number) => () => { throw Object.assign(new Error(String(status ?? 'network')), status ? { statusCode: status } : {}) }

function routerAt(url: string) {
  const router = createMemoryRouter([{ path: '*', element: null }], { initialEntries: [url] })
  setAppRouter(router)
  return router
}

let cleaned: number
let off: () => void
beforeEach(() => {
  api.calls.length = 0
  api.routes = {}
  push.webReleased = false; push.calls.length = 0
  cleaned = 0
  off?.()
  off = onBeforeLogout(() => { cleaned++ })
  toastStore.setState({ toasts: [] })
  authStore.setState({ user: ME as any, loading: false })
  try { localStorage.setItem('ws_token', 't') } catch { /* ignore */ }
})

describe('logout', () => {
  it('성공하면 소켓 정리·토큰 삭제·사용자 비움·/login 이동, true', async () => {
    const router = routerAt('/mail')
    api.routes['/api/auth/logout'] = () => ({ ok: true })
    expect(await logout()).toBe(true)
    expect(cleaned).toBe(1)
    expect(authStore.getState().user).toBeNull()
    expect(localStorage.getItem('ws_token')).toBeNull()
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/login'))
  })

  it('502·네트워크 오류면 오류 토스트를 띄우고 로그인 상태·소켓·화면을 그대로 둔다, false', async () => {
    for (const st of [502, undefined]) {
      const router = routerAt('/mail')
      toastStore.setState({ toasts: [] })
      api.routes['/api/auth/logout'] = fail(st)
      const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
      expect(await logout()).toBe(false)
      spy.mockRestore()
      expect(authStore.getState().user?.id).toBe('u1')
      expect(cleaned).toBe(0)
      expect(router.state.location.pathname).toBe('/mail')
      const toasts = toastStore.getState().toasts
      expect(toasts.some(t => t.type === 'error')).toBe(true)
    }
  })

  it('실패하면 앞에서 푼 푸시 구독을 되살리고, 풀지 않은 것은 건드리지 않는다', async () => {
    routerAt('/mail')
    api.routes['/api/auth/logout'] = fail(502)
    const spy = vi.spyOn(console, 'error').mockImplementation(() => {})
    push.webReleased = true
    expect(await logout()).toBe(false)
    await vi.waitFor(() => expect(push.calls).toEqual(expect.arrayContaining(['web-subscribe'])))

    push.calls.length = 0
    push.webReleased = false
    expect(await logout()).toBe(false)
    await new Promise(r => setTimeout(r, 0))
    expect(push.calls).toEqual(['web-release'])
    spy.mockRestore()
  })

  it('성공하면 푸시 구독을 되살리지 않는다', async () => {
    routerAt('/mail')
    api.routes['/api/auth/logout'] = () => ({ ok: true })
    push.webReleased = true
    expect(await logout()).toBe(true)
    await new Promise(r => setTimeout(r, 0))
    expect(push.calls).toEqual(['web-release'])
  })

  it('401 은 이미 로그아웃된 것으로 보고 정상 진행', async () => {
    const router = routerAt('/mail')
    api.routes['/api/auth/logout'] = fail(401)
    expect(await logout()).toBe(true)
    expect(authStore.getState().user).toBeNull()
    expect(cleaned).toBe(1)
    await vi.waitFor(() => expect(router.state.location.pathname).toBe('/login'))
  })
})
