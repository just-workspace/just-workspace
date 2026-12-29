/**
 * 관리 › 사람·권한 › SCIM 프로비저닝 — 워크스페이스 사용자·그룹을 외부 SCIM 2.0 서비스 제공자에 내보낸다.
 * 기존 관리 카드 규격(AdminPageShell + SettingsCard)과 모달(UiModal)만 쓴다.
 *  1) 대상 목록: 이름·기본 주소·사용 스위치·마지막 상태(정상/일부 실패/오류/아직 없음)·마지막 실행·건수
 *     + [연결 확인] [지금 동기화] [상태] [수정] [삭제]
 *  2) 추가·수정 모달: 이름·기본 주소(https)·베어러 토큰(저장 뒤엔 "저장됨" — 바꿀 때만 입력, 지우기)·사용·
 *     범위(활성 사용자 전체 / 선택 그룹 구성원)·그룹 내보내기·정지 사용자 처리(비활성화 / 삭제)
 *  3) 상태 펼침: 마지막 건수 · 최근 오류(최대 20건) · 실패 중인 사용자·그룹
 * 토큰은 서버가 돌려주지 않는다(has_token 만).
 * API: GET/POST /api/admin/scim/targets · GET/PUT/DELETE /api/admin/scim/targets/{id} · POST …/{id}/test · POST …/{id}/sync
 */
import { useCallback, useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { useHead } from '~/lib/head'
import { navigateTo } from '~/lib/router'
import { $fetch } from '~/lib/api'
import { useAuth } from '~/composables/useAuth'
import { useSiteConfig } from '~/composables/useSiteConfig'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge, type UiBadgeTone } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiCheckbox } from '~/components/ui/Checkbox'
import { UiIcon } from '~/components/ui/Icon'
import { UiInput } from '~/components/ui/Input'
import { UiModal } from '~/components/ui/Modal'
import { UiPasswordInput } from '~/components/ui/PasswordInput'
import { UiRadio } from '~/components/ui/Radio'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { UiErrorTile } from '~/components/ui/ErrorTile'

export interface ScimCounts { users_active: number; users_inactive: number; user_errors: number; groups: number; group_errors: number }
export interface ScimErrorRow { at: string | null; kind: string; ref: string; message?: string; error?: string }
export interface ScimTarget {
  id: string
  name: string
  base_url: string
  has_token: boolean
  enabled: boolean
  scope: 'all' | 'groups'
  group_ids: string[]
  push_groups: boolean
  deactivate_on_remove: boolean
  last_run_at: string | null
  last_status: 'ok' | 'partial' | 'error' | null
  last_error: string | null
  last_counts: Record<string, number>
  counts: ScimCounts
  recent_errors?: ScimErrorRow[]
  failing?: ScimErrorRow[]
}
interface Overview { targets: ScimTarget[]; running: boolean; allow_internal: boolean; interval_minutes: number }
interface TestResult { ok: boolean; error: string | null; steps: { step: string; ok: boolean; error?: string; info?: Record<string, unknown> }[] }
interface Grp { id: string; name: string }

interface Form {
  name: string
  base_url: string
  token: string
  clear_token: boolean
  enabled: boolean
  scope: 'all' | 'groups'
  group_ids: string[]
  push_groups: boolean
  deactivate_on_remove: boolean
}

const EMPTY: Form = {
  name: '', base_url: '', token: '', clear_token: false, enabled: true, scope: 'all', group_ids: [],
  push_groups: false, deactivate_on_remove: true,
}

function toForm(t: ScimTarget): Form {
  return {
    name: t.name, base_url: t.base_url, token: '', clear_token: false, enabled: t.enabled, scope: t.scope,
    group_ids: [...t.group_ids], push_groups: t.push_groups, deactivate_on_remove: t.deactivate_on_remove,
  }
}

function fmtAt(iso: string | null | undefined): string {
  if (!iso) return ''
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return ''
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}

const STATUS_TONE: Record<string, UiBadgeTone> = { ok: 'success', partial: 'warning', error: 'danger' }

