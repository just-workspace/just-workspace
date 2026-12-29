/**
 * AI 시스템 설정 — 관리 › AI › AI 연결·모델(/admin/ai). 자기완결, 본 화면에서만 사용.
 *  ① 워크스페이스 모델 — 행(min 52): 워크스페이스 기본 · 워크스페이스 고급(이름 600 + "로컬/외부 · 연결 · 모델" 12 muted, 상태 배지
 *     정상 success · 느림 n.ns warning · 연결 안 됨 danger — POST /api/ai/config/test 로 측정), 개인 API 키 허용 스위치.
 *     행 ⋮ 메뉴 "변경" → 등록 연결의 노출 모델 중에서 선택하는 모달(PUT /api/ai/model-defaults).
 *  ② 제공자 연결 — 관리자가 등록한 연결 목록(복수). 행: 이름 + "로컬/외부 · 종류 · 모델 n개", 상태 배지(POST …/test),
 *     활성화 스위치, ⋮(설정·연결 시험·삭제). 설정 모달 = 종류·인증(API 키 | Anthropic ID 페더레이션)·주소·노출 모델 선택
 *     (제공자 목록을 조회하여 체크 또는 직접 입력)·출력 토큰·Anthropic 추론 강도·거절 시 전환.
 *  ③ 기능별 모델 — AI 를 사용하는 기능마다 모델 지정(비우면 기본 모델). 로컬 모델만 쓰기이면 외부 모델은 선택할 수 없다.
 *  ④ 도구 허용 — 스위치 행: 메일·파일·캘린더 검색(웹 검색 외의 데이터 도구 전부) · 웹 검색. 즉시 저장 + "저장됨 ✓".
 *  ⑤ 한도 — 사용자당 하루 요청(0 = 제한 없음)·대화 보관(선택), 카드 푸터 저장.
 * 모듈 활성화/비활성화는 '모듈 관리'에서만 수행 — 본 화면에서는 상태 표시와 링크만 제공.
 */
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { retryOnNoResponse } from '~/utils/netRetry'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { useAiLabels } from '~/composables/useAiLabels'
import { errText } from '~/utils/errText'
import { NuxtLink } from '~/components/NuxtLink'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiCheckbox } from '~/components/ui/Checkbox'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiIcon } from '~/components/ui/Icon'
import { UiInput } from '~/components/ui/Input'
import { UiMenu } from '~/components/ui/Menu'
import { UiModal } from '~/components/ui/Modal'
import { UiPasswordInput } from '~/components/ui/PasswordInput'
import { UiSelect, type SelectOption } from '~/components/ui/Select'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiStatusDot } from '~/components/ui/StatusDot'
import { UiSwitch } from '~/components/ui/Switch'

const PROVIDERS = [
  { kind: 'anthropic', label: 'Anthropic', needsKey: true, needsBase: false },
  { kind: 'openai', label: 'OpenAI', needsKey: true, needsBase: false },
  { kind: 'gemini', label: 'Google Gemini', needsKey: true, needsBase: false },
  { kind: 'ollama', label: '로컬 LLM (Ollama)', needsKey: false, needsBase: true },
  { kind: 'compatible', label: 'OpenAI 호환', needsKey: true, needsBase: true },
]
const providerOptions = PROVIDERS.map(p => ({ value: p.kind, label: p.label }))
const kindLabel = (k: string) => PROVIDERS.find(p => p.kind === k)?.label || k

/** type="number" 입력 값 변환 — 숫자가 아니면 문자열 그대로 */
function looseToNumber(v: string): number | string {
  const n = parseFloat(v)
  return Number.isNaN(n) ? v : n
}

interface Wif { organization_id: string; federation_rule_id: string; workspace_id: string; service_account_id: string; subject: string; audience: string; token_type: string }
const EMPTY_WIF: Wif = { organization_id: '', federation_rule_id: '', workspace_id: '', service_account_id: '', subject: '', audience: '', token_type: '' }

interface Cfg {
  kind: string; model: string; advanced_model: string; external: boolean
  connectionName: string; defaultRef: string; advancedRef: string
  external_allow_data: boolean; allow_user_keys: boolean; daily_limit: number; retention_days: number
  availableTools: string[]; dataTools: string[]; allowedTools: string[]
}
const EMPTY_CFG: Cfg = {
  kind: '', model: '', advanced_model: '', external: false, connectionName: '', defaultRef: '', advancedRef: '',
  external_allow_data: false, allow_user_keys: false, daily_limit: 0, retention_days: 0,
  availableTools: [], dataTools: [], allowedTools: [],
}

interface ModelEntry { id: string; label: string; vision?: boolean; ref?: string; external?: boolean }
export interface AiConnection {
  id: string; name: string; kind: string; base_url: string; auth_mode: string; wif: Wif; enabled: boolean
  models: ModelEntry[]; options: { max_tokens: number; effort: string; refusal_fallback: boolean }
  has_key: boolean; key_hint: string; external: boolean
}
interface Feature { key: string; label: string; description: string; plugin: string | null; ref: string; valid: boolean }
interface ConnPayload { connections: AiConnection[]; default_ref: string; advanced_ref: string; features: Feature[]; local_only: boolean }
const EMPTY_CONNS: ConnPayload = { connections: [], default_ref: '', advanced_ref: '', features: [], local_only: false }

interface Probe { ok: boolean; status: 'ok' | 'not_found' | 'unreachable' | 'unconfigured' | 'local_only' | 'disabled'; ms: number | null; model?: string; missing?: string[] }

