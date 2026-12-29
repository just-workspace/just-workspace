/** 관리 › 보안·SSL › 외부 IdP — 등록된 IdP 의 목록과 편집, 시험 로그인의 결과, 비밀번호 로그인의 차단과 비상 계정. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiCallout } from '~/components/ui/Callout'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiIcon } from '~/components/ui/Icon'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail, idpErrorMessage } from '~/components/auth/mfaMessages'
import { AdminIdpForm } from './AdminIdpForm'
import { AdminTemplatePicker } from './AdminTemplatePicker'
import { MultiPick } from './MultiPick'
import { useGroupOptions, useLocalAdminOptions } from './adminLists'
import { ymd, type IdpList, type IdpTemplate, type IdpTestResult } from './ssoTypes'

type View = { kind: 'list' } | { kind: 'new'; template: IdpTemplate } | { kind: 'edit'; id: string }

/** 시험 로그인의 결과. 계정은 생성·연결되지 않으며 실제 로그인의 결과를 표시한다 */
export function IdpTestCard({ result, onClose }: { result: IdpTestResult; onClose: () => void }) {
  const { t } = useI18n()
  const close = <UiButton variant="ghost" size="xs" onClick={onClose}>{t('common.close')}</UiButton>
  const c = result.claims
  if (!result.ok || !c) {
    const m = idpErrorMessage(t, result.reason ?? '')
    return <UiCallout tone="danger" title={m.title} actions={close}>{[m.body, result.message].filter(Boolean).join(' ')}</UiCallout>
  }
  const refused = result.refused ? idpErrorMessage(t, result.refused) : result.active === false ? idpErrorMessage(t, 'inactive') : null
  const rows: [string, string][] = [
    [t('admin.idp.field.subject_claim'), c.sub],
    [t('admin.idp.test.email'), c.email && `${c.email} (${c.email_ok ? t('admin.idp.test.verified') : t('admin.idp.test.unverified')})`],
    [t('admin.idp.test.name'), [c.name, c.username].filter(Boolean).join(' · ')],
    [t('admin.idp.test.groups'), c.groups.join(', ')],
    [t('admin.idp.test.mapped'), (result.groups ?? []).join(', ')],
    ['amr · acr', [c.amr.join(' '), c.acr].filter(Boolean).join(' · ')],
    [t('admin.idp.test.mfa'), !result.mfa_evidence ? t('admin.idp.test.mfaNo') : result.trust_mfa ? t('admin.idp.test.mfaTrusted') : t('admin.idp.test.mfaIgnored')],
  ]
  return (
    <SettingsCard title={t('admin.idp.test.title')} description={t('admin.idp.test.desc')} header={close}>
      <div className="flex flex-col gap-3">
        <UiCallout tone={refused ? 'warning' : 'success'} title={refused?.title ?? t(`admin.idp.test.how.${result.how}`, { user: result.username ?? '' })}>{refused?.body}</UiCallout>
        <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-1.5 text-[13px]">
          {rows.map(([k, v]) => <div key={k} className="contents"><dt className="text-muted-foreground">{k}</dt><dd className="break-all text-foreground">{v || '—'}</dd></div>)}
        </dl>
      </div>
    </SettingsCard>
  )
}

interface LocalLogin { disabled: boolean; break_glass: string[]; break_glass_unusable: string[] }
const LOCAL_LOGIN = '/api/admin/auth/local-login'

