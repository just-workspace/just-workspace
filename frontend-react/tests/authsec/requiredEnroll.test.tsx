// 2단계 인증이 필수인 계정의 등록 — 화면을 열면 등록 창이 바로 열린다. 요청 수 제한(429)으로 거부되면 잠시 후 다시 시도한다.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, act } from '@testing-library/react'

const api = vi.hoisted(() => ({ calls: [] as string[], limited: 0 }))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: Record<string, any>) => {
    api.calls.push(`${opts?.method ?? 'GET'} ${url}`)
    if (url === '/api/auth/2fa/status') return { enabled: false, recovery_total: 10, recovery_remaining: 0, required: true }
    if (url === '/api/auth/2fa/setup') {
      if (api.limited-- > 0) throw Object.assign(new Error('429'), { statusCode: 429 })
      return { secret: 'JBSWY3DPEHPK3PXPJBSWY3DPEHPK3PXP', otpauth_url: 'otpauth://x', qr_data_url: 'data:image/png;base64,AA==' }
    }
    return {}
  }
  return { ...real, $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})
const { SettingsTwoFactor } = await import('~/components/settings/SettingsTwoFactor')

const setups = () => api.calls.filter(c => c === 'POST /api/auth/2fa/setup').length
const pass = (ms: number) => act(async () => { await vi.advanceTimersByTimeAsync(ms) })

beforeEach(() => { api.calls.length = 0; api.limited = 0; vi.useFakeTimers() })
afterEach(() => { vi.useRealTimers() })

describe('2단계 인증이 필수인 계정의 등록', () => {
  it('화면을 열면 등록 창이 열린다', async () => {
    render(<SettingsTwoFactor autoEnroll />)
    await pass(50)
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(setups()).toBe(1)
  })

  it('429 이면 2초 후 다시 시도하여 창을 연다', async () => {
    api.limited = 2
    render(<SettingsTwoFactor autoEnroll />)
    await pass(50)
    expect(screen.queryByRole('dialog')).toBeNull()
    await pass(4100)
    expect(screen.getByRole('dialog')).toBeTruthy()
    expect(setups()).toBe(3)
  })

  it('계속 거부되면 중단하고 [활성화] 단추를 남긴다', async () => {
    api.limited = 99
    render(<SettingsTwoFactor autoEnroll />)
    await pass(10_000)
    expect(setups()).toBe(4)
    expect(screen.queryByRole('dialog')).toBeNull()
    expect(screen.getAllByRole('button').length).toBeGreaterThan(0)
  })
})
