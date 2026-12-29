/**
 * 관리 › 보안 › 2단계 인증(Duo) — 연결 상태와 사용 스위치, 애플리케이션 정보, 적용 범위와 정책.
 *
 * 스위치는 즉시 저장하며, 끌 때는 OTP 앱이 없는 사용자의 수를 확인 창에 표시한다. 나머지는 카드의 [저장]으로 저장한다.
 * 서버의 거부 사유(예: 차단 정책에는 비상 계정이 필요함)는 그대로 표시한다.
 */
import { useEffect, useState, type ReactNode } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiChip } from '~/components/ui/Chip'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiIcon } from '~/components/ui/Icon'
import { UiInput } from '~/components/ui/Input'
import { UiModal } from '~/components/ui/Modal'
import { UiRadioCard } from '~/components/ui/RadioCard'
import { UiSegment } from '~/components/ui/Segment'
import { UiSelect } from '~/components/ui/Select'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail } from '~/components/auth/mfaMessages'
import { AdminSecretField } from './AdminSecretField'
import { duoSavePayload, type DuoCfg } from './duoTypes'

interface Impact { duo_only_users: number; forced_totp_setup: number }
interface Option { value: string; label: string }

const API = '/api/admin/auth/duo'
const NO_SECRETS = { client_secret: '', auth_api_skey: '' }

function Warning({ children }: { children: ReactNode }) {
  return (
    <div role="alert" className="flex items-start gap-2 rounded-md border border-warning/40 bg-warning/10 px-3 py-2.5 text-[13px] leading-relaxed">
      <UiIcon name="alert-triangle" className="mt-0.5 h-3.5 w-3.5 shrink-0 text-warning" />
      <span>{children}</span>
    </div>
  )
}

/** 여러 항목의 선택 — 선택한 항목은 칩으로 표시한다 */
function MultiPick({ label, icon, options, value, onChange }: { label: string; icon: string; options: Option[]; value: string[]; onChange: (v: string[]) => void }) {
  const rest = options.filter(o => !value.includes(o.value))
  return (
    <div className="flex flex-wrap items-center gap-2">
      {value.map(v => <UiChip key={v} label={options.find(o => o.value === v)?.label ?? v} icon={icon} variant="static" removable onRemove={() => onChange(value.filter(x => x !== v))} />)}
      {rest.length > 0 && <UiSelect size="sm" search options={rest} modelValue={null} placeholder={label} aria-label={label} onUpdateModelValue={(v) => { if (v) onChange([...value, String(v)]) }} className="w-52" />}
    </div>
  )
}

export interface AdminDuoPanelProps {
  /** 적용 대상과 등록 완료 인원(Duo 관리 API 를 설정한 경우) */
  summary: { total: number; enrolled: number } | null
}