/** 추가·수정 모달 */
function TargetModal({ initial, editing, hasToken, groups, saving, onSave, onClose }: {
  initial: Form; editing: boolean; hasToken: boolean; groups: Grp[]; saving: boolean
  onSave: (f: Form) => void; onClose: () => void
}) {
  const { t } = useI18n()
  const [f, setF] = useState<Form>(initial)
  const set = <K extends keyof Form>(k: K) => (v: Form[K]) => setF(prev => ({ ...prev, [k]: v }))
  const S = 'admin.scim.'
  const toggleGroup = (id: string, on: boolean) =>
    setF(prev => ({ ...prev, group_ids: on ? [...new Set([...prev.group_ids, id])] : prev.group_ids.filter(g => g !== id) }))
  const tokenSaved = editing && hasToken && !f.clear_token
  return (
    <UiModal
      title={editing ? t(S + 'editTarget') : t(S + 'addTarget')}
      size="520"
      mobile="full"
      onClose={onClose}
      footer={
        <>
          <UiButton variant="outline" size="sm" onClick={onClose}>{t('common.cancel')}</UiButton>
          <UiButton size="sm" disabled={saving || !f.name.trim() || !f.base_url.trim()} onClick={() => onSave(f)}>
            {editing ? t('common.save') : t('common.add')}
          </UiButton>
        </>
      }
    >
      <form className="flex flex-col gap-3.5" onSubmit={e => { e.preventDefault(); onSave(f) }} aria-label={t(S + 'formAria')}>
        <UiInput modelValue={f.name} onUpdateModelValue={set('name')} label={t(S + 'name')} placeholder={t(S + 'namePlaceholder')} required />
        <UiInput modelValue={f.base_url} onUpdateModelValue={set('base_url')} label={t(S + 'baseUrl')} hint={t(S + 'baseUrlHint')}
          placeholder="https://idp.example.com/scim/v2" mono required />
        {tokenSaved ? (
          <div className="flex flex-col gap-1.5">
            <span className="text-xs font-semibold text-muted-foreground">{t(S + 'token')}</span>
            <div className="flex h-10 items-center gap-3 rounded-md border border-input bg-muted/40 px-3 text-sm">
              <span className="text-muted-foreground">{t(S + 'tokenSaved')}</span>
              <UiButton variant="outline" size="xs" className="ml-auto" onClick={() => setF(prev => ({ ...prev, clear_token: true, token: '' }))}>
                {t(S + 'tokenReplace')}
              </UiButton>
            </div>
          </div>
        ) : (
          <UiPasswordInput modelValue={f.token} onUpdateModelValue={set('token')} label={t(S + 'token')}
            hint={editing && hasToken ? t(S + 'tokenReplaceHint') : t(S + 'tokenHint')} autocomplete="new-password" />
        )}
        <UiSwitch modelValue={f.enabled} onUpdateModelValue={set('enabled')} label={t(S + 'enabled')} />
        <fieldset className="flex flex-col gap-2">
          <legend className="mb-1 text-xs font-semibold text-muted-foreground">{t(S + 'scope')}</legend>
          <UiRadio name="scim-scope" value="all" modelValue={f.scope} onUpdateModelValue={() => set('scope')('all')} label={t(S + 'scopeAll')} />
          <UiRadio name="scim-scope" value="groups" modelValue={f.scope} onUpdateModelValue={() => set('scope')('groups')} label={t(S + 'scopeGroups')} />
          {f.scope === 'groups' && (
            groups.length === 0 ? (
              <p className="pl-6 text-xs text-muted-foreground">{t(S + 'noGroups')}</p>
            ) : (
              <div className="flex max-h-40 flex-col gap-1.5 overflow-auto rounded-md border border-border p-2.5">
                {groups.map(g => (
                  <UiCheckbox key={g.id} modelValue={f.group_ids.includes(g.id)} onUpdateModelValue={v => toggleGroup(g.id, v)} label={g.name} />
                ))}
              </div>
            )
          )}
        </fieldset>
        <UiSwitch modelValue={f.push_groups} onUpdateModelValue={set('push_groups')} label={t(S + 'pushGroups')} description={t(S + 'pushGroupsHint')} />
        <UiSwitch modelValue={f.deactivate_on_remove} onUpdateModelValue={set('deactivate_on_remove')} label={t(S + 'deactivate')}
          description={f.deactivate_on_remove ? t(S + 'deactivateOn') : t(S + 'deactivateOff')} />
        <button type="submit" className="hidden" />
      </form>
    </UiModal>
  )
}