/** 비밀번호 로그인의 차단과 비상 계정. 변경은 즉시 저장하며, 저장할 수 없는 사유는 서버의 문구를 표시한다 */
export function LocalLoginCard() {
  const { t } = useI18n()
  const admins = useLocalAdminOptions()
  const [state, setState] = useState<LocalLogin | null>(null)
  const [error, setError] = useState(false)
  async function load() {
    setError(false)
    try { setState(await $fetch<LocalLogin>(LOCAL_LOGIN)) } catch { setError(true) }
  }
  useEffect(() => { void load() }, [])
  async function put(body: Partial<LocalLogin>) {
    try { setState(await $fetch<LocalLogin>(LOCAL_LOGIN, { method: 'PUT', body })); addToast('success', t('settingsCard.saved')) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.localLogin.saveFailed')) }
  }
  return (
    <SettingsCard title={t('admin.localLogin.title')} description={t('admin.localLogin.desc')}>
      {error ? <UiErrorTile placement="card" title={t('admin.localLogin.loadError')} onRetry={() => void load()} /> : !state ? <UiSkeleton preset="list" rows={2} /> : (
        <div className="flex flex-col gap-4">
          <div className="flex flex-col gap-2">
            <span className="text-xs font-semibold text-muted-foreground">{t('admin.duo.breakGlass')}</span>
            <MultiPick label={t('admin.duo.breakGlassAdd')} icon="lock" options={admins} value={state.break_glass} onChange={v => void put({ break_glass: v })} />
            <span className="text-xs text-muted-foreground [word-break:keep-all]">{t('admin.localLogin.glassHint')}</span>
            {state.break_glass_unusable.length > 0 && <UiCallout tone="warning">{t('admin.localLogin.glassUnusable', { names: state.break_glass_unusable.join(', ') })}</UiCallout>}
          </div>
          <UiSwitch modelValue={state.disabled} onUpdateModelValue={v => void put({ disabled: v })} label={t('admin.localLogin.disable')} description={t('admin.localLogin.disableDesc')} />
          {state.disabled && <UiCallout tone="info">{t('admin.localLogin.rescue')} <code className="break-all font-mono text-xs">python -m app.cli auth-rescue --local-login-on</code></UiCallout>}
        </div>
      )}
    </SettingsCard>
  )
}

export function AdminIdpPanel({ testHandle, onTestSeen }: { testHandle: string; onTestSeen: () => void }) {
  const { t } = useI18n()
  const groups = useGroupOptions()
  const [data, setData] = useState<IdpList | null>(null)
  const [error, setError] = useState(false)
  const [view, setView] = useState<View>({ kind: 'list' })
  const [picking, setPicking] = useState(false)
  // 저장한 후 편집 화면을 서버의 값으로 다시 표시하기 위한 번호
  const [version, setVersion] = useState(0)
  const [result, setResult] = useState<IdpTestResult | null>(null)

  async function load() {
    setError(false)
    try { setData(await $fetch<IdpList>('/api/admin/auth/idp')); setVersion(v => v + 1) } catch { setError(true) }
  }
  useEffect(() => { void load() }, [])
  useEffect(() => {
    if (!testHandle) return
    $fetch<IdpTestResult>(`/api/admin/auth/idp/test/${encodeURIComponent(testHandle)}`)
      .then(setResult).catch(e => addToast('error', errorDetail(e) || t('admin.idp.trialFailed')))
    onTestSeen()
    // 결과는 한 번만 조회할 수 있다
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [testHandle])

  if (error) return <UiErrorTile placement="card" title={t('admin.idp.loadError')} onRetry={() => void load()} />
  if (!data) return <UiSkeleton preset="card" rows={3} />

  const editing = view.kind === 'edit' ? data.providers.find(p => p.id === view.id) ?? null : null
  const template = view.kind === 'new' ? view.template : data.templates.find(x => x.id === editing?.template)
  const toList = () => setView({ kind: 'list' })

  return (
    <>
      {result && <IdpTestCard result={result} onClose={() => setResult(null)} />}
      {template ? (
        <>
          <UiButton variant="ghost" size="sm" icon="arrow-left" className="self-start" onClick={toList}>{t('admin.idp.back')}</UiButton>
          <AdminIdpForm
            key={editing ? `${editing.id}-${version}` : template.id}
            template={template}
            provider={editing}
            redirectFormat={data.redirect_uri_format}
            groups={groups}
            onSaved={(id) => { void load().then(() => setView({ kind: 'edit', id })) }}
            onDeleted={() => { toList(); void load() }}
            onCancel={toList}
          />
        </>
      ) : (
        <>
          <SettingsCard
            title={t('admin.idp.title')}
            description={t('admin.idp.desc')}
            flush
            header={data.providers.length > 0 && <UiButton variant="outline" size="sm" icon="plus" className="shrink-0" onClick={() => setPicking(true)}>{t('admin.idp.add')}</UiButton>}
          >
            {data.providers.length === 0 && (
              <UiEmptyState variant="inline" inset title={t('admin.idp.empty')} actionLabel={t('admin.idp.add')} onAction={() => setPicking(true)} className="border-t border-border" />
            )}
            {data.providers.map(p => (
              <button key={p.id} type="button" onClick={() => setView({ kind: 'edit', id: p.id })} className="flex min-h-[56px] w-full items-center gap-3 border-t border-border px-5 py-2 text-left text-[13px] hover:bg-accent/40 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-inset focus-visible:ring-ring">
                <span className="min-w-0 flex-1">
                  <span className="flex flex-wrap items-center gap-2 font-semibold text-foreground">
                    {p.name}
                    <UiBadge tone={p.enabled ? 'success' : 'neutral'} tint size={18}>{p.enabled ? t('admin.duo.on') : t('admin.duo.off')}</UiBadge>
                    {p.trust_mfa && <UiBadge tone="neutral" tint size={18}>{t('admin.idp.trustBadge')}</UiBadge>}
                  </span>
                  <span className="block truncate text-xs text-muted-foreground">{t('admin.idp.rowMeta', { issuer: p.issuer || '—', n: p.linked, last: ymd(p.last_login_at) })}</span>
                </span>
                <UiIcon name="chevron-right" className="h-4 w-4 shrink-0 text-muted-foreground" />
              </button>
            ))}
          </SettingsCard>
          <LocalLoginCard />
        </>
      )}
      {picking && (
        <AdminTemplatePicker
          title={t('admin.idp.add')}
          description={t('admin.idp.pickDesc')}
          cards={data.templates.map(x => ({ id: x.id, name: x.name, description: t(`admin.idp.tpl.${x.id}.note`) }))}
          nextLabel={() => t('common.next')}
          onClose={() => setPicking(false)}
          onNext={(id) => { setPicking(false); setView({ kind: 'new', template: data.templates.find(x => x.id === id)! }) }}
        />
      )}
    </>
  )
}
