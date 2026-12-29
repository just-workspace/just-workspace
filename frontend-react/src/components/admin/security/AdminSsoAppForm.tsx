/**
 * SSO 앱의 등록·수정 — 상대 서비스에서 받은 값, 이 서버가 발급한 값, 접근 허용 그룹, 점검.
 * Client Secret 은 등록과 재발급의 응답에서 한 번만 전달되므로, 발급하면 그 위치로 화면을 이동한다.
 */
import { useEffect, useRef, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiButton } from '~/components/ui/Button'
import { UiCallout } from '~/components/ui/Callout'
import { UiCheckbox } from '~/components/ui/Checkbox'
import { UiDisclosure } from '~/components/ui/Disclosure'
import { UiIcon } from '~/components/ui/Icon'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiInput } from '~/components/ui/Input'
import { UiSelect } from '~/components/ui/Select'
import { UiSwitch } from '~/components/ui/Switch'
import { UiTextarea } from '~/components/ui/Textarea'
import { errorDetail } from '~/components/auth/mfaMessages'
import { MultiPick, type PickOption } from './MultiPick'
import { appPayload, draftOf, fill, parseSpMetadata, ymd, type AppDraft, type AppTemplate, type AppTemplates, type SsoApp } from './ssoTypes'

const API = '/api/admin/sso/apps'

export interface AdminSsoAppFormProps {
  template: AppTemplate
  meta: AppTemplates
  /** 없으면 새로 등록한다 */
  app: SsoApp | null
  /** 방금 발급된 Client Secret */
  secret: string | null
  groups: PickOption[]
  /** 같은 템플릿의 앱이 있어도 등록하기로 선택한 경우 */
  duplicate?: boolean
  onSaved: (app: SsoApp, secret: string | null) => void
  onDeleted: () => void
  onCancel: () => void
}

/** 상대 서비스에 입력할 값의 표 */
function PasteTable({ template, meta, app, secret }: { template: AppTemplate; meta: AppTemplates; app: SsoApp; secret: string | null }) {
  const { t } = useI18n()
  const values: Record<string, string> = { ...meta.endpoints, client_id: app.client_id ?? '', client_secret: secret ?? '', saml_cert: meta.saml_cert ?? '' }
  return (
    <div className="flex flex-col gap-3">
      {template.paste.filter(p => p.value !== 'client_secret' || !app.config.public).map((p) => {
        const v = p.text ?? values[p.value ?? ''] ?? ''
        if (p.value === 'saml_cert' && v) return <UiTextarea key={p.label} label={p.label} modelValue={v} readonly mono rows={3} />
        const missing = p.value === 'client_secret' ? t('admin.sso.secretHidden', { last4: app.secret_last4 ?? '' }) : t('admin.sso.notAvailable')
        return <UiInput key={p.label} label={p.label} modelValue={v || missing} readonly mono={!!v} copyable={!!v} />
      })}
    </div>
  )
}

function CheckResult({ app }: { app: SsoApp }) {
  const { t } = useI18n()
  const [username, setUsername] = useState('')
  const [result, setResult] = useState<{ ok: boolean; checks: Record<string, boolean>; username: string; launch_url: string | null } | null>(null)
  async function run() {
    try { setResult(await $fetch(`${API}/${app.id}/check`, { method: 'POST', body: username.trim() ? { username: username.trim() } : {} })) }
    catch (e) { setResult(null); addToast('error', errorDetail(e) || t('admin.sso.checkFailed')) }
  }
  return (
    <div className="flex flex-col gap-3">
      <div className="flex items-end gap-2">
        <UiInput label={t('admin.sso.checkUser')} hint={t('admin.sso.checkUserHint')} modelValue={username} onUpdateModelValue={setUsername} autocomplete="off" className="min-w-0 flex-1" />
        <UiButton variant="outline" className="mb-[22px]" onClick={() => void run()}>{t('admin.sso.check')}</UiButton>
      </div>
      {result && (
        <ul className="flex flex-col gap-1.5 text-[13px]">
          {Object.entries(result.checks).map(([k, ok]) => (
            <li key={k} className="flex items-start gap-2">
              <UiIcon name={ok ? 'check-circle' : 'alert-circle'} className={`mt-0.5 h-4 w-4 shrink-0 ${ok ? 'text-success' : 'text-danger'}`} />
              <span>{t(`admin.sso.checks.${k}${ok ? 'Ok' : 'Bad'}`, { user: result.username })}</span>
            </li>
          ))}
          {result.launch_url && <li><a href={result.launch_url} target="_blank" rel="noreferrer" className="font-semibold text-primary hover:underline">{t('admin.sso.launch')}</a></li>}
        </ul>
      )}
    </div>
  )
}

