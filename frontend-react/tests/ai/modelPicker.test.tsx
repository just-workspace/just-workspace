// 대화별 모델 피커(AiModelPicker) — 연결별 묶음·기본 모델·개인 키 선택지, 선택하면 onSelectModel(ref).
//  이전 서버(model_groups 없음)는 현재 모델만 표시한다. 표시 이름 도우미(aiModelLabel·aiModelExternal).
import { describe, it, expect, vi } from 'vitest'
import { render, screen, fireEvent } from '@testing-library/react'

vi.mock('~/lib/router', async (orig) => {
  const real = await orig<typeof import('~/lib/router')>()
  return { ...real, navigateTo: vi.fn() }
})

const { AiModelPicker, aiModelLabel, aiModelExternal } = await import('~/components/ai/AiModelPicker')
const { i18n } = await import('~/i18n')
const t = (k: string, v?: Record<string, unknown>) => i18n.t(k, v)

const STATUS = {
  module_enabled: true, configured: true, provider_kind: 'anthropic', model: 'claude-opus-5-5', external: true, is_admin: false,
  allow_user_keys: true, external_allow_data: false, needs_consent: false, tools: [],
  default_ref: 'c1:claude-opus-5-5', selected_ref: '', effective_ref: 'c1:claude-opus-5-5',
  model_groups: [
    { connection_id: 'c1', name: 'Anthropic', kind: 'anthropic', external: true,
      models: [{ ref: 'c1:claude-opus-5-5', id: 'claude-opus-5-5', label: 'Claude Opus 5.5', external: true, vision: true, is_default: true }] },
    { connection_id: 'c2', name: '사내 GPU', kind: 'ollama', external: false,
      models: [{ ref: 'c2:qwen3:32b', id: 'qwen3:32b', label: '', external: false, vision: false }] },
  ],
  personal_model: { ref: 'personal', configured: true, blocked: false, model: 'gpt-x', kind: 'openai', external: true },
} as any

describe('AiModelPicker 대화별 모델', () => {
  it('연결별 묶음과 기본 모델·개인 키를 보이고, 고르면 참조를 넘긴다', () => {
    const onSelect = vi.fn()
    render(<AiModelPicker status={STATUS} toolsEnabled={false} selectedRef="" onSelectModel={onSelect} />)
    expect(screen.getByRole('group', { name: 'Anthropic' })).toBeTruthy()
    expect(screen.getByRole('group', { name: '사내 GPU' })).toBeTruthy()
    // 기본 모델 선택지에 지금 기본 모델 이름
    const def = screen.getByRole('option', { name: new RegExp(t('ai.picker.useDefault')) })
    expect(def.getAttribute('aria-selected')).toBe('true')
    expect(def.textContent).toContain('Claude Opus 5.5')
    // 표시 이름이 없으면 모델 ID
    fireEvent.click(screen.getByRole('option', { name: /qwen3:32b/ }))
    expect(onSelect).toHaveBeenCalledWith('c2:qwen3:32b')
    fireEvent.click(screen.getByRole('option', { name: /gpt-x/ }))
    expect(onSelect).toHaveBeenCalledWith('personal')
  })

  it('고른 모델에 표시', () => {
    render(<AiModelPicker status={STATUS} toolsEnabled={false} selectedRef="c2:qwen3:32b" />)
    expect(screen.getByRole('option', { name: /qwen3:32b/ }).getAttribute('aria-selected')).toBe('true')
    expect(screen.getByRole('option', { name: new RegExp(t('ai.picker.useDefault')) }).getAttribute('aria-selected')).toBe('false')
  })

  it('이전 서버 응답(model_groups 없음)은 현재 모델만', () => {
    const { model_groups: _g, personal_model: _p, ...old } = STATUS
    render(<AiModelPicker status={{ ...old, allow_user_keys: false }} toolsEnabled={false} />)
    expect(screen.getByText('claude-opus-5-5')).toBeTruthy()
    expect(screen.queryByRole('option', { name: new RegExp(t('ai.picker.useDefault')) })).toBeNull()
  })

  it('표시 이름·외부 여부 도우미', () => {
    expect(aiModelLabel(STATUS, 'c1:claude-opus-5-5')).toBe('Claude Opus 5.5')
    expect(aiModelLabel(STATUS, 'c2:qwen3:32b')).toBe('qwen3:32b')
    expect(aiModelLabel(STATUS, 'personal')).toBe('gpt-x')
    expect(aiModelLabel(STATUS, 'nope:x')).toBeNull()
    expect(aiModelExternal(STATUS, 'c2:qwen3:32b')).toBe(false)
    expect(aiModelExternal(STATUS, 'c1:claude-opus-5-5')).toBe(true)
  })
})