interface Edit {
  open: boolean; id: string | null; name: string; kind: string; base_url: string; api_key: string
  authMode: string; wifOrg: string; wifRule: string; wifWs: string; wifAcct: string
  models: ModelEntry[]; fetched: string[]; manual: string
  max_tokens: number | string; effort: string; refusalFallback: boolean
  probing: boolean; saving: boolean; wifTesting: boolean
}
const EMPTY_EDIT: Edit = {
  open: false, id: null, name: '', kind: 'anthropic', base_url: '', api_key: '',
  authMode: 'api_key', wifOrg: '', wifRule: '', wifWs: '', wifAcct: '',
  models: [], fetched: [], manual: '', max_tokens: 0, effort: '', refusalFallback: true,
  probing: false, saving: false, wifTesting: false,
}
interface Pick { open: boolean; which: 'default' | 'advanced'; value: string; saving: boolean }
interface Limits { daily: string | number; retention: string }

export function AiAdminSettings() {
  const { t } = useI18n()
  const { toolLabel } = useAiLabels()

  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [moduleEnabled, setModuleEnabled] = useState(false)
  const [cfg, setCfgState] = useState<Cfg>(EMPTY_CFG)
  // 이벤트 처리기에서 참조하는 현재 값
  const cfgRef = useRef(cfg)
  const setCfg = (next: Cfg) => { cfgRef.current = next; setCfgState(next) }
  const [conns, setConnsState] = useState<ConnPayload>(EMPTY_CONNS)
  const connsRef = useRef(conns)
  const setConns = (next: ConnPayload) => { connsRef.current = next; setConnsState(next) }

  const [probes, setProbes] = useState<{ base: Probe | null; adv: Probe | null }>({ base: null, adv: null })
  const [connProbes, setConnProbes] = useState<Record<string, Probe | null>>({})

  const [limits, setLimits] = useState<Limits>({ daily: '0', retention: '0' })
  const [limitsOrig, setLimitsOrig] = useState<Limits>({ daily: '0', retention: '0' })
  const [limitsSaving, setLimitsSaving] = useState(false)
  const [limitsSaved, setLimitsSaved] = useState(false)

  async function probe(advanced: boolean) {
    try { return await $fetch<Probe>('/api/ai/config/test', { method: 'POST', credentials: 'include', body: { advanced } }) }
    catch { return { ok: false, status: 'unreachable', ms: null, model: '' } as Probe }
  }
  async function probeAll() {
    setProbes({ base: null, adv: null })
    const base = await probe(false)
    setProbes(p => ({ ...p, base }))
    if (cfgRef.current.advanced_model) {
      const adv = await probe(true)
      setProbes(p => ({ ...p, adv }))
    }
  }
  async function probeConn(id: string) {
    setConnProbes(p => ({ ...p, [id]: null }))
    let r: Probe
    try { r = await $fetch<Probe>(`/api/ai/connections/${id}/test`, { method: 'POST', credentials: 'include' }) }
    catch { r = { ok: false, status: 'unreachable', ms: null } }
    setConnProbes(p => ({ ...p, [id]: r }))
    return r
  }
  function applyConns(r: Partial<ConnPayload> | null | undefined) {
    setConns({ ...EMPTY_CONNS, ...(r || {}), connections: r?.connections || [], features: r?.features || [] })
  }

  async function load() {
    setLoading(true)
    setLoadError('')
    try {
      // 응답 없는 일시 실패(모바일 백그라운드 중단 등)는 짧은 대기 후 재조회하고, 그래도 실패한 경우에만 불러오기 실패로 표시한다
      const [c, s, cn] = await Promise.all([
        retryOnNoResponse(() => $fetch<any>('/api/ai/config', { credentials: 'include' })),
        retryOnNoResponse(() => $fetch<any>('/api/ai/status', { credentials: 'include' })),
        retryOnNoResponse(() => $fetch<ConnPayload>('/api/ai/connections', { credentials: 'include' })).catch(() => EMPTY_CONNS),
      ])
      const next: Cfg = {
        ...cfgRef.current,
        kind: c.kind || '', model: c.model || '', advanced_model: c.advanced_model || '', external: !!c.external,
        connectionName: c.connection_name || '', defaultRef: c.default_ref || '', advancedRef: c.advanced_ref || '',
        external_allow_data: !!c.governance?.external_allow_data, allow_user_keys: !!c.governance?.allow_user_keys,
        daily_limit: c.governance?.daily_limit || 0, retention_days: c.governance?.retention_days || 0,
        availableTools: c.available_tools || [], dataTools: c.data_tools || [],
      }
      const allowed = c.governance?.allowed_tools || []
      next.allowedTools = allowed.length ? allowed : [...next.availableTools]
      setCfg(next)
      applyConns(cn)
      setModuleEnabled(s.module_enabled)
      const l = { daily: String(next.daily_limit), retention: String(next.retention_days) }
      setLimits(l)
      setLimitsOrig({ ...l })
      void probeAll()
      for (const x of connsRef.current.connections) if (x.enabled) void probeConn(x.id)
    } catch (e: any) {
      setLoadError(t('ai.admin.loadFailed', { msg: errText(e, e?.message || String(e)) }))
    } finally {
      setLoading(false)
    }
  }
  useEffect(() => { void load() }, []) // eslint-disable-line react-hooks/exhaustive-deps

  // ── 상태 배지 ──
  function badge(p: Probe | null | undefined): { tone: 'success' | 'warning' | 'danger' | 'neutral'; text: string } | null {
    if (!p) return null
    if (p.status === 'local_only') return { tone: 'warning', text: t('aiAdmin.status.localOnly') }
    if (p.status === 'unconfigured') return { tone: 'warning', text: t('aiAdmin.status.unconfigured') }
    if (p.status === 'disabled') return { tone: 'neutral', text: t('aiAdmin.status.disabled') }
    if (p.status === 'unreachable') return { tone: 'danger', text: t('aiAdmin.status.unreachable') }
    if (p.status === 'not_found') return { tone: 'danger', text: t('aiAdmin.status.notFound') }
    if ((p.ms ?? 0) > 1500) return { tone: 'warning', text: t('aiAdmin.status.slow', { s: ((p.ms ?? 0) / 1000).toFixed(1) }) }
    return { tone: 'success', text: t('aiAdmin.status.ok') }
  }
  const where = cfg.external ? t('aiAdmin.external') : t('aiAdmin.local')
  const baseBadge = badge(probes.base)
  const advBadge = badge(probes.adv)
  const conn = cfg.connectionName ? `${cfg.connectionName} · ` : (cfg.kind ? `${cfg.kind} · ` : '')

  /** 등록 연결의 노출 모델 — 기본·고급·기능별 선택지. 로컬 전용이면 외부 모델은 선택할 수 없다 */
  function modelOptions(): SelectOption[] {
    const out: SelectOption[] = []
    for (const c of connsRef.current.connections) {
      if (!c.enabled) continue
      for (const m of c.models) {
        const ext = m.external ?? c.external
        out.push({
          value: m.ref || `${c.id}:${m.id}`,
          label: `${c.name} · ${m.label || m.id}`,
          hint: ext ? t('aiAdmin.external') : t('aiAdmin.local'),
          disabled: connsRef.current.local_only && ext,
        })
      }
    }
    return out
  }

  // ── 기본·고급 모델 선택 ──
  const [pick, setPickState] = useState<Pick>({ open: false, which: 'default', value: '', saving: false })
  const pickRef = useRef(pick)
  const patchPick = (p: Partial<Pick>) => { pickRef.current = { ...pickRef.current, ...p }; setPickState(pickRef.current) }
  function openPick(which: 'default' | 'advanced') {
    const c = connsRef.current
    patchPick({ open: true, which, value: which === 'default' ? c.default_ref : c.advanced_ref, saving: false })
  }
  async function saveDefaults(body: Record<string, unknown>) {
    try {
      const r = await $fetch<ConnPayload>('/api/ai/model-defaults', { method: 'PUT', credentials: 'include', body })
      applyConns(r)
      addToast('success', t('ai.admin.saved'))
      await load()
      return true
    } catch (e: any) {
      addToast('error', t('ai.admin.saveFailed', { msg: errText(e, e?.message || String(e)) }))
      return false
    }
  }
  async function savePick(value: string) {
    patchPick({ saving: true })
    const p = pickRef.current
    const ok = await saveDefaults(p.which === 'default' ? { default_ref: value } : { advanced_ref: value })
    patchPick({ saving: false, ...(ok ? { open: false } : {}) })
  }

  // ── 기능별 모델 ──
  async function setFeature(key: string, ref: string) {
    setConns({ ...connsRef.current, features: connsRef.current.features.map(f => f.key === key ? { ...f, ref, valid: !!ref } : f) })
    await saveDefaults({ features: { [key]: ref } })
  }

  // ── 연결 모달 ──
  const [edit, setEditState] = useState<Edit>(EMPTY_EDIT)
  const editRef = useRef(edit)
  const patchEdit = (p: Partial<Edit>) => { editRef.current = { ...editRef.current, ...p }; setEditState(editRef.current) }
  const editDef = PROVIDERS.find(p => p.kind === edit.kind)
  const editing = edit.id ? conns.connections.find(c => c.id === edit.id) : undefined
  function openNew() {
    patchEdit({ ...EMPTY_EDIT, open: true })
  }
  function openEdit(c: AiConnection) {
    patchEdit({
      ...EMPTY_EDIT, open: true, id: c.id, name: c.name, kind: c.kind, base_url: c.base_url,
      authMode: c.auth_mode || 'api_key', wifOrg: c.wif?.organization_id || '', wifRule: c.wif?.federation_rule_id || '',
      wifWs: c.wif?.workspace_id || '', wifAcct: c.wif?.service_account_id || '',
      models: c.models.map(m => ({ id: m.id, label: m.label || '', ...(m.vision !== undefined ? { vision: m.vision } : {}) })),
      max_tokens: c.options?.max_tokens ?? 0, effort: c.options?.effort || '', refusalFallback: c.options?.refusal_fallback !== false,
    })
  }
  async function fetchModels() {
    const e = editRef.current
    patchEdit({ probing: true })
    try {
      const body: Record<string, string> = { kind: e.kind, base_url: e.base_url.trim() }
      if (e.api_key.trim()) body.api_key = e.api_key
      const r = e.id
        ? await $fetch<{ models: string[] }>(`/api/ai/connections/${e.id}/models`, { method: 'POST', credentials: 'include', body })
        : await $fetch<{ models: string[] }>('/api/ai/probe-models', { method: 'POST', credentials: 'include', body: { ...body, api_key: body.api_key || '' } })
      const models = r.models || []
      patchEdit({ fetched: models })
      if (!models.length) addToast('info', t('ai.admin.noModels'))
    } catch (err: any) {
      addToast('error', t('ai.admin.probeFailed', { msg: errText(err, err?.message || String(err)) }))
    } finally { patchEdit({ probing: false }) }
  }
  function toggleModel(id: string, on: boolean) {
    const list = editRef.current.models
    if (on && !list.some(m => m.id === id)) patchEdit({ models: [...list, { id, label: '' }] })
    else if (!on) patchEdit({ models: list.filter(m => m.id !== id) })
  }
  function addManual() {
    const id = editRef.current.manual.trim()
    if (!id) return
    toggleModel(id, true)
    patchEdit({ manual: '' })
  }
  function setModelLabel(id: string, label: string) {
    patchEdit({ models: editRef.current.models.map(m => m.id === id ? { ...m, label } : m) })
  }
  async function saveConn() {
    const e = editRef.current
    patchEdit({ saving: true })
    try {
      const body: Record<string, unknown> = {
        name: e.name.trim(), kind: e.kind, base_url: e.base_url.trim(), models: e.models,
        options: { max_tokens: Number(e.max_tokens) || 0, effort: e.effort, refusal_fallback: e.refusalFallback },
      }
      if (e.api_key.trim()) body.api_key = e.api_key
      if (e.kind === 'anthropic') {
        body.auth_mode = e.authMode
        body.wif = { org: e.wifOrg.trim(), rule: e.wifRule.trim(), workspace: e.wifWs.trim(), account: e.wifAcct.trim() }
      }
      if (e.id) await $fetch(`/api/ai/connections/${e.id}`, { method: 'PUT', credentials: 'include', body })
      else await $fetch('/api/ai/connections', { method: 'POST', credentials: 'include', body })
      patchEdit({ open: false })
      addToast('success', t('ai.admin.saved'))
      await load()
    } catch (err: any) {
      addToast('error', t('ai.admin.saveFailed', { msg: errText(err, err?.message || String(err)) }))
    } finally { patchEdit({ saving: false }) }
  }
  async function testWif() {
    const e = editRef.current
    const c = e.id ? connsRef.current.connections.find(x => x.id === e.id) : undefined
    if (!c || c.auth_mode !== 'wif' || e.wifOrg.trim() !== c.wif.organization_id || e.wifRule.trim() !== c.wif.federation_rule_id
      || e.wifWs.trim() !== c.wif.workspace_id || e.wifAcct.trim() !== c.wif.service_account_id) {
      addToast('info', t('ai.admin.wifSaveFirst'))
      return
    }
    patchEdit({ wifTesting: true })
    try {
      const r = await $fetch<{ ok: boolean; error?: string }>(`/api/ai/connections/${c.id}/wif-test`, { method: 'POST', credentials: 'include' })
      if (r.ok) addToast('success', t('ai.admin.wifOk'))
      else addToast('error', t('ai.admin.wifFail', { msg: r.error || '' }))
    } catch (err: any) {
      addToast('error', t('ai.admin.wifFail', { msg: errText(err, err?.message || String(err)) }))
    } finally { patchEdit({ wifTesting: false }) }
  }
  async function setEnabled(c: AiConnection, enabled: boolean) {
    try {
      const r = await $fetch<ConnPayload>(`/api/ai/connections/${c.id}`, { method: 'PUT', credentials: 'include', body: { enabled } })
      applyConns(r)
      if (enabled) void probeConn(c.id)
    } catch (err: any) {
      addToast('error', t('ai.admin.saveFailed', { msg: errText(err, err?.message || String(err)) }))
    }
  }
  async function removeConn(c: AiConnection) {
    if (!await confirmBox(t('aiAdmin.conn.deleteConfirm', { name: c.name }), { danger: true, confirmLabel: t('common.delete') })) return
    try {
      await $fetch(`/api/ai/connections/${c.id}`, { method: 'DELETE', credentials: 'include' })
      addToast('success', t('aiAdmin.conn.deleted'))
      await load()
    } catch (err: any) {
      addToast('error', t('ai.admin.saveFailed', { msg: errText(err, err?.message || String(err)) }))
    }
  }

  // ── 거버넌스(즉시 저장) ──
  const [govSaved, setGovSaved] = useState(false)
  const govTimer = useRef<ReturnType<typeof setTimeout> | null>(null)
  async function saveGovernance(extra: Record<string, unknown> = {}) {
    try {
      const c = cfgRef.current
      const allowed = c.allowedTools.length === c.availableTools.length ? [] : c.allowedTools
      await $fetch('/api/ai/governance', {
        method: 'PUT', credentials: 'include',
        body: { allowed_tools: allowed, external_allow_data: c.external_allow_data, allow_user_keys: c.allow_user_keys, ...extra },
      })
      setGovSaved(true)
      if (govTimer.current) clearTimeout(govTimer.current)
      govTimer.current = setTimeout(() => { setGovSaved(false) }, 2000)
      return true
    } catch (e: any) {
      addToast('error', t('ai.admin.saveFailed', { msg: errText(e, e?.message || String(e)) }))
      await load()
      return false
    }
  }
  function setGov(key: 'external_allow_data' | 'allow_user_keys', v: boolean) {
    setCfg({ ...cfgRef.current, [key]: v })
    void saveGovernance()
  }
  function setAllowed(tool: string, on: boolean) {
    const list = [...cfgRef.current.allowedTools]
    const i = list.indexOf(tool)
    if (on && i < 0) list.push(tool)
    else if (!on && i >= 0) list.splice(i, 1)
    setCfg({ ...cfgRef.current, allowedTools: list })
    void saveGovernance()
  }
  const WEB = 'web_search'
  const searchTools = cfg.availableTools.filter(x => x !== WEB)
  const searchOn = searchTools.length > 0 && searchTools.every(x => cfg.allowedTools.includes(x))
  const webOn = cfg.allowedTools.includes(WEB)
  const hasWeb = cfg.availableTools.includes(WEB)
  function setGroup(group: 'search' | 'web', on: boolean) {
    const c = cfgRef.current
    const tools = group === 'web' ? [WEB] : c.availableTools.filter(x => x !== WEB)
    const allowedTools = on ? [...new Set([...c.allowedTools, ...tools])] : c.allowedTools.filter(x => !tools.includes(x))
    setCfg({ ...c, allowedTools })
    void saveGovernance()
  }

  // ── 한도(카드 저장) ──
  const limitChanges = Number(limits.daily !== limitsOrig.daily) + Number(limits.retention !== limitsOrig.retention)
  const retentionOptions = (() => {
    const opts = [0, 30, 90, 180, 365].map(d => ({ value: String(d), label: d ? t('aiAdmin.days', { n: d }) : t('aiAdmin.keepForever') }))
    if (!opts.some(o => o.value === limits.retention)) opts.push({ value: limits.retention, label: t('aiAdmin.days', { n: limits.retention }) })
    return opts
  })()
  const dailyError = /^\d+$/.test(String(limits.daily)) ? '' : t('aiAdmin.numberError')
  async function saveLimits() {
    if (dailyError) return
    setLimitsSaving(true)
    if (await saveGovernance({ daily_limit: Number(limits.daily), retention_days: Number(limits.retention) })) {
      setLimitsOrig({ ...limits })
      setLimitsSaved(true); setTimeout(() => { setLimitsSaved(false) }, 2000)
    }
    setLimitsSaving(false)
  }

  if (loadError) return <UiErrorTile placement="panel" title={loadError} onRetry={() => { void load() }} />

  const hasModels = modelOptions().length > 0
  const pickOptions = pick.which === 'advanced' ? [{ value: '', label: t('aiAdmin.advancedNoneShort') }, ...modelOptions()] : modelOptions()
  const featureOptions = [{ value: '', label: t('aiAdmin.features.useDefault') }, ...modelOptions()]
  const rowCls = 'flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]'

  return (
    <div id="ai" className="flex flex-col gap-3.5">
      {/* ① 워크스페이스 모델 */}
      <SettingsCard
        title={t('aiAdmin.modelsTitle')}
        description={t('aiAdmin.modelsDesc')}
        saved={govSaved}
        flush
        header={(
          <span className="inline-flex shrink-0 items-center gap-1.5 text-xs text-muted-foreground">
            <UiStatusDot status={moduleEnabled ? 'ok' : 'off'} label={moduleEnabled ? t('ai.admin.moduleOn') : t('ai.admin.moduleOff')} />
            <NuxtLink to="/admin/modules" className="text-primary hover:underline">{moduleEnabled ? t('ai.admin.moduleOn') : t('ai.admin.moduleOff')}</NuxtLink>
          </span>
        )}
      >
        {loading ? <UiSkeleton preset="list" rows={3} /> : (
          <>
            <div className={rowCls}>
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('aiAdmin.base')}</b>
                <span className="block truncate text-xs text-muted-foreground">{cfg.model ? `${where} · ${conn}${cfg.model}` : t('aiAdmin.notSet')}</span>
              </span>
              {baseBadge && <UiBadge tone={baseBadge.tone} tint>{baseBadge.text}</UiBadge>}
              <UiMenu
                triggerIcon="more-vertical"
                label={t('aiAdmin.rowMenu', { name: t('aiAdmin.base') })}
                items={[{ key: 'change', label: t('aiAdmin.change'), icon: 'settings', disabled: !hasModels }]}
                onSelect={() => openPick('default')}
              />
            </div>
            <div className={rowCls}>
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('aiAdmin.advanced')}</b>
                <span className="block truncate text-xs text-muted-foreground">{cfg.advanced_model ? `${cfg.advanced_model}` : t('aiAdmin.advancedNone')}</span>
              </span>
              {cfg.advanced_model && advBadge && <UiBadge tone={advBadge.tone} tint>{advBadge.text}</UiBadge>}
              <UiMenu
                triggerIcon="more-vertical"
                label={t('aiAdmin.rowMenu', { name: t('aiAdmin.advanced') })}
                items={[
                  { key: 'change', label: t('aiAdmin.change'), icon: 'settings', disabled: !hasModels },
                  ...(cfg.advanced_model ? [{ key: 'clear', label: t('aiAdmin.advancedClear'), icon: 'close', danger: true, separated: true }] : []),
                ]}
                onSelect={(k) => { if (k === 'change') openPick('advanced'); else if (k === 'clear') void saveDefaults({ advanced_ref: '' }) }}
              />
            </div>
            <div className={rowCls}>
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('ai.admin.userKeys')}</b>
                <span className="block text-xs text-muted-foreground">{t('aiAdmin.userKeysDesc')}</span>
              </span>
              <UiSwitch modelValue={cfg.allow_user_keys} ariaLabel={t('ai.admin.userKeys')} onUpdateModelValue={(v: boolean) => setGov('allow_user_keys', v)} />
            </div>
          </>
        )}
      </SettingsCard>

      {/* ② 제공자 연결 */}
      <SettingsCard
        title={t('aiAdmin.conn.title')}
        description={t('aiAdmin.conn.desc')}
        flush
        header={<UiButton size="sm" variant="outline" icon="plus" data-testid="ai-conn-add" onClick={openNew}>{t('aiAdmin.conn.add')}</UiButton>}
      >
        {loading ? <UiSkeleton preset="list" rows={2} /> : (
          <>
            {!conns.connections.length && <p className="m-0 border-t border-border px-5 py-3 text-[13px] text-muted-foreground">{t('aiAdmin.conn.empty')}</p>}
            {conns.connections.map(c => {
              const b = c.enabled ? badge(connProbes[c.id]) : badge({ ok: false, status: 'disabled', ms: null })
              return (
                <div key={c.id} className={rowCls} data-testid="ai-conn-row">
                  <span className="min-w-0 flex-1">
                    <b className="block truncate font-semibold text-foreground">{c.name}</b>
                    <span className="block truncate text-xs text-muted-foreground">
                      {`${c.external ? t('aiAdmin.external') : t('aiAdmin.local')} · ${kindLabel(c.kind)} · ${t('aiAdmin.conn.modelCount', { n: c.models.length })}`}
                      {c.kind === 'anthropic' && c.auth_mode === 'wif' ? ` · ${t('ai.admin.authWif')}` : ''}
                    </span>
                  </span>
                  {b && <UiBadge tone={b.tone} tint>{b.text}</UiBadge>}
                  <UiSwitch modelValue={c.enabled} ariaLabel={t('aiAdmin.conn.enabled', { name: c.name })} onUpdateModelValue={(v: boolean) => { void setEnabled(c, v) }} />
                  <UiMenu
                    triggerIcon="more-vertical"
                    label={t('aiAdmin.rowMenu', { name: c.name })}
                    items={[
                      { key: 'configure', label: t('aiAdmin.configure'), icon: 'settings' },
                      { key: 'test', label: t('aiAdmin.conn.test'), icon: 'refresh', disabled: !c.enabled },
                      { key: 'delete', label: t('common.delete'), icon: 'trash', danger: true, separated: true },
                    ]}
                    onSelect={(k) => {
                      if (k === 'configure') openEdit(c)
                      else if (k === 'test') void probeConn(c.id)
                      else if (k === 'delete') void removeConn(c)
                    }}
                  />
                </div>
              )
            })}
          </>
        )}
      </SettingsCard>

      {/* ③ 기능별 모델 */}
      {!loading && conns.features.length > 0 && (
        <SettingsCard title={t('aiAdmin.features.title')} description={t('aiAdmin.features.desc')} flush>
          {conns.features.map(f => (
            <div key={f.key} className={rowCls} data-testid="ai-feature-row">
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{f.label}</b>
                <span className="block text-xs text-muted-foreground">{f.description}</span>
                {f.ref && !f.valid && <span className="block text-xs text-warning">{t('aiAdmin.features.invalid')}</span>}
              </span>
              <UiSelect
                modelValue={f.ref}
                onUpdateModelValue={v => { void setFeature(f.key, String(v ?? '')) }}
                options={featureOptions}
                placeholder=""
                size="sm"
                aria-label={f.label}
                className="w-56 shrink-0"
              />
            </div>
          ))}
        </SettingsCard>
      )}

      {/* ④ 도구 허용 */}
      <SettingsCard title={t('aiAdmin.toolsTitle')} description={t('aiAdmin.toolsDesc')} saved={govSaved} flush>
        {loading ? <UiSkeleton preset="list" rows={2} /> : (
          <>
            <div className={rowCls}>
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('aiAdmin.searchTools')}</b>
                <span className="block text-xs text-muted-foreground">{t('aiAdmin.searchToolsDesc')}</span>
              </span>
              <UiSwitch modelValue={searchOn} ariaLabel={t('aiAdmin.searchTools')} onUpdateModelValue={(v: boolean) => setGroup('search', v)} />
            </div>
            {hasWeb && (
              <div className={rowCls}>
                <span className="min-w-0 flex-1">
                  <b className="block font-semibold text-foreground">{t('aiAdmin.webSearch')}</b>
                  <span className="block text-xs text-muted-foreground">{t('aiAdmin.webSearchDesc')}</span>
                </span>
                <UiSwitch modelValue={webOn} ariaLabel={t('aiAdmin.webSearch')} onUpdateModelValue={(v: boolean) => setGroup('web', v)} />
              </div>
            )}
            <div className={rowCls}>
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('ai.admin.externalData')}</b>
                <span className="block text-xs text-muted-foreground">{t('ai.admin.externalDataDesc')}</span>
              </span>
              <UiSwitch modelValue={cfg.external_allow_data} ariaLabel={t('ai.admin.externalData')} onUpdateModelValue={(v: boolean) => setGov('external_allow_data', v)} />
            </div>
            <details className="group border-t border-border px-5 py-3 text-[13px]">
              <summary className="flex min-h-10 cursor-pointer list-none items-center gap-1.5 font-medium text-foreground">
                <UiIcon name="chevron-right" className="h-3.5 w-3.5 transition-transform group-open:rotate-90" />{t('aiAdmin.perTool')}
                {' '}
                <span className="text-xs font-normal text-muted-foreground">({t('ai.admin.allowedToolsHint')})</span>
              </summary>
              <div className="grid grid-cols-1 gap-x-4 pt-1 sm:grid-cols-2">
                {cfg.availableTools.map(toolName => (
                  <div key={toolName} className="flex min-h-10 items-center gap-2">
                    <UiCheckbox modelValue={cfg.allowedTools.includes(toolName)} label={toolLabel(toolName)} size={16} onUpdateModelValue={(v: boolean) => setAllowed(toolName, v)} />
                    <span className="font-mono text-[11px] text-muted-foreground">{toolName}</span>
                    {cfg.dataTools.includes(toolName) && <UiBadge tone="warning" tint size={18}>{t('ai.admin.dataTool')}</UiBadge>}
                  </div>
                ))}
              </div>
              <p className="mt-2 text-xs text-muted-foreground">{t('ai.admin.dataToolNote')}</p>
            </details>
          </>
        )}
      </SettingsCard>

      {/* ⑤ 한도 */}
      <SettingsCard
        title={t('aiAdmin.limitsTitle')}
        changes={limitChanges}
        saving={limitsSaving}
        saved={limitsSaved}
        onSave={() => { void saveLimits() }}
        onReset={() => setLimits({ ...limitsOrig })}
      >
        {loading ? <UiSkeleton preset="text" rows={2} /> : (
          <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
            <UiInput modelValue={limits.daily} onUpdateModelValue={v => setLimits(l => ({ ...l, daily: looseToNumber(v) }))} type="number" min="0" label={t('aiAdmin.daily')} hint={t('aiAdmin.dailyHint')} error={dailyError} mono />
            <UiSelect modelValue={limits.retention} onUpdateModelValue={v => setLimits(l => ({ ...l, retention: v as string }))} options={retentionOptions} label={t('aiAdmin.retention')} hint={t('aiAdmin.retentionHint')} />
          </div>
        )}
      </SettingsCard>

      {/* 기본·고급 모델 선택 */}
      {pick.open && (
        <UiModal
          title={pick.which === 'default' ? t('aiAdmin.baseModal') : t('aiAdmin.advancedModal')}
          size="440"
          onClose={() => patchPick({ open: false })}
          footer={(
            <>
              <UiButton variant="outline" size="sm" onClick={() => patchPick({ open: false })}>{t('common.cancel')}</UiButton>
              <UiButton size="sm" disabled={pick.saving || (pick.which === 'default' && !pick.value)} onClick={() => { void savePick(pick.value) }}>{t('common.save')}</UiButton>
            </>
          )}
        >
          <p className="text-[13px] text-muted-foreground">{pick.which === 'default' ? t('aiAdmin.baseHelp') : t('aiAdmin.advancedHelp2')}</p>
          <UiSelect modelValue={pick.value} onUpdateModelValue={v => patchPick({ value: String(v ?? '') })} label={t('ai.admin.model')} options={pickOptions} />
        </UiModal>
      )}

      {/* 연결 설정 모달 */}
      {edit.open && (
        <UiModal
          title={edit.id ? t('aiAdmin.conn.editTitle') : t('aiAdmin.conn.newTitle')}
          size="520"
          onClose={() => patchEdit({ open: false })}
          footer={(
            <>
              <UiButton variant="outline" size="sm" onClick={() => patchEdit({ open: false })}>{t('common.cancel')}</UiButton>
              <UiButton size="sm" disabled={edit.saving} onClick={() => { void saveConn() }}>{t('common.save')}</UiButton>
            </>
          )}
        >
          <form className="grid gap-3.5" onSubmit={(e: FormEvent) => { e.preventDefault(); void saveConn() }}>
            <UiInput modelValue={edit.name} onUpdateModelValue={v => patchEdit({ name: v })} label={t('aiAdmin.conn.name')} placeholder={kindLabel(edit.kind)} autocomplete="off" />
            <UiSelect modelValue={edit.kind} onUpdateModelValue={v => { const k = String(v ?? ''); patchEdit(k !== edit.kind ? { kind: k, fetched: [] } : { kind: k }) }} label={t('ai.admin.provider')} options={providerOptions} />
            {edit.kind === 'anthropic' && (
              <UiSelect
                modelValue={edit.authMode}
                onUpdateModelValue={v => patchEdit({ authMode: String(v ?? 'api_key') })}
                label={t('ai.admin.authMode')}
                options={[{ value: 'api_key', label: t('ai.admin.authApiKey') }, { value: 'wif', label: t('ai.admin.authWif') }]}
              />
            )}
            {edit.kind === 'anthropic' && edit.authMode === 'wif' && (
              <div className="grid gap-3 rounded-md border border-border p-3">
                <p className="text-[13px] text-muted-foreground">{t('ai.admin.wifHelp')}</p>
                <dl className="grid grid-cols-[auto_1fr] gap-x-3 gap-y-1 text-xs">
                  <dt className="text-muted-foreground">{t('ai.admin.wifIssuer')}</dt>
                  <dd className="break-all font-mono">{typeof window !== 'undefined' ? window.location.origin : ''}</dd>
                  <dt className="text-muted-foreground">{t('ai.admin.wifMatch')}</dt>
                  <dd className="break-all font-mono">{editing?.wif.subject || 'svc:just-workspace-ai'} · {editing?.wif.audience || 'https://api.anthropic.com'} · type={editing?.wif.token_type || 'anthropic_wif'}</dd>
                </dl>
                <UiInput modelValue={edit.wifOrg} onUpdateModelValue={v => patchEdit({ wifOrg: v })} label={t('ai.admin.wifOrg')} autocomplete="off" mono />
                <UiInput modelValue={edit.wifRule} onUpdateModelValue={v => patchEdit({ wifRule: v })} label={t('ai.admin.wifRule')} autocomplete="off" mono />
                <UiInput modelValue={edit.wifWs} onUpdateModelValue={v => patchEdit({ wifWs: v })} label={t('ai.admin.wifWorkspace')} autocomplete="off" mono />
                <UiInput modelValue={edit.wifAcct} onUpdateModelValue={v => patchEdit({ wifAcct: v })} label={t('ai.admin.wifAccount')} autocomplete="off" mono />
                <div>
                  <UiButton variant="outline" size="sm" type="button" disabled={edit.wifTesting || !edit.id} onClick={() => { void testWif() }}>{edit.wifTesting ? '…' : t('ai.admin.wifTest')}</UiButton>
                </div>
              </div>
            )}
            {editDef?.needsKey && !(edit.kind === 'anthropic' && edit.authMode === 'wif') && (
              <UiPasswordInput
                modelValue={edit.api_key}
                onUpdateModelValue={v => patchEdit({ api_key: v })}
                label={t('ai.admin.apiKey')}
                hint={editing?.has_key ? t('aiAdmin.conn.keySaved', { hint: editing.key_hint || '●●●●' }) : t('ai.admin.keyUnset')}
                placeholder={editing?.has_key ? '●●●●' : 'sk-…'}
                autocomplete="new-password"
              />
            )}
            {(editDef?.needsBase || edit.base_url) && (
              <UiInput modelValue={edit.base_url} onUpdateModelValue={v => patchEdit({ base_url: v })} label={t('ai.admin.endpoint')} hint={t('ai.admin.endpointHint')} autocomplete="off" mono />
            )}

            {/* 노출 모델 */}
            <div className="grid gap-2 rounded-md border border-border p-3">
              <div className="flex items-center gap-2">
                <b className="flex-1 text-[13px] font-semibold text-foreground">{t('aiAdmin.conn.models')}</b>
                <UiButton variant="outline" size="sm" type="button" disabled={edit.probing} onClick={() => { void fetchModels() }}>{edit.probing ? '…' : t('ai.admin.loadModels')}</UiButton>
              </div>
              <p className="m-0 text-xs text-muted-foreground">{t('aiAdmin.conn.modelsHelp')}</p>
              {edit.fetched.length > 0 && (
                <div className="grid max-h-48 grid-cols-1 gap-x-3 overflow-y-auto sm:grid-cols-2" data-testid="ai-conn-fetched">
                  {edit.fetched.map(m => (
                    <div key={m} className="flex min-h-9 items-center">
                      <UiCheckbox modelValue={edit.models.some(x => x.id === m)} label={m} size={16} onUpdateModelValue={(v: boolean) => toggleModel(m, v)} />
                    </div>
                  ))}
                </div>
              )}
              <div className="flex items-end gap-2">
                <UiInput
                  modelValue={edit.manual}
                  onUpdateModelValue={v => patchEdit({ manual: v })}
                  label={t('aiAdmin.conn.addModel')}
                  placeholder={t('ai.admin.modelPlaceholder')}
                  autocomplete="off"
                  mono
                  className="flex-1"
                  onKeyDown={(e: any) => { if (e.key === 'Enter') { e.preventDefault(); addManual() } }}
                />
                <UiButton variant="outline" type="button" disabled={!edit.manual.trim()} onClick={addManual}>{t('aiAdmin.conn.addModelBtn')}</UiButton>
              </div>
              {edit.models.length > 0 ? (
                <ul className="m-0 grid list-none gap-1.5 p-0" data-testid="ai-conn-models">
                  {edit.models.map(m => (
                    <li key={m.id} className="flex items-center gap-2">
                      <span className="min-w-0 flex-1 truncate font-mono text-xs text-foreground">{m.id}</span>
                      <UiInput modelValue={m.label} onUpdateModelValue={v => setModelLabel(m.id, v)} placeholder={t('aiAdmin.conn.labelPlaceholder')} aria-label={t('aiAdmin.conn.labelFor', { id: m.id })} className="w-40" />
                      <UiButton variant="ghost" size="sm" type="button" aria-label={t('aiAdmin.conn.removeModel', { id: m.id })} onClick={() => toggleModel(m.id, false)}><UiIcon name="close" className="h-3.5 w-3.5" /></UiButton>
                    </li>
                  ))}
                </ul>
              ) : <p className="m-0 text-xs text-warning">{t('aiAdmin.conn.noModels')}</p>}
            </div>

            <UiInput modelValue={edit.max_tokens} onUpdateModelValue={v => patchEdit({ max_tokens: looseToNumber(v) })} type="number" label={t('ai.admin.maxTokens')} min="0" max="1000000" mono className="w-40" />
            {edit.kind === 'anthropic' && (
              <>
                <UiSelect
                  modelValue={edit.effort}
                  onUpdateModelValue={v => patchEdit({ effort: String(v ?? '') })}
                  label={t('ai.admin.effort')}
                  hint={t('ai.admin.effortHint')}
                  options={[
                    { value: '', label: t('ai.admin.effortDefault') },
                    { value: 'low', label: t('ai.admin.effortLow') },
                    { value: 'medium', label: t('ai.admin.effortMedium') },
                    { value: 'high', label: t('ai.admin.effortHigh') },
                    { value: 'xhigh', label: t('ai.admin.effortXhigh') },
                    { value: 'max', label: t('ai.admin.effortMax') },
                  ]}
                />
                <UiCheckbox
                  modelValue={edit.refusalFallback}
                  onUpdateModelValue={v => patchEdit({ refusalFallback: !!v })}
                  id="refusalFallback"
                  label={t('ai.admin.refusalFallback')}
                />
                <p className="-mt-2 text-xs text-muted-foreground">{t('ai.admin.refusalFallbackHint')}</p>
              </>
            )}
            <button type="submit" className="hidden" />
          </form>
        </UiModal>
      )}
    </div>
  )
}

export default AiAdminSettings