export function AdminDuoPanel({ summary }: AdminDuoPanelProps) {
  const { t } = useI18n()
  const [orig, setOrig] = useState<DuoCfg | null>(null)
  const [draft, setDraft] = useState<DuoCfg | null>(null)
  const [secrets, setSecrets] = useState(NO_SECRETS)
  const [loadError, setLoadError] = useState(false)
  const [started, setStarted] = useState(false)
  const [groups, setGroups] = useState<Option[]>([])
  const [admins, setAdmins] = useState<Option[]>([])
  const [saving, setSaving] = useState(false)
  const [saved, setSaved] = useState(false)
  const [test, setTest] = useState<{ ok: boolean; message: string } | null>(null)
  const [testing, setTesting] = useState(false)
  /** 끄기 확인 창 — loading: 영향 조회 중, unknown: 조회 실패 */
  const [off, setOff] = useState<Impact | 'loading' | 'unknown' | null>(null)

  function apply(c: DuoCfg) { setOrig(c); setDraft(c); setSecrets(NO_SECRETS) }
  async function load() {
    setLoadError(false)
    try { apply(await $fetch<DuoCfg>(API)) } catch { setLoadError(true); return }
    // 선택 목록은 보조 정보이다. 조회하지 못하면 저장된 값만 표시한다
    $fetch<{ groups: { id: string; name: string }[] }>('/api/admin/groups')
      .then(r => setGroups(r.groups.map(g => ({ value: g.id, label: g.name })))).catch(() => {})
    $fetch<{ users: { username: string; display_name?: string | null; auth_source?: string }[] }>('/api/admin/users', { params: { role: 'admin', status: 'active', page: 1, size: 200 } })
      .then(r => setAdmins(r.users.filter(u => (u.auth_source || 'local') === 'local')
        .map(u => ({ value: u.username, label: u.display_name ? `${u.username} (${u.display_name})` : u.username })))).catch(() => {})
  }
  useEffect(() => {
    void load()
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function put(body: Record<string, unknown>) {
    setSaving(true)
    try {
      const c = await $fetch<DuoCfg>(API, { method: 'PUT', body })
      // 스위치만 저장한 경우 편집 중인 다른 값은 유지한다
      if ('enabled' in body) { setOrig(c); setDraft(d => (d ? { ...d, enabled: c.enabled } : c)) }
      else apply(c)
      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
    } catch (e) { addToast('error', errorDetail(e) || t('admin.duo.saveFailed')) }
    finally { setSaving(false) }
  }

  async function toggle(on: boolean) {
    if (on) { void put({ enabled: true }); return }
    setOff('loading')
    try { setOff(await $fetch<Impact>(`${API}/impact`)) } catch { setOff('unknown') }
  }

  async function runTest() {
    setTesting(true)
    try { setTest(await $fetch<{ ok: boolean; message: string }>(`${API}/test`, { method: 'POST' })) }
    catch (e) { setTest({ ok: false, message: errorDetail(e) || t('admin.duo.testFailed') }) }
    finally { setTesting(false) }
  }

  if (loadError) return <UiErrorTile placement="card" title={t('admin.duo.loadError')} onRetry={() => void load()} />
  if (!orig || !draft) return <UiSkeleton preset="card" rows={3} />
  if (!orig.enabled && !orig.client_id && !orig.api_host && !started) {
    return (
      <div className="rounded-lg border border-border bg-card">
        <UiEmptyState variant="panel" icon="shield" title={t('admin.duo.emptyTitle')} description={t('admin.duo.emptyBody')} actionLabel={t('admin.duo.start')} onAction={() => setStarted(true)} />
      </div>
    )
  }

  const set = <K extends keyof DuoCfg>(k: K, v: DuoCfg[K]) => setDraft({ ...draft, [k]: v })
  const body = duoSavePayload(orig, draft, secrets)
  const badge = !orig.enabled ? { tone: 'neutral' as const, text: t('admin.duo.off') }
    : test && !test.ok ? { tone: 'danger' as const, text: t('admin.duo.onFailed') }
      : { tone: 'success' as const, text: test ? t('admin.duo.onOk') : t('admin.duo.on') }
  const caption = (s: string) => <span className="text-xs font-semibold text-muted-foreground">{s}</span>
  const hint = (s: string) => <span className="text-xs text-muted-foreground [word-break:keep-all]">{s}</span>
  const heading = (s: string) => <h4 className="text-[13px] font-semibold text-foreground">{s}</h4>

  return (
    <>
      <section className="flex flex-wrap items-center gap-3 rounded-lg border border-border bg-card px-5 py-4">
        <UiIcon name="shield" className="h-5 w-5 shrink-0 text-primary" />
        <span className="min-w-0 flex-1">
          <span className="flex flex-wrap items-center gap-2 text-[13px] font-semibold text-foreground">
            {t('admin.duo.title')}
            <UiBadge tone={badge.tone} tint size={18}>{badge.text}</UiBadge>
            {saved && <span role="status" className="text-xs font-semibold text-success">{t('settingsCard.saved')}</span>}
          </span>
          {hint(summary ? t('admin.duo.summary', { total: summary.total, n: summary.enrolled }) : t('admin.duo.statusHint'))}
        </span>
        <UiButton variant="outline" size="sm" icon="refresh" disabled={testing} onClick={() => void runTest()}>{testing ? t('admin.duo.testing') : t('admin.duo.test')}</UiButton>
        <UiSwitch modelValue={orig.enabled} disabled={saving} ariaLabel={t('admin.duo.title')} onUpdateModelValue={v => void toggle(v)} />
      </section>

      {test?.ok && <p role="status" className="flex items-center gap-1.5 text-xs text-success"><UiIcon name="check-circle" className="h-3.5 w-3.5" />{t('admin.duo.testOk')}</p>}
      {test && !test.ok && <UiErrorTile placement="card" title={t('admin.duo.testFailTitle')} detail={test.message} onRetry={() => void runTest()} />}
      {orig.break_glass_unusable.length > 0 && <Warning>{t('admin.duo.glassUnusable', { names: orig.break_glass_unusable.join(', ') })}</Warning>}

      <SettingsCard
        title={t('admin.duo.appTitle')}
        description={t('admin.duo.appDesc')}
        changes={Object.keys(body).length}
        saving={saving}
        onSave={() => void put(body)}
        onReset={() => apply(orig)}
      >
        <div className="flex flex-col gap-5">
          <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
            <UiInput label="Client ID" modelValue={draft.client_id} onUpdateModelValue={v => set('client_id', v.trim())} mono />
            <AdminSecretField label="Client secret" saved={orig.has_client_secret} value={secrets.client_secret} onChange={v => setSecrets(s => ({ ...s, client_secret: v }))} />
            <UiInput label={t('admin.duo.apiHost')} modelValue={draft.api_host} onUpdateModelValue={v => set('api_host', v.trim())} placeholder="api-xxxxxxxx.duosecurity.com" mono className="sm:col-span-2" />
            <UiInput label={t('admin.duo.redirectUri')} modelValue={orig.redirect_uri} readonly mono copyable className="sm:col-span-2" />
          </div>

          <div className="flex flex-col gap-4 border-t border-border pt-4">
            {heading(t('admin.duo.scopeTitle'))}
            <div className="flex flex-col gap-2">
              {caption(t('admin.duo.scope'))}
              <UiSegment ariaLabel={t('admin.duo.scope')} items={[{ value: 'all', label: t('admin.duo.scopeAll') }, { value: 'groups', label: t('admin.duo.scopeGroups') }]} modelValue={draft.scope} onUpdateModelValue={v => set('scope', v as DuoCfg['scope'])} className="self-start" />
              {draft.scope === 'groups' && <MultiPick label={t('admin.duo.addGroup')} icon="users" options={groups} value={draft.groups} onChange={v => set('groups', v)} />}
            </div>
            <div className="flex flex-col gap-2">
              {caption(t('admin.duo.mode'))}
              <UiSegment ariaLabel={t('admin.duo.mode')} items={[{ value: 'optional', label: t('admin.duo.modeOptional') }, { value: 'required', label: t('admin.duo.modeRequired') }]} modelValue={draft.mode} onUpdateModelValue={v => set('mode', v as DuoCfg['mode'])} className="self-start" />
              {hint(draft.mode === 'required' ? t('admin.duo.scopeHintRequired') : t('admin.duo.scopeHintOptional'))}
            </div>
            <div className="flex flex-col gap-2">
              {caption(t('admin.duo.failmode'))}
              <div role="radiogroup" aria-label={t('admin.duo.failmode')} className="grid gap-2 sm:grid-cols-2">
                <UiRadioCard value="closed" title={t('admin.duo.failClosed')} description={t('admin.duo.failClosedDesc')} modelValue={draft.failmode} onUpdateModelValue={v => set('failmode', v as DuoCfg['failmode'])} />
                <UiRadioCard value="open" title={t('admin.duo.failOpen')} description={t('admin.duo.failOpenDesc')} modelValue={draft.failmode} onUpdateModelValue={v => set('failmode', v as DuoCfg['failmode'])} />
              </div>
              {draft.failmode === 'open' && orig.failmode !== 'open' && <Warning>{t('admin.duo.failOpenWarn')}</Warning>}
            </div>
            <div className="flex flex-col gap-2">
              {caption(t('admin.duo.breakGlass'))}
              <MultiPick label={t('admin.duo.breakGlassAdd')} icon="lock" options={admins} value={draft.break_glass} onChange={v => set('break_glass', v)} />
              {hint(t('admin.duo.breakGlassHint'))}
            </div>
            <UiSelect
              label={t('admin.duo.usernameAttr')}
              hint={t('admin.duo.usernameAttrHint')}
              modelValue={draft.username_attr}
              options={[{ value: 'username', label: t('admin.duo.attrUsername') }, { value: 'email', label: t('admin.duo.attrEmail') }]}
              onUpdateModelValue={v => set('username_attr', v as DuoCfg['username_attr'])}
            />
          </div>

          <div className="flex flex-col gap-3 border-t border-border pt-4">
            {heading(t('admin.duo.authApiTitle'))}
            {hint(t('admin.duo.authApiDesc'))}
            <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
              <UiInput label="Integration key" modelValue={draft.auth_api_ikey} onUpdateModelValue={v => set('auth_api_ikey', v.trim())} mono />
              <AdminSecretField label="Secret key" saved={orig.has_auth_api_skey} value={secrets.auth_api_skey} onChange={v => setSecrets(s => ({ ...s, auth_api_skey: v }))} />
            </div>
          </div>
        </div>
      </SettingsCard>

      {off && (
        <UiModal
          title={t('admin.duo.offTitle')}
          size="440"
          danger
          onClose={() => setOff(null)}
          footer={(
            <>
              <UiButton variant="ghost" size="sm" onClick={() => setOff(null)}>{t('common.cancel')}</UiButton>
              <UiButton variant="danger" size="sm" disabled={off === 'loading'} onClick={() => { setOff(null); void put({ enabled: false }) }}>{t('admin.duo.offCta')}</UiButton>
            </>
          )}
        >
          <p className="text-[13px] leading-relaxed text-muted-foreground">{t('admin.duo.offBody')}</p>
          {off === 'loading' && <UiSkeleton preset="text" rows={1} />}
          {off === 'unknown' && <Warning>{t('admin.duo.offUnknown')}</Warning>}
          {typeof off === 'object' && off.duo_only_users > 0 && (
            <Warning>
              {t('admin.duo.offWarn', { n: off.duo_only_users })}
              {off.forced_totp_setup > 0 && ` ${t('admin.duo.offWarnForced', { n: off.forced_totp_setup })}`}
            </Warning>
          )}
        </UiModal>
      )}
    </>
  )
}
