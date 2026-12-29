/** 관리 › 보안 › 2단계 인증(Duo) — Duo 관리 API 의 자격, 계정 정지·삭제의 반영, 인증 로그 수집(모두 선택). */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiButton } from '~/components/ui/Button'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiInput } from '~/components/ui/Input'
import { UiSelect } from '~/components/ui/Select'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail } from '~/components/auth/mfaMessages'
import { AdminSecretField } from './AdminSecretField'
import { duoAdminSavePayload, shortTime, type DuoAdminCfg } from './duoTypes'

const API = '/api/admin/auth/duo-admin'

export function AdminDuoAdminPanel({ onSaved }: { onSaved: () => void }) {
  const { t } = useI18n()
  const [orig, setOrig] = useState<DuoAdminCfg | null>(null)
  const [draft, setDraft] = useState<DuoAdminCfg | null>(null)
  const [skey, setSkey] = useState('')
  const [loadError, setLoadError] = useState(false)
  const [busy, setBusy] = useState(false)
  const [saved, setSaved] = useState(false)
  const [test, setTest] = useState<{ ok: boolean; message: string } | null>(null)

  function apply(c: DuoAdminCfg) { setOrig(c); setDraft(c); setSkey('') }
  async function load() {
    setLoadError(false)
    try { apply(await $fetch<DuoAdminCfg>(API)) } catch { setLoadError(true) }
  }
  useEffect(() => {
    void load()
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  if (loadError) return <UiErrorTile placement="card" title={t('admin.duoAdmin.loadError')} onRetry={() => void load()} />
  if (!orig || !draft) return <UiSkeleton preset="card" rows={2} />

  const set = <K extends keyof DuoAdminCfg>(k: K, v: DuoAdminCfg[K]) => setDraft({ ...draft, [k]: v })
  const body = duoAdminSavePayload(orig, draft, skey)
  const configured = !!orig.ikey && orig.has_skey && !!orig.api_host
  const col = orig.collector

  async function run(fn: () => Promise<void>, failed: string) {
    setBusy(true)
    try { await fn() } catch (e) { addToast('error', errorDetail(e) || failed) } finally { setBusy(false) }
  }
  const save = () => run(async () => {
    apply(await $fetch<DuoAdminCfg>(API, { method: 'PUT', body }))
    setSaved(true)
    setTimeout(() => setSaved(false), 2000)
    onSaved()
  }, t('admin.duoAdmin.saveFailed'))
  const runTest = () => run(async () => setTest(await $fetch<{ ok: boolean; message: string }>(`${API}/test`, { method: 'POST' })), t('admin.duo.testFailed'))
  const collect = () => run(async () => {
    const collector = await $fetch<DuoAdminCfg['collector']>(`${API}/collect`, { method: 'POST' })
    setOrig(o => (o ? { ...o, collector } : o))
  }, t('admin.duoAdmin.collectFailed'))

  return (
    <SettingsCard title={t('admin.duoAdmin.title')} description={t('admin.duoAdmin.desc')} saved={saved} changes={Object.keys(body).length} saving={busy} onSave={() => void save()} onReset={() => apply(orig)}>
      <div className="flex flex-col gap-3.5">
        <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
          <UiInput label="Integration key" modelValue={draft.ikey} onUpdateModelValue={v => set('ikey', v.trim())} mono />
          <AdminSecretField label="Secret key" saved={orig.has_skey} value={skey} onChange={setSkey} />
        </div>
        <UiInput label={t('admin.duo.apiHost')} modelValue={draft.api_host_override} onUpdateModelValue={v => set('api_host_override', v.trim())} placeholder={orig.api_host} hint={t('admin.duoAdmin.apiHostHint')} mono />
        <UiSelect
          label={t('admin.duoAdmin.deprov')}
          hint={t('admin.duoAdmin.deprovHint')}
          modelValue={draft.deprovision_action}
          options={[{ value: 'off', label: t('admin.duoAdmin.deprovOff') }, { value: 'disable', label: t('admin.duoAdmin.deprovDisable') }, { value: 'delete', label: t('admin.duoAdmin.deprovDelete') }]}
          onUpdateModelValue={v => set('deprovision_action', v as DuoAdminCfg['deprovision_action'])}
        />
        <UiSwitch label={t('admin.duoAdmin.collect')} description={t('admin.duoAdmin.collectDesc')} modelValue={draft.collect_enabled} onUpdateModelValue={v => set('collect_enabled', v)} />
        {draft.collect_enabled && (
          <UiSelect
            label={t('admin.duoAdmin.interval')}
            modelValue={draft.interval_minutes}
            options={[...new Set([5, 10, 15, 30, 60, draft.interval_minutes])].sort((a, b) => a - b).map(n => ({ value: n, label: t('admin.duoAdmin.everyMin', { n }) }))}
            onUpdateModelValue={v => set('interval_minutes', Number(v))}
          />
        )}
        {configured && (
          <>
            <div className="flex flex-wrap items-center gap-2 text-xs">
              <UiButton variant="outline" size="sm" icon="refresh" disabled={busy} onClick={() => void runTest()}>{t('admin.duo.test')}</UiButton>
              <UiButton variant="outline" size="sm" disabled={busy} onClick={() => void collect()}>{t('admin.duoAdmin.collectNow')}</UiButton>
              {test && <span role="status" className={test.ok ? 'text-success' : 'text-danger'}>{test.message}</span>}
            </div>
            <p className="text-xs text-muted-foreground">
              {col ? t('admin.duoAdmin.lastRun', { t: shortTime(col.last_run), a: col.auth_total, d: col.denied, f: col.fraud }) : t('admin.duoAdmin.noCollect')}
              {col?.error && <span role="alert" className="block text-danger">{col.error}</span>}
            </p>
          </>
        )}
      </div>
    </SettingsCard>
  )
}