export function AdminSsoAppForm({ template, meta, app, secret, groups, duplicate, onSaved, onDeleted, onCancel }: AdminSsoAppFormProps) {
  const { t } = useI18n()
  const [draft, setDraft] = useState<AppDraft>(() => draftOf(app, template))
  const [params, setParams] = useState<Record<string, string>>({})
  const [busy, setBusy] = useState(false)
  const pasteRef = useRef<HTMLDivElement>(null)
  const fileRef = useRef<HTMLInputElement>(null)
  useEffect(() => { if (secret) pasteRef.current?.scrollIntoView?.({ block: 'start', behavior: 'smooth' }) }, [secret])

  const set = <K extends keyof AppDraft>(k: K, v: AppDraft[K]) => setDraft(d => ({ ...d, [k]: v }))
  const oidc = template.protocol === 'oidc'

  /** 자리 값을 입력하면 템플릿의 주소를 채운다 */
  function setParam(key: string, value: string) {
    const next = { ...params, [key]: value.trim() }
    setParams(next)
    if (oidc) set('redirect_uris', (template.config.redirect_uris ?? []).map(u => fill(u, next)))
    else if (template.config.acs_url) set('acs_url', fill(template.config.acs_url, next))
  }
  const placeholder = (v: string) => (v.includes('{') ? '' : v)
  const shown: AppDraft = { ...draft, redirect_uris: draft.redirect_uris.map(placeholder), acs_url: placeholder(draft.acs_url) }
  const body = appPayload(app, shown, template)

  async function save() {
    setBusy(true)
    try {
      const saved = await $fetch<SsoApp>(app ? `${API}/${app.id}` : API, { method: app ? 'PUT' : 'POST', body: duplicate ? { ...body, duplicate: true } : body })
      addToast('success', app ? t('settingsCard.saved') : t('admin.sso.registered'))
      onSaved(saved, saved.client_secret ?? secret)
    } catch (e) { addToast('error', errorDetail(e) || t('admin.sso.saveFailed')) }
    finally { setBusy(false) }
  }
  async function regenerate(a: SsoApp) {
    if (!await confirmBox(t('admin.sso.regenerateBody'), { title: t('admin.sso.regenerateTitle'), confirmLabel: t('admin.sso.regenerate'), danger: true })) return
    try { const r = await $fetch<SsoApp>(`${API}/${a.id}/secret`, { method: 'POST' }); onSaved(r, r.client_secret ?? null) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.saveFailed')) }
  }
  async function remove(a: SsoApp) {
    if (!await confirmBox(t('admin.sso.deleteBody'), { title: t('admin.sso.deleteTitle', { name: a.name }), confirmLabel: t('common.delete'), danger: true })) return
    try { await $fetch(`${API}/${a.id}`, { method: 'DELETE' }); onDeleted() }
    catch (e) { addToast('error', errorDetail(e) || t('admin.sso.deleteFailed')) }
  }
  async function readMetadata(file: File | undefined) {
    const m = file && parseSpMetadata(await file.text())
    if (m) setDraft(d => ({ ...d, ...m, entity_id: app ? d.entity_id : m.entity_id }))
    else if (file) addToast('error', t('admin.sso.metadataInvalid'))
    if (fileRef.current) fileRef.current.value = ''
  }

  const toggle = (k: 'skip_consent' | 'allow_idp_initiated' | 'want_authn_requests_signed' | 'honor_login_hint') => (
    <UiSwitch modelValue={draft[k]} onUpdateModelValue={v => set(k, v)} label={t(`admin.sso.${k}`)} description={t(`admin.sso.${k}Desc`)} />
  )
  const heading = (s: string) => <h4 className="text-[13px] font-semibold text-foreground">{s}</h4>

  return (
    <>
      {app && (
        <div ref={pasteRef} className="scroll-mt-4">
          <SettingsCard
            title={t('admin.sso.pasteTitle', { name: template.id === 'oidc' || template.id === 'saml' ? app.name : template.name })}
            description={t(`admin.sso.tpl.${template.id}.paste`)}
            header={oidc && !app.config.public && <UiButton variant="outline" size="sm" className="shrink-0" onClick={() => void regenerate(app)}>{t('admin.sso.regenerate')}</UiButton>}
          >
            <div className="flex flex-col gap-4">
              {secret && <UiCallout tone="warning" title={t('admin.sso.secretOnce')}>{t('admin.sso.secretOnceBody')}</UiCallout>}
              <PasteTable template={template} meta={meta} app={app} secret={secret} />
              {app.secret_issued_at && <p className="text-xs text-muted-foreground">{t('admin.sso.secretIssued', { date: ymd(app.secret_issued_at) })}</p>}
            </div>
          </SettingsCard>
        </div>
      )}
      <SettingsCard
        title={app ? app.name : t('admin.sso.newTitle', { name: template.name })}
        description={t(`admin.sso.tpl.${template.id}.docs`)}
        changes={Object.keys(body).length}
        saving={busy}
        saveLabel={app ? undefined : t('admin.sso.register')}
        onSave={() => void save()}
        onReset={() => (app ? setDraft(draftOf(app, template)) : onCancel())}
        header={app && <UiIconButton icon="trash" label={t('common.delete')} onClick={() => void remove(app)} />}
      >
        <div className="flex flex-col gap-5">
          {app && <UiSwitch modelValue={draft.enabled} onUpdateModelValue={v => set('enabled', v)} label={t('admin.sso.enabled')} description={t('admin.sso.enabledDesc')} />}
          <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
            <UiInput label={t('admin.sso.name')} modelValue={draft.name} onUpdateModelValue={v => set('name', v)} className="sm:col-span-2" />
            {!app && template.params.map(p => (
              <UiInput key={p.key} label={t(`admin.sso.param.${p.key}`)} modelValue={params[p.key] ?? ''} placeholder={p.placeholder} onUpdateModelValue={v => setParam(p.key, v)} mono />
            ))}
          </div>

          {oidc ? (
            <div className="flex flex-col gap-4">
              <div className="flex flex-col gap-2">
                <span className="text-xs font-semibold text-muted-foreground">{t('admin.sso.redirectUris')}</span>
                {shown.redirect_uris.map((u, i) => (
                  <div key={i} className="flex items-center gap-2">
                    <UiInput aria-label={t('admin.sso.redirectUris')} modelValue={u} placeholder={template.config.redirect_uris?.[i] ?? 'https://app.example.com/callback'} onUpdateModelValue={v => set('redirect_uris', draft.redirect_uris.map((x, j) => (j === i ? v : x)))} className="min-w-0 flex-1" mono />
                    {draft.redirect_uris.length > 1 && <UiIconButton icon="x" label={t('common.delete')} onClick={() => set('redirect_uris', draft.redirect_uris.filter((_, j) => j !== i))} />}
                  </div>
                ))}
                <UiButton variant="outline" size="xs" icon="plus" className="self-start" onClick={() => set('redirect_uris', [...draft.redirect_uris, ''])}>{t('common.add')}</UiButton>
              </div>
              <div role="group" aria-label={t('admin.sso.scopes')} className="flex flex-wrap items-center gap-x-5 gap-y-1">
                <span className="text-xs font-semibold text-muted-foreground">{t('admin.sso.scopes')}</span>
                {meta.scopes.map(s => <UiCheckbox key={s} label={s} disabled={s === 'openid'} modelValue={draft.scopes.includes(s)} onUpdateModelValue={v => set('scopes', v ? [...draft.scopes, s] : draft.scopes.filter(x => x !== s))} />)}
              </div>
              {toggle('skip_consent')}
              {!app && <UiSwitch modelValue={draft.public} onUpdateModelValue={v => set('public', v)} label={t('admin.sso.public')} description={t('admin.sso.publicDesc')} />}
              <UiInput label={t('admin.sso.backchannel')} hint={t('admin.sso.backchannelHint')} modelValue={draft.backchannel_logout_uri} onUpdateModelValue={v => set('backchannel_logout_uri', v.trim())} mono />
            </div>
          ) : (
            <div className="flex flex-col gap-4">
              <div>
                <input ref={fileRef} type="file" accept=".xml,application/xml,text/xml" className="hidden" aria-label={t('admin.sso.metadata')} onChange={e => void readMetadata(e.target.files?.[0])} />
                <UiButton variant="outline" size="sm" icon="upload" onClick={() => fileRef.current?.click()}>{t('admin.sso.metadata')}</UiButton>
              </div>
              <div className="grid gap-x-4 gap-y-3.5">
                <UiInput label="SP Entity ID" modelValue={draft.entity_id} readonly={!!app} placeholder={template.hints?.entity_id} onUpdateModelValue={v => set('entity_id', v.trim())} mono />
                <UiInput label="ACS URL" modelValue={shown.acs_url} placeholder={template.hints?.acs_url ?? template.config.acs_url} onUpdateModelValue={v => set('acs_url', v.trim())} mono />
                <UiInput label="SLO URL" hint={t('admin.sso.sloHint')} modelValue={draft.slo_url} onUpdateModelValue={v => set('slo_url', v.trim())} mono />
                <UiSelect label={t('admin.sso.nameId')} modelValue={draft.name_id_format} options={['persistent', 'emailaddress', 'unspecified'].map(v => ({ value: v, label: t(`admin.sso.nameIds.${v}`) }))} onUpdateModelValue={v => set('name_id_format', String(v))} />
                <UiTextarea label={t('admin.sso.cert')} hint={app?.config.has_cert ? t('admin.sso.certKeep') : t('admin.sso.certHint')} rows={2} modelValue={draft.cert} onUpdateModelValue={v => set('cert', v)} placeholder="-----BEGIN CERTIFICATE-----" mono />
              </div>
              <UiDisclosure title={t('admin.sso.advanced')}>
                <div className="flex flex-col gap-4 p-4">
                  <div className="flex flex-col gap-2">
                    <span className="text-xs font-semibold text-muted-foreground">{t('admin.sso.attributes')}</span>
                    {draft.attribute_map.map(([name, source], i) => (
                      <div key={i} className="flex items-center gap-2">
                        <UiInput aria-label={t('admin.sso.attributeName')} placeholder={t('admin.sso.attributeName')} modelValue={name} onUpdateModelValue={v => set('attribute_map', draft.attribute_map.map((r, j) => (j === i ? [v.trim(), r[1]] : r)))} className="min-w-0 flex-1" mono />
                        <UiSelect aria-label={t('admin.sso.attributes')} modelValue={source} options={meta.attribute_sources.map(v => ({ value: v, label: t(`admin.sso.sources.${v}`) }))} onUpdateModelValue={v => set('attribute_map', draft.attribute_map.map((r, j) => (j === i ? [r[0], String(v)] : r)))} className="w-40" />
                        <UiIconButton icon="x" label={t('common.delete')} onClick={() => set('attribute_map', draft.attribute_map.filter((_, j) => j !== i))} />
                      </div>
                    ))}
                    <UiButton variant="outline" size="xs" icon="plus" className="self-start" onClick={() => set('attribute_map', [...draft.attribute_map, ['', 'username']])}>{t('common.add')}</UiButton>
                    <span className="text-xs text-muted-foreground [word-break:keep-all]">{t('admin.sso.attributesHint')}</span>
                  </div>
                  <UiInput label={t('admin.sso.mfaContext')} hint={t('admin.sso.mfaContextHint')} modelValue={draft.mfa_authn_context} placeholder="https://refeds.org/profile/mfa" onUpdateModelValue={v => set('mfa_authn_context', v.trim())} mono />
                  {toggle('want_authn_requests_signed')}
                  {toggle('honor_login_hint')}
                  {toggle('allow_idp_initiated')}
                </div>
              </UiDisclosure>
            </div>
          )}

          <div className="flex flex-col gap-2 border-t border-border pt-4">
            {heading(t('admin.sso.access'))}
            <MultiPick label={t('admin.sso.accessAdd')} icon="users" options={[{ value: 'admin', label: t('admin.sso.accessAdmin') }, ...groups]} value={draft.allowed_groups} onChange={v => set('allowed_groups', v)} unknown={t('admin.sso.deletedGroup')} />
            <span className="text-xs text-muted-foreground [word-break:keep-all]">{draft.allowed_groups.length ? t('admin.sso.accessSome') : t('admin.sso.accessAll')}</span>
          </div>

          {app && <div className="flex flex-col gap-3 border-t border-border pt-4">{heading(t('admin.sso.checkTitle'))}<CheckResult app={app} /></div>}
        </div>
      </SettingsCard>
    </>
  )
}