/** 상태 펼침 — 마지막 건수 · 최근 오류 · 실패 중 */
function TargetDetail({ id }: { id: string }) {
  const { t } = useI18n()
  const S = 'admin.scim.'
  const [d, setD] = useState<ScimTarget | null>(null)
  const [err, setErr] = useState(false)
  const load = useCallback(async () => {
    setErr(false)
    try { setD(await $fetch<ScimTarget>(`/api/admin/scim/targets/${id}`)) } catch { setErr(true) }
  }, [id])
  useEffect(() => { void load() }, [load])
  if (err) return <UiErrorTile placement="card" title={t(S + 'loadError')} onRetry={() => { void load() }} />
  if (!d) return <UiSkeleton preset="text" rows={2} />
  const lc = d.last_counts ?? {}
  const keys = ['created', 'adopted', 'updated', 'skipped', 'deactivated', 'deleted', 'failed', 'groups_created', 'groups_updated', 'groups_deleted', 'groups_failed']
  const recent = d.recent_errors ?? []
  const failing = d.failing ?? []
  return (
    <div className="flex flex-col gap-3 rounded-md border border-border p-3 text-[13px]" data-testid={`scim-detail-${id}`}>
      <div className="flex flex-wrap gap-1.5">
        {keys.filter(k => lc[k] != null).map(k => (
          <UiBadge key={k} tone={k.endsWith('failed') && lc[k] ? 'danger' : 'neutral'} tint size={18}>{t(S + 'count.' + k)} {lc[k]}</UiBadge>
        ))}
        {Object.keys(lc).length === 0 && <span className="text-muted-foreground">{t(S + 'neverRun')}</span>}
      </div>
      <div>
        <p className="mb-1 text-xs font-semibold text-muted-foreground">{t(S + 'failing')}</p>
        {failing.length === 0 ? <p className="text-muted-foreground">{t(S + 'noFailing')}</p> : (
          <ul className="flex flex-col divide-y divide-border">
            {failing.map((r, i) => (
              <li key={i} className="flex flex-col gap-0.5 py-1.5">
                <span><UiBadge tone="neutral" tint size={18}>{t(S + 'kind.' + r.kind)}</UiBadge> <span className="font-medium">{r.ref}</span> <span className="text-xs text-muted-foreground">{fmtAt(r.at)}</span></span>
                <span className="break-all font-mono text-xs text-danger">{r.error}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
      <div>
        <p className="mb-1 text-xs font-semibold text-muted-foreground">{t(S + 'recentErrors')}</p>
        {recent.length === 0 ? <p className="text-muted-foreground">{t(S + 'noErrors')}</p> : (
          <ul className="flex max-h-60 flex-col divide-y divide-border overflow-auto">
            {recent.map((r, i) => (
              <li key={i} className="flex flex-col gap-0.5 py-1.5">
                <span className="text-xs text-muted-foreground">{fmtAt(r.at)} · {t(S + 'kind.' + r.kind)} · {r.ref}</span>
                <span className="break-all font-mono text-xs">{r.message}</span>
              </li>
            ))}
          </ul>
        )}
      </div>
    </div>
  )
}

export default function AdminScimPage() {
  const { t } = useI18n()
  const { appName } = useSiteConfig()
  const S = 'admin.scim.'
  useHead({ title: t('admin.common.headTitle', { page: t(S + 'title'), app: appName }) })
  const { user } = useAuth()
  useEffect(() => { if (user && !user.is_admin) void navigateTo('/') }, [user])

  const [data, setData] = useState<Overview | null>(null)
  const [loadError, setLoadError] = useState(false)
  const [groups, setGroups] = useState<Grp[]>([])
  const [editing, setEditing] = useState<{ target: ScimTarget | null; form: Form } | null>(null)
  const [saving, setSaving] = useState(false)
  const [tests, setTests] = useState<Record<string, TestResult | 'running'>>({})
  const [open, setOpen] = useState<string | null>(null)

  const load = useCallback(async () => {
    setLoadError(false)
    try {
      const d = await $fetch<Overview>('/api/admin/scim/targets')
      setData({ targets: d?.targets ?? [], running: !!d?.running, allow_internal: !!d?.allow_internal, interval_minutes: d?.interval_minutes ?? 15 })
    } catch { setLoadError(true) }
  }, [])
  useEffect(() => { void load() }, [load])
  useEffect(() => {
    $fetch<{ groups: Grp[] }>('/api/admin/groups').then(r => setGroups(r?.groups ?? [])).catch(() => setGroups([]))
  }, [])

  async function save(f: Form) {
    if (!editing) return
    setSaving(true)
    try {
      const body: Record<string, unknown> = {
        name: f.name.trim(), base_url: f.base_url.trim(), enabled: f.enabled, scope: f.scope,
        group_ids: f.scope === 'groups' ? f.group_ids : [], push_groups: f.push_groups, deactivate_on_remove: f.deactivate_on_remove,
      }
      if (f.token) body.token = f.token
      if (editing.target) {
        if (f.clear_token && !f.token) body.clear_token = true
        const r = await $fetch<{ maps_reset?: { users: number; groups: number } }>(`/api/admin/scim/targets/${editing.target.id}`, { method: 'PUT', body })
        // 기본 주소를 변경하면 서버가 대응표를 비운다 — 이전 서버의 계정은 직접 정리해야 하므로 안내한다
        if (r?.maps_reset) addToast('warning', t(S + 'mapsReset', r.maps_reset), 12000)
      } else {
        await $fetch('/api/admin/scim/targets', { method: 'POST', body })
      }
      addToast('success', t(S + 'saved'))
      setEditing(null)
      await load()
    } catch (e: any) {
      addToast('error', e?.data?.detail || t(S + 'saveFailed'))
    } finally { setSaving(false) }
  }

  async function remove(tg: ScimTarget) {
    if (!(await confirmBox(t(S + 'deleteConfirm', { name: tg.name }), { title: t(S + 'delete'), confirmLabel: t(S + 'delete'), danger: true }))) return
    try { await $fetch(`/api/admin/scim/targets/${tg.id}`, { method: 'DELETE' }); await load() } catch (e: any) { addToast('error', e?.data?.detail || t(S + 'saveFailed')) }
  }

  async function toggle(tg: ScimTarget, on: boolean) {
    try { await $fetch(`/api/admin/scim/targets/${tg.id}`, { method: 'PUT', body: { enabled: on } }); await load() } catch (e: any) { addToast('error', e?.data?.detail || t(S + 'saveFailed')) }
  }

  async function test(tg: ScimTarget) {
    setTests(prev => ({ ...prev, [tg.id]: 'running' }))
    try {
      const r = await $fetch<TestResult>(`/api/admin/scim/targets/${tg.id}/test`, { method: 'POST', body: {} })
      setTests(prev => ({ ...prev, [tg.id]: r }))
    } catch (e: any) {
      setTests(prev => ({ ...prev, [tg.id]: { ok: false, error: e?.data?.detail || t(S + 'testFailed'), steps: [] } }))
    }
  }

  async function syncNow(tg: ScimTarget) {
    try {
      await $fetch(`/api/admin/scim/targets/${tg.id}/sync`, { method: 'POST', body: {} })
      addToast('success', t(S + 'syncQueued'))
    } catch (e: any) { addToast('error', e?.data?.detail || t(S + 'syncFailed')) }
  }

  if (!user?.is_admin) return null
  return (
    <AdminPageShell title={t(S + 'title')} subtitle={t(S + 'pageSubtitle')} width="wide">
      <SettingsCard
        title={t(S + 'targetsCard')}
        description={t(S + 'targetsDesc', { min: data?.interval_minutes ?? 15 })}
        footer={false}
        header={
          <span className="flex gap-1.5">
            <UiButton variant="outline" size="xs" icon="refresh" onClick={() => { void load() }}>{t(S + 'refresh')}</UiButton>
            <UiButton size="xs" icon="plus" onClick={() => setEditing({ target: null, form: EMPTY })}>{t(S + 'addTarget')}</UiButton>
          </span>
        }
      >
        {loadError ? (
          <UiErrorTile placement="card" title={t(S + 'loadError')} onRetry={() => { void load() }} />
        ) : !data ? <UiSkeleton preset="list" rows={2} /> : (
          <div className="flex flex-col gap-3">
            {data.running && (
              <p className="flex items-center gap-1.5 text-[13px] text-primary" role="status">
                <UiIcon name="loader" className="h-4 w-4 animate-spin" />{t(S + 'running')}
              </p>
            )}
            {data.targets.length === 0 && <p className="text-[13px] text-muted-foreground">{t(S + 'noTargets')}</p>}
            <ul className="flex flex-col divide-y divide-border">
              {data.targets.map(tg => {
                const tr = tests[tg.id]
                const c = tg.counts
                return (
                  <li key={tg.id} className="flex flex-col gap-2 py-3" data-testid={`scim-target-${tg.id}`}>
                    <div className="flex flex-wrap items-center gap-2">
                      <span className="font-semibold">{tg.name}</span>
                      <span className="min-w-0 break-all font-mono text-xs">{tg.base_url}</span>
                      <UiSwitch modelValue={tg.enabled} onUpdateModelValue={v => { void toggle(tg, v) }} ariaLabel={t(S + 'enableTarget', { name: tg.name })} />
                      <UiBadge tone={tg.last_status ? STATUS_TONE[tg.last_status] : 'neutral'} tint size={18}>
                        {t(S + 'status.' + (tg.last_status ?? 'never'))}
                      </UiBadge>
                      {!tg.has_token && <UiBadge tone="warning" tint size={18}>{t(S + 'noToken')}</UiBadge>}
                      <span className="ml-auto flex flex-wrap gap-1.5">
                        <UiButton variant="secondary" size="xs" disabled={tr === 'running' || !tg.has_token} onClick={() => { void test(tg) }}>
                          {tr === 'running' ? t(S + 'testing') : t(S + 'test')}
                        </UiButton>
                        <UiButton variant="secondary" size="xs" disabled={!tg.enabled || !tg.has_token} onClick={() => { void syncNow(tg) }}>{t(S + 'syncNow')}</UiButton>
                        <UiButton variant="outline" size="xs" aria-expanded={open === tg.id} onClick={() => setOpen(open === tg.id ? null : tg.id)}>{t(S + 'details')}</UiButton>
                        <UiButton variant="outline" size="xs" onClick={() => setEditing({ target: tg, form: toForm(tg) })}>{t(S + 'editTarget')}</UiButton>
                        <UiButton variant="ghost" size="xs" icon="trash" onClick={() => { void remove(tg) }}>{t(S + 'delete')}</UiButton>
                      </span>
                    </div>
                    <div className="flex flex-wrap gap-1.5">
                      <UiBadge tone="neutral" tint size={18}>{tg.scope === 'groups' ? t(S + 'scopeGroupsShort', { n: tg.group_ids.length }) : t(S + 'scopeAllShort')}</UiBadge>
                      {tg.push_groups && <UiBadge tone="neutral" tint size={18}>{t(S + 'pushGroupsShort')}</UiBadge>}
                      <UiBadge tone="neutral" tint size={18}>{tg.deactivate_on_remove ? t(S + 'deactivateShort') : t(S + 'deleteShort')}</UiBadge>
                      {c && (
                        <UiBadge tone="neutral" tint size={18}>
                          {t(S + 'countsLine', { active: c.users_active, inactive: c.users_inactive, groups: c.groups })}
                        </UiBadge>
                      )}
                      {c && (c.user_errors + c.group_errors) > 0 && (
                        <UiBadge tone="danger" tint size={18}>{t(S + 'errorsLine', { n: c.user_errors + c.group_errors })}</UiBadge>
                      )}
                    </div>
                    <p className="text-xs text-muted-foreground">
                      {tg.last_run_at ? t(S + 'lastRun', { at: fmtAt(tg.last_run_at) }) : t(S + 'neverRun')}
                      {tg.last_error && <> · <span className="break-all font-mono text-danger">{tg.last_error}</span></>}
                    </p>
                    {tr && tr !== 'running' && (
                      <div role="status" className="flex flex-col gap-1 text-[13px]" data-testid={`scim-test-${tg.id}`}>
                        <p className={tr.ok ? 'flex items-center gap-1.5 text-success' : 'flex items-center gap-1.5 text-danger'}>
                          <UiIcon name={tr.ok ? 'check-circle' : 'alert-circle'} className="h-4 w-4 shrink-0" />
                          <span className="font-semibold">{tr.ok ? t(S + 'testOk') : t(S + 'testBad')}</span>
                        </p>
                        {tr.steps.map(s => (
                          <p key={s.step} className="pl-5 text-xs text-muted-foreground">
                            {t(S + 'step.' + s.step)} — {s.ok ? t(S + 'stepOk') : <span className="break-all font-mono text-danger">{s.error}</span>}
                          </p>
                        ))}
                        {!tr.ok && tr.steps.length === 0 && tr.error && <p className="break-all pl-5 font-mono text-xs text-danger">{tr.error}</p>}
                      </div>
                    )}
                    {open === tg.id && <TargetDetail id={tg.id} />}
                  </li>
                )
              })}
            </ul>
            <p className="text-xs text-muted-foreground">{data.allow_internal ? t(S + 'internalAllowed') : t(S + 'internalBlocked')}</p>
          </div>
        )}
      </SettingsCard>

      {editing && (
        <TargetModal
          initial={editing.form}
          editing={!!editing.target}
          hasToken={!!editing.target?.has_token}
          groups={groups}
          saving={saving}
          onSave={f => { void save(f) }}
          onClose={() => setEditing(null)}
        />
      )}
    </AdminPageShell>
  )
}
