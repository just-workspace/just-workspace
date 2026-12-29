/**
 * 외부 IdP 의 등록·수정 — 관리자가 입력할 값, 템플릿이 채우는 값(직접 수정 가능), 사용자 연결의 규칙, 시험 로그인.
 * 연결된 계정이 있는 상태에서 발급자나 고유 ID 클레임을 변경하면 서버가 409 로 응답하며, 연결을 유지할지 해제할지를 선택한 후 다시 저장한다.
 */
import { useState, type ReactNode } from 'react'
import { useI18n } from '~/i18n'
import { $fetch, errorStatus } from '~/lib/api'
import { hardNav } from '~/lib/hardNav'
import { addToast } from '~/composables/useToast'
import { choose } from '~/composables/useDialog'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiButton } from '~/components/ui/Button'
import { UiCallout } from '~/components/ui/Callout'
import { UiDisclosure } from '~/components/ui/Disclosure'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiInput } from '~/components/ui/Input'
import { UiSelect } from '~/components/ui/Select'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail } from '~/components/auth/mfaMessages'
import { AdminSecretField } from './AdminSecretField'
import type { PickOption } from './MultiPick'
import { fieldOpen, idpPayload, newProvider, shownValues, splitList, type IdpField, type IdpProvider, type IdpTemplate } from './ssoTypes'

export interface AdminIdpFormProps {
  template: IdpTemplate
  /** 없으면 새로 등록한다 */
  provider: IdpProvider | null
  redirectFormat: string
  groups: PickOption[]
  onSaved: (id: string) => void
  onDeleted: () => void
  onCancel: () => void
}

const API = '/api/admin/auth/idp'
const CLAIMS = ['subject_claim', 'username_claim', 'email_claim', 'email_verified_claim', 'name_claim', 'groups_claim'] as const

