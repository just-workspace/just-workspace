// AiAdminSettings(관리 › AI › AI 연결·모델 의 본문, 소유 = AI 모듈): 설정·상태·연결을 조회하여 모델 행·상태 배지·연결 목록·기능별 모델·도구 스위치를 렌더링하고,
// 도구 묶음 스위치는 즉시 PUT /api/ai/governance(전체 허용이면 빈 목록), 기능별 모델은 PUT /api/ai/model-defaults. $fetch 는 모의(mock).
import { describe, it, expect, vi, beforeEach } from 'vitest'
import { screen, waitFor, fireEvent, act } from '@testing-library/react'
import { renderInRouter } from '../ui/helpers'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[] }))
const CONNS = vi.hoisted(() => ({
  default_ref: 'c1:m1', advanced_ref: '', local_only: false,
  connections: [
    { id: 'c1', name: '사내 LLM', kind: 'compatible', base_url: 'http://x', auth_mode: 'api_key', wif: {}, enabled: true,
      models: [{ id: 'm1', label: '', ref: 'c1:m1', external: false }], options: { max_tokens: 0, effort: '', refusal_fallback: true },
      has_key: false, key_hint: '', external: false },
    { id: 'c2', name: '외부 Claude', kind: 'anthropic', base_url: '', auth_mode: 'wif', wif: {}, enabled: true,
      models: [{ id: 'claude-x', label: 'Claude X', ref: 'c2:claude-x', external: true }], options: { max_tokens: 0, effort: '', refusal_fallback: true },
      has_key: true, key_hint: '', external: true },
  ],
  features: [{ key: 'inline', label: '화면 내 AI(쓰기 도우미)', description: '설명', plugin: null, ref: '', valid: false }],
}))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    if (url === '/api/ai/config' && !opts?.method) {
      return {
        kind: 'compatible', base_url: 'http://x', model: 'm1', advanced_model: '', max_tokens: 2048, external: false, has_key: false,
        governance: { allowed_tools: [], external_allow_data: false, allow_user_keys: false, daily_limit: 0, retention_days: 0 },
        available_tools: ['mail_search', 'files_read', 'web_search'], data_tools: ['mail_search'],
      }
    }
    if (url === '/api/ai/status') return { module_enabled: true }
    if (url === '/api/ai/connections' && !opts?.method) return CONNS
    if (url === '/api/ai/model-defaults') return CONNS
    if (url.startsWith('/api/ai/connections/') && url.endsWith('/test')) return { ok: true, status: 'ok', ms: 10, missing: [] }
    if (url === '/api/ai/config/test') return { ok: true, status: 'ok', ms: 2100, model: 'm1' }
    return {}
  }
  const $fetch = Object.assign(fake, { raw: fake, native: fetch, create: () => fake })
  return { ...real, $fetch }
})

const { AiAdminSettings } = await import('~/components/ai/AiAdminSettings')
const { i18n } = await import('~/i18n')

beforeEach(() => { api.calls = [] })

describe('AiAdminSettings', () => {
  it('불러온 뒤 모델 행과 느림 배지, 읽기만으로는 저장 요청 없음', async () => {
    renderInRouter(<AiAdminSettings />)
    await waitFor(() => expect(screen.getByText(/m1/)).toBeTruthy())
    await waitFor(() => expect(screen.getByText(i18n.t('aiAdmin.status.slow', { s: '2.1' }))).toBeTruthy())
    expect(api.calls.some(c => c.opts?.method === 'PUT')).toBe(false)
  })

  it('웹 검색 끄기 → 즉시 거버넌스 저장(허용 목록 = 나머지)', async () => {
    renderInRouter(<AiAdminSettings />)
    const sw = await screen.findByRole('switch', { name: i18n.t('aiAdmin.webSearch') })
    expect(sw.getAttribute('aria-checked')).toBe('true')
    await act(async () => { fireEvent.click(sw) })
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/ai/governance')).toBe(true))
    const put = api.calls.find(c => c.url === '/api/ai/governance')!
    expect(put.opts.method).toBe('PUT')
    expect(put.opts.body.allowed_tools).toEqual(['mail_search', 'files_read'])
  })

  it('연결 목록을 그리고 기능별 모델을 고르면 즉시 저장', async () => {
    renderInRouter(<AiAdminSettings />)
    await waitFor(() => expect(screen.getAllByTestId('ai-conn-row').length).toBe(2))
    expect(screen.getByText('외부 Claude')).toBeTruthy()
    const row = await screen.findByTestId('ai-feature-row')
    expect(row.textContent).toContain('화면 내 AI')
    const trigger = row.querySelector('button')!
    await act(async () => { fireEvent.click(trigger) })
    const opt = await screen.findByRole('option', { name: /외부 Claude · Claude X/ })
    await act(async () => { fireEvent.click(opt) })
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/ai/model-defaults')).toBe(true))
    const put = api.calls.find(c => c.url === '/api/ai/model-defaults')!
    expect(put.opts.method).toBe('PUT')
    expect(put.opts.body).toEqual({ features: { inline: 'c2:claude-x' } })
  })
})
