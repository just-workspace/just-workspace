/**
 * 관리 › 로그인·보안 › SSO 앱 — 워크스페이스 계정으로 로그인하는 서비스의 목록과 등록, 서명 키, SAML 설정.
 *
 * 입력할 것이 없는 템플릿은 선택 창의 [등록]에서 바로 등록하고 Client Secret 을 표시한다. 같은 템플릿의 앱이 있으면 기존 앱을 열지
 * 새로 등록할지를 먼저 선택한다(서버도 409 로 거부한다).
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch, errorStatus } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { choose, confirmBox } from '~/composables/useDialog'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiCallout } from '~/components/ui/Callout'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail } from '~/components/auth/mfaMessages'
import { AdminSsoAppForm } from './AdminSsoAppForm'
import { AdminTemplatePicker } from './AdminTemplatePicker'
import { useGroupOptions } from './adminLists'
import { appSubtitle, ymd, type AppTemplate, type AppTemplates, type SigningKeys, type SsoApp } from './ssoTypes'

const API = '/api/admin/sso'
type View = { kind: 'list' } | { kind: 'new'; template: AppTemplate; duplicate: boolean } | { kind: 'edit'; id: string; secret: string | null }

/** 서명 키와 SAML 설정 */
export function SsoKeysCard() {
  const { t } = useI18n()
  const [keys, setKeys] = useState<SigningKeys | null>(null)
  const [settings, setSettings] = useState<{ slo: boolean; mfa_authn_context: boolean } | null>(null)
  const [error, setError] = useState(false)
  const [busy, setBusy] = useState(false)
  async function load() {
    setError(false)
    try {
      const [k, s] = await Promise.all([$fetch<SigningKeys>(`${API}/keys`), $fetch<{ slo: boolean; mfa_authn_context: boolean }>(`${API}/settings`)])
      setKeys(k); setSettings(s)
    } catch { setError(true) }
  }
  useEffect(() => { void load() }, [])

  async function act(action: 'prepublish' | 'promote' | 'revoke') {
    if (action !== 'prepublish' && !await confirmBox(t(`admin.sso.keys.${action}Body`), { title: t(`admin.sso.keys.${action}Title`), confirmLabel: t(`admin.sso.keys.${action}`), danger: true, size: '440' })) return
    setBusy(true)
    try { const r = await $fetch<Pick<SigningKeys, 'oidc'>>(`${API}/keys/${action}`, { method: 'POST' }); setKeys(k => k && { ...k, ...r }) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.keys.failed')) }
    finally { setBusy(false) }
  }
  async function put(body: Partial<{ slo: boolean; mfa_authn_context: boolean }>) {
    try { setSettings(await $fetch(`${API}/settings`, { method: 'PUT', body })) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.saveFailed')) }
  }

  if (error) return <UiErrorTile placement="card" title={t('admin.sso.keys.loadError')} onRetry={() => void load()} />
  if (!keys || !settings) return <UiSkeleton preset="card" rows={2} />
  const tone = { active: 'success', next: 'primary', retired: 'neutral' } as const
  return (
    <>
      <SettingsCard title={t('admin.sso.keys.title')} description={t('admin.sso.keys.desc')} flush>
        {keys.oidc.map(k => (
          <div key={k.kid} className="flex min-h-[48px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
            <span className="min-w-0 flex-1">
              <span className="block truncate font-mono text-xs text-foreground">{k.kid}</span>
              <span className="block text-xs text-muted-foreground">
                {[t('admin.sso.keys.created', { date: ymd(k.created_at) }), k.rotate_at && t('admin.sso.keys.rotates', { date: ymd(k.rotate_at) }), k.remove_at && t('admin.sso.keys.removes', { date: ymd(k.remove_at) })].filter(Boolean).join(' · ')}
              </span>
            </span>
            <UiBadge tone={tone[k.state]} tint size={18}>{t(`admin.sso.keys.state.${k.state}`)}</UiBadge>
          </div>
        ))}
        <div className="flex flex-wrap gap-2 border-t border-border px-5 py-3">
          <UiButton variant="outline" size="xs" disabled={busy || keys.oidc.some(k => k.state === 'next')} onClick={() => void act('prepublish')}>{t('admin.sso.keys.prepublish')}</UiButton>
          <UiButton variant="outline" size="xs" disabled={busy} onClick={() => void act('promote')}>{t('admin.sso.keys.promote')}</UiButton>
          <UiButton variant="outline" size="xs" className="text-danger" disabled={busy} onClick={() => void act('revoke')}>{t('admin.sso.keys.revoke')}</UiButton>
        </div>
      </SettingsCard>
      {keys.saml_available && (
        <SettingsCard title={t('admin.sso.saml.title')} description={t('admin.sso.saml.desc')}>
          <div className="flex flex-col gap-4">
            {keys.saml
              ? (
                <p className="text-[13px] text-foreground">
                  {t('admin.sso.saml.cert', { date: ymd(keys.saml.not_after) })}
                  <span className="mt-0.5 block break-all font-mono text-xs text-muted-foreground">SHA-256 {keys.saml.fingerprint_sha256}</span>
                </p>
              )
              : <UiCallout tone="warning">{t('admin.sso.saml.down')}</UiCallout>}
            <UiSwitch modelValue={settings.slo} onUpdateModelValue={v => void put({ slo: v })} label={t('admin.sso.saml.slo')} description={t('admin.sso.saml.sloDesc')} />
            <UiSwitch modelValue={settings.mfa_authn_context} onUpdateModelValue={v => void put({ mfa_authn_context: v })} label={t('admin.sso.saml.mfa')} description={t('admin.sso.saml.mfaDesc')} />
          </div>
        </SettingsCard>
      )}
    </>
  )
}

export function AdminSsoPanel() {
  const { t } = useI18n()
  const groups = useGroupOptions()
  const [apps, setApps] = useState<SsoApp[] | null>(null)
  const [samlError, setSamlError] = useState(false)
  const [meta, setMeta] = useState<AppTemplates | null>(null)
  const [error, setError] = useState(false)
  const [view, setView] = useState<View>({ kind: 'list' })
  const [picking, setPicking] = useState(false)
  const [busy, setBusy] = useState(false)
  const [version, setVersion] = useState(0)

  async function load() {
    setError(false)
    try {
      const [r, m] = await Promise.all([$fetch<{ apps: SsoApp[]; saml_error: boolean }>(`${API}/apps`), meta ?? $fetch<AppTemplates>(`${API}/templates`)])
      setApps(r.apps); setSamlError(r.saml_error); setMeta(m); setVersion(v => v + 1)
    } catch { setError(true) }
  }
  useEffect(() => {
    void load()
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  const open = (id: string, secret: string | null = null) => load().then(() => setView({ kind: 'edit', id, secret }))

  /** 같은 템플릿의 앱이 있으면 확인한다. 반환값: 새로 등록하면 true, 기존 앱을 열었거나 취소했으면 false */
  async function confirmDuplicate(name: string, same: { id: string; name: string }[]): Promise<boolean> {
    const r = await choose({
      title: t('admin.sso.dupTitle', { name }),
      message: t('admin.sso.dupBody', { apps: same.map(a => a.name).join(', ') }),
      size: '440',
      actions: [
        { key: 'open', label: t('admin.sso.dupOpen'), variant: 'primary' },
        { key: 'new', label: t('admin.sso.dupNew'), variant: 'ghost' },
        { key: 'cancel', label: t('common.cancel'), variant: 'ghost' },
      ],
    })
    if (r === 'open') void open(same[0].id)
    return r === 'new'
  }

  async function pick(id: string) {
    const template = meta!.templates.find(x => x.id === id)!
    const generic = id === 'oidc' || id === 'saml'
    const same = generic ? [] : (apps ?? []).filter(a => !a.readonly && a.template === id)
    setPicking(false)
    if (same.length && !await confirmDuplicate(template.name, same)) return
    let duplicate = same.length > 0
    if (!template.auto) { setView({ kind: 'new', template, duplicate }); return }
    setBusy(true)
    try {
      for (;;) {
        try {
          const app = await $fetch<SsoApp>(`${API}/apps`, { method: 'POST', body: { template: id, duplicate } })
          addToast('success', t('admin.sso.registered'))
          await open(app.id, app.client_secret ?? null)
          return
        } catch (e) {
          // 목록을 조회한 후 다른 관리자가 등록한 경우
          const d = (e as { data?: { detail?: { code?: string; apps?: { id: string; name: string }[] } } })?.data?.detail
          if (duplicate || errorStatus(e) !== 409 || d?.code !== 'duplicate' || !d.apps?.length) throw e
          if (!await confirmDuplicate(template.name, d.apps)) return
          duplicate = true
        }
      }
    } catch (e) { addToast('error', errorDetail(e) || t('admin.sso.saveFailed')) }
    finally { setBusy(false) }
  }

  async function importApp(a: SsoApp) {
    if (!await confirmBox(t('admin.sso.importBody'), { title: t('admin.sso.importTitle', { name: a.name }), confirmLabel: t('admin.sso.import'), size: '440' })) return
    try { await open((await $fetch<SsoApp>(`${API}/import`, { method: 'POST', body: { protocol: a.protocol, key: a.client_id ?? a.entity_id } })).id) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.saveFailed')) }
  }
  async function removeDynamic(a: SsoApp) {
    if (!await confirmBox(t('admin.sso.dynamicDeleteBody'), { title: t('admin.sso.deleteTitle', { name: a.name }), confirmLabel: t('common.delete'), danger: true })) return
    try { await $fetch(`${API}/apps/${encodeURIComponent(a.id)}`, { method: 'DELETE' }); await load() }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.deleteFailed')) }
  }

  if (error) return <UiErrorTile placement="card" title={t('admin.sso.loadError')} onRetry={() => void load()} />
  if (!apps || !meta) return <UiSkeleton preset="card" rows={4} />

  const editing = view.kind === 'edit' ? apps.find(a => a.id === view.id) ?? null : null
  const template = view.kind === 'new' ? view.template
    : editing && meta.templates.find(x => x.id === (editing.template ?? editing.protocol))
  const toList = () => setView({ kind: 'list' })
  if (template) {
    return (
      <>
        <UiButton variant="ghost" size="sm" icon="arrow-left" className="self-start" onClick={toList}>{t('admin.sso.back')}</UiButton>
        <AdminSsoAppForm
          key={editing ? `${editing.id}-${version}` : template.id}
          template={template}
          meta={meta}
          app={editing}
          secret={view.kind === 'edit' ? view.secret : null}
          groups={groups}
          duplicate={view.kind === 'new' && view.duplicate}
          onSaved={(app, secret) => void open(app.id, secret)}
          onDeleted={() => { toList(); void load() }}
          onCancel={toList}
        />
      </>
    )
  }

  const usable = meta.templates.filter(x => x.protocol === 'oidc' || meta.saml_available)
  return (
    <>
      <SettingsCard
        title={t('admin.sso.title')}
        description={t('admin.sso.desc')}
        flush
        header={<UiButton variant="outline" size="sm" icon="plus" className="shrink-0" disabled={busy} onClick={() => setPicking(true)}>{t('admin.sso.add')}</UiButton>}
      >
        {samlError && <UiCallout tone="danger" className="mx-5 mb-4">{t('admin.sso.samlEnvError')}</UiCallout>}
        {apps.length === 0 && <UiEmptyState variant="inline" inset title={t('admin.sso.empty')} className="border-t border-border" />}
        {apps.map(a => (
          <div key={a.id} className="flex min-h-[56px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
            <span className="min-w-0 flex-1">
              <span className="flex flex-wrap items-center gap-2 font-semibold text-foreground">
                {a.name}
                <UiBadge tone="neutral" size={18}>{a.protocol === 'oidc' ? 'OIDC' : 'SAML'}</UiBadge>
                {!a.enabled && <UiBadge tone="neutral" tint size={18}>{t('admin.duo.off')}</UiBadge>}
                {a.config.trusted && <UiBadge tone="warning" tint size={18} title={t('admin.sso.trustedHint')}>{t('admin.sso.trusted')}</UiBadge>}
              </span>
              <span className="block truncate text-xs text-muted-foreground">{[t(`admin.sso.source.${a.source}`), appSubtitle(a), a.last_login_at && t('admin.sso.lastLogin', { date: ymd(a.last_login_at) })].filter(Boolean).join(' · ')}</span>
            </span>
            {!a.readonly && <UiButton variant="ghost" size="xs" onClick={() => setView({ kind: 'edit', id: a.id, secret: null })}>{t('common.edit')}</UiButton>}
            {a.importable && <UiButton variant="ghost" size="xs" onClick={() => void importApp(a)}>{t('admin.sso.import')}</UiButton>}
            {a.source === 'dynamic' && <UiButton variant="ghost" size="xs" onClick={() => void removeDynamic(a)}>{t('common.delete')}</UiButton>}
          </div>
        ))}
      </SettingsCard>
      <SsoKeysCard />
      {picking && (
        <AdminTemplatePicker
          title={t('admin.sso.add')}
          description={meta.saml_available ? t('admin.sso.pickDesc') : t('admin.sso.pickDescNoSaml')}
          cards={usable.map(x => ({ id: x.id, name: x.name, meta: x.protocol === 'oidc' ? 'OIDC' : 'SAML', description: t(`admin.sso.tpl.${x.id}.note`) }))}
          nextLabel={id => (meta.templates.find(x => x.id === id)?.auto ? t('admin.sso.register') : t('common.next'))}
          onClose={() => setPicking(false)}
          onNext={id => void pick(id)}
        />
      )}
    </>
  )
}