export function AdminIdpForm({ template, provider, redirectFormat, groups, onSaved, onDeleted, onCancel }: AdminIdpFormProps) {
  const { t } = useI18n()
  const [draft, setDraft] = useState<IdpProvider>(() => provider ?? newProvider(template, redirectFormat))
  const [secret, setSecret] = useState('')
  const [busy, setBusy] = useState(false)
  const [discovery, setDiscovery] = useState<{ ok: boolean; message?: string; signing_keys?: number; pkce_s256?: boolean } | null>(null)
  // 쉼표로 구분하는 입력과 비어 있는 매핑 행은 저장 형식과 다르므로 별도로 관리한다
  const [domains, setDomains] = useState(() => draft.allowed_domains.join(', '))
  const [map, setMap] = useState<[string, string][]>(() => Object.entries(draft.group_map))

  const set = <K extends keyof IdpProvider>(k: K, v: IdpProvider[K]) => setDraft(d => ({ ...d, [k]: v }))
  const values = shownValues(draft, template)
  const body = idpPayload(provider, {
    ...draft,
    allowed_domains: splitList(domains),
    group_map: Object.fromEntries(map.filter(([v, g]) => v.trim() && g).map(([v, g]) => [v.trim(), g])),
  }, template, secret)
  const changes = Object.keys(body).length
  const issuerEditable = fieldOpen(draft, template, 'issuer')

  async function save(extra: Record<string, unknown> = {}) {
    setBusy(true)
    try {
      const saved = await $fetch<IdpProvider>(provider ? `${API}/${provider.id}` : API, { method: provider ? 'PUT' : 'POST', body: { ...body, ...extra } })
      addToast('success', t('admin.idp.saved'))
      onSaved(saved.id)
    } catch (e) {
      const d = (e as { data?: { detail?: { code?: string; count?: number } } })?.data?.detail
      if (errorStatus(e) === 409 && d?.code === 'links_affected') {
        const r = await choose({
          title: t('admin.idp.linksTitle', { n: d.count ?? 0 }),
          message: t('admin.idp.linksBody'),
          size: '440',
          actions: [
            { key: 'cancel', label: t('common.cancel'), variant: 'ghost' },
            { key: 'keep', label: t('admin.idp.linksKeep'), variant: 'ghost' },
            { key: 'reset', label: t('admin.idp.linksReset'), variant: 'danger' },
          ],
        })
        if (r === 'keep' || r === 'reset') await save({ links: r })
      } else addToast('error', errorDetail(e) || t('admin.idp.saveFailed'))
    } finally { setBusy(false) }
  }

  async function remove(p: IdpProvider) {
    const r = await choose({
      title: t('admin.idp.deleteTitle', { name: p.name }),
      message: [t('admin.idp.deleteBody', { n: p.linked }), p.idp_only > 0 && t('admin.idp.deleteOnly', { n: p.idp_only })].filter(Boolean).join('\n'),
      size: '440',
      actions: [
        { key: 'cancel', label: t('common.cancel'), variant: 'ghost' },
        { key: 'delete', label: t('common.delete'), variant: 'danger' },
      ],
    })
    if (r !== 'delete') return
    try { await $fetch(`${API}/${p.id}`, { method: 'DELETE' }); onDeleted() }
    catch (e) { addToast('error', errorDetail(e) || t('admin.idp.deleteFailed')) }
  }

  async function trial(p: IdpProvider) {
    setBusy(true)
    try { hardNav.go((await $fetch<{ auth_url: string }>(`${API}/${p.id}/test`, { method: 'POST' })).auth_url) }
    catch (e) { setBusy(false); addToast('error', errorDetail(e) || t('admin.idp.trialFailed')) }
  }

  async function discover() {
    setDiscovery(null)
    try { setDiscovery(await $fetch(`${API}/discover`, { method: 'POST', body: { issuer: values.issuer } })) }
    catch (e) { setDiscovery({ ok: false, message: errorDetail(e) || t('admin.idp.saveFailed') }) }
  }

  function reset() {
    if (!provider) { onCancel(); return }
    setDraft(provider); setSecret(''); setDomains(provider.allowed_domains.join(', ')); setMap(Object.entries(provider.group_map))
  }

  const label = (f: IdpField) => t(`admin.idp.field.${f}`)
  const field = (f: IdpField, value: string, onChange: (v: string) => void): ReactNode => (
    <UiInput key={f} label={label(f)} modelValue={value} readonly={!fieldOpen(draft, template, f)} onUpdateModelValue={onChange} mono />
  )
  const toggle = (key: 'link_by_email' | 'jit' | 'jit_mailbox' | 'trust_email' | 'block_local_password', disabled = false) => (
    <UiSwitch modelValue={draft[key]} disabled={disabled} onUpdateModelValue={v => set(key, v)} label={t(`admin.idp.${key}`)} description={t(`admin.idp.${key}Desc`)} />
  )
  const heading = (s: string) => <h4 className="text-[13px] font-semibold text-foreground">{s}</h4>
  const hint = (s: string) => <p className="text-xs leading-relaxed text-muted-foreground [word-break:keep-all]">{s}</p>

  return (
    <SettingsCard
      title={provider ? provider.name : t('admin.idp.newTitle', { name: template.name })}
      changes={changes}
      saving={busy}
      onSave={() => void save()}
      onReset={reset}
      header={provider && (
        <span className="flex shrink-0 gap-2">
          <UiButton variant="outline" size="sm" icon="external-link" disabled={busy || changes > 0} title={changes > 0 ? t('admin.idp.trialSaveFirst') : undefined} onClick={() => void trial(provider)}>{t('admin.idp.trial')}</UiButton>
          <UiIconButton icon="trash" label={t('common.delete')} onClick={() => void remove(provider)} />
        </span>
      )}
    >
      <div className="flex flex-col gap-5">
        {hint(t(`admin.idp.tpl.${template.id}.docs`))}
        <UiSwitch modelValue={draft.enabled} onUpdateModelValue={v => set('enabled', v)} label={t('admin.idp.enabled')} description={t('admin.idp.enabledDesc')} />
        <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
          <UiInput label={t('admin.idp.name')} hint={t('admin.idp.nameHint')} modelValue={draft.name} onUpdateModelValue={v => set('name', v)} placeholder={template.name} />
          <UiInput label={t('admin.idp.id')} hint={t('admin.idp.idHint')} modelValue={draft.id} readonly={!!provider} onUpdateModelValue={v => set('id', v.toLowerCase().replace(/[^a-z0-9-]/g, '').slice(0, 32))} mono />
          {template.params.map((p) => {
            const v = draft.template_params[p.key] ?? ''
            return (
              <UiInput
                key={p.key}
                label={t(`admin.idp.param.${p.key}`)}
                modelValue={v}
                placeholder={p.placeholder}
                error={v && !new RegExp(`^(?:${p.pattern})$`).test(v) ? t('admin.idp.paramInvalid') : ''}
                onUpdateModelValue={x => set('template_params', { ...draft.template_params, [p.key]: x.trim() })}
                mono
              />
            )
          })}
          <UiInput label="Client ID" modelValue={draft.client_id} onUpdateModelValue={v => set('client_id', v.trim())} mono />
          <AdminSecretField label="Client Secret" saved={draft.has_client_secret} value={secret} onChange={setSecret} />
          <UiInput label={t('admin.idp.redirectUri')} hint={t(`admin.idp.tpl.${template.id}.paste`)} modelValue={provider?.redirect_uri ?? redirectFormat.replace('{id}', draft.id)} readonly mono copyable className="sm:col-span-2" />
        </div>

        <UiDisclosure title={t('admin.idp.connection')} description={values.issuer.includes('{') || !values.issuer ? t('admin.idp.issuerPending') : values.issuer} defaultOpen={template.editable.includes('issuer')}>
          <div className="grid gap-x-4 gap-y-3.5 p-4 sm:grid-cols-2">
            {!template.editable.includes('issuer') && (
              <UiSwitch
                className="sm:col-span-2"
                modelValue={draft.overrides.length > 0}
                label={t('admin.idp.override')}
                description={t('admin.idp.overrideDesc')}
                onUpdateModelValue={on => setDraft(on
                  ? { ...draft, ...values, overrides: (Object.keys(values) as IdpField[]).filter(f => !template.editable.includes(f)) }
                  : { ...draft, overrides: [] })}
              />
            )}
            <div className="flex items-end gap-2 sm:col-span-2">
              <UiInput label={label('issuer')} modelValue={values.issuer} readonly={!issuerEditable} onUpdateModelValue={v => set('issuer', v.trim())} mono className="min-w-0 flex-1" />
              <UiButton variant="outline" disabled={!values.issuer || values.issuer.includes('{')} onClick={() => void discover()}>{t('admin.idp.discover')}</UiButton>
            </div>
            {discovery && (
              <UiCallout tone={discovery.ok ? 'success' : 'danger'} className="sm:col-span-2">
                {discovery.ok ? [t('admin.idp.discovered', { n: discovery.signing_keys ?? 0 }), !discovery.pkce_s256 && t('admin.idp.noPkce')].filter(Boolean).join(' ') : discovery.message}
              </UiCallout>
            )}
            {field('scopes', values.scopes, v => set('scopes', v))}
            <UiSelect label={label('token_auth_method')} disabled={!fieldOpen(draft, template, 'token_auth_method')} modelValue={values.token_auth_method} options={['client_secret_basic', 'client_secret_post'].map(v => ({ value: v, label: v }))} onUpdateModelValue={v => set('token_auth_method', String(v))} />
            {CLAIMS.map(f => field(f, values[f], v => set(f, v.trim())))}
          </div>
        </UiDisclosure>

        <section className="flex flex-col gap-4 border-t border-border pt-4">
          {heading(t('admin.idp.accounts'))}
          {hint(t('admin.idp.accountsDesc'))}
          {toggle('link_by_email')}
          {toggle('jit')}
          {toggle('jit_mailbox', !draft.jit)}
          {toggle('trust_email')}
          {draft.trust_email && <UiCallout tone="warning">{t('admin.idp.trust_emailWarn')}</UiCallout>}
          <UiInput label={t('admin.idp.domains')} hint={t('admin.idp.domainsHint')} modelValue={domains} onUpdateModelValue={setDomains} placeholder="example.com, example.org" mono />
          <div className="flex flex-col gap-2">
            <span className="text-xs font-semibold text-muted-foreground">{t('admin.idp.groups')}</span>
            {map.map(([value, group], i) => (
              <div key={i} className="flex items-center gap-2">
                <UiInput aria-label={t('admin.idp.groupValue')} placeholder={t('admin.idp.groupValue')} modelValue={value} onUpdateModelValue={v => setMap(map.map((r, j) => (j === i ? [v, r[1]] : r)))} className="min-w-0 flex-1" mono />
                <UiSelect
                  aria-label={t('admin.idp.groupTarget')}
                  placeholder={t('admin.idp.groupTarget')}
                  options={group && !groups.some(g => g.value === group) ? [...groups, { value: group, label: t('admin.sso.deletedGroup') }] : groups}
                  modelValue={group || null}
                  onUpdateModelValue={v => setMap(map.map((r, j) => (j === i ? [r[0], String(v ?? '')] : r)))}
                  className="w-44"
                />
                <UiIconButton icon="x" label={t('common.delete')} onClick={() => setMap(map.filter((_, j) => j !== i))} />
              </div>
            ))}
            <UiButton variant="outline" size="xs" icon="plus" className="self-start" onClick={() => setMap([...map, ['', '']])}>{t('admin.idp.groupAdd')}</UiButton>
            {hint(t('admin.idp.groupsHint'))}
          </div>
        </section>

        <section className="flex flex-col gap-4 border-t border-border pt-4">
          {heading(t('admin.idp.mfa'))}
          <UiSwitch
            modelValue={draft.trust_mfa}
            disabled={values.mfa_method === 'none' && !draft.trust_mfa}
            onUpdateModelValue={v => set('trust_mfa', v)}
            label={t('admin.idp.trust_mfa')}
            description={values.mfa_method === 'none' ? t('admin.idp.trust_mfaNone') : t('admin.idp.trust_mfaDesc')}
          />
          {draft.trust_mfa && (
            <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
              <UiSelect label={label('mfa_method')} disabled={!fieldOpen(draft, template, 'mfa_method')} modelValue={values.mfa_method} options={(['amr', 'acr', 'none'] as const).map(v => ({ value: v, label: t(`admin.idp.method.${v}`) }))} onUpdateModelValue={v => set('mfa_method', v as IdpProvider['mfa_method'])} />
              {values.mfa_method === 'amr' && field('mfa_amr', values.mfa_amr.join(' '), v => set('mfa_amr', v.split(' ')))}
              {values.mfa_method === 'acr' && field('mfa_acr', values.mfa_acr.join(' '), v => set('mfa_acr', v.split(' ')))}
            </div>
          )}
          {toggle('block_local_password')}
        </section>
      </div>
    </SettingsCard>
  )
}
