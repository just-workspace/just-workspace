/**
 * 관리 › 로그인·보안 › 로그인 정책(/admin/security/policy).
 *  ① 로그인 보호 — 2단계 인증 필수 대상, 연속 실패 잠금, 접속 IP 차단, 새 기기 알림, 재인증, 접속 기록 보관 기간. 즉시 저장.
 *  ② 비밀번호 로그인의 차단과 비상 계정 = LocalLoginCard.
 *  ③ 세션 — 세션 유지·유휴 로그아웃. 카드 푸터에서 저장.
 *  ④ 전체 강제 로그아웃.
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { navigateTo } from '~/lib/router'
import { $fetch } from '~/lib/api'
import { fetchUser } from '~/composables/useAuth'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiButton } from '~/components/ui/Button'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSelect } from '~/components/ui/Select'
import { UiSwitch } from '~/components/ui/Switch'
import { LocalLoginCard } from './LocalLoginCard'

interface Policy { require_2fa: 'off' | 'admins' | 'all'; lockout_enabled: boolean; new_device_alert: boolean; idle_timeout_minutes: number; lockout_threshold: number; lockout_minutes: number; idle_choices: number[]; protocol_ip_fail_limit: number; protocol_ip_block_minutes: number; ldap_ip_fail_limit: number; protocol_ip_fail_choices?: number[]; access_log_retention_days?: number; access_log_retention_choices?: number[]; stepup_enabled: boolean; stepup_window_minutes: number; stepup_admin: boolean }

export function AdminSecPolicy() {
  const { t } = useI18n()
  function flash(set: (v: boolean) => void) { set(true); setTimeout(() => { set(false) }, 2000) }

  // ── 로그인 보호 · 세션 ──
  const [pol, setPol] = useState<Policy | null>(null)
  const [polError, setPolError] = useState(false)
  const [polSaved, setPolSaved] = useState(false)
  async function loadPolicy(): Promise<Policy | null> {
    setPolError(false)
    try { const p = await $fetch<Policy>('/api/admin/settings/security-policy'); setPol(p); return p } catch { setPolError(true); return null }
  }
  async function putPolicy(body: Partial<Policy>, setSaved: (v: boolean) => void = setPolSaved) {
    try {
      setPol(await $fetch<Policy>('/api/admin/settings/security-policy', { method: 'PUT', body }))
      flash(setSaved)
      if ('require_2fa' in body) void fetchUser()
      return true
    } catch (e: any) { addToast('error', e?.data?.detail || t('error.genericError')); return false }
  }
  const scopeOptions = [
    { value: 'off', label: t('admin.sslPage.scopeNone') },
    { value: 'admins', label: t('admin.sslPage.scopeAdmins') },
    { value: 'all', label: t('admin.sslPage.scopeAll') },
  ]

  const [sess, setSess] = useState({ remember: '30', idle: '0' })
  const [sessOrig, setSessOrig] = useState({ remember: '30', idle: '0' })
  const [sessSaving, setSessSaving] = useState(false)
  const [sessSaved, setSessSaved] = useState(false)
  async function loadSession(p: Policy | null) {
    let remember = '30'
    try {
      const g = await $fetch<{ session_remember_days: number }>('/api/admin/settings/general')
      remember = String(g.session_remember_days)
    } catch { /* 일반 설정 조회 실패 시 기본값 사용 */ }
    const next = { remember, idle: String(p?.idle_timeout_minutes ?? 0) }
    setSess(next)
    setSessOrig({ ...next })
  }
  const sessChanges = Number(sess.remember !== sessOrig.remember) + Number(sess.idle !== sessOrig.idle)
  const rememberOptions = [1, 7, 14, 30, 60, 90].map(d => ({ value: String(d), label: t('admin.sslPage.days', { n: d }) }))
  if (!rememberOptions.some(o => o.value === sess.remember)) rememberOptions.push({ value: sess.remember, label: t('admin.sslPage.days', { n: sess.remember }) })
  const ipFailOptions = (pol?.protocol_ip_fail_choices ?? [0, 10, 20, 50, 100]).map(n => ({
    value: String(n),
    label: n === 0 ? t('admin.sslPage.idleOff') : t('admin.sslPage.ipFailTimes', { n }),
  }))
  const retentionOptions = (pol?.access_log_retention_choices ?? [365, 730, 1095, 1825]).map(d => ({
    value: String(d), label: t('admin.sslPage.retentionYears', { n: Math.round(d / 365) }),
  }))
  const minutesLabel = (m: number) => (m < 60 ? t('admin.sslPage.minutes', { n: m }) : t('admin.sslPage.hours', { n: m / 60 }))
  const stepupWindows = [...new Set([5, 10, 15, 30, 60, 120, pol?.stepup_window_minutes ?? 10])].sort((a, b) => a - b)
    .map(m => ({ value: String(m), label: m % 60 ? t('admin.sslPage.minutes', { n: m }) : minutesLabel(m) }))
  const idleOptions = (pol?.idle_choices ?? [0, 15, 30, 60, 120, 240, 480]).map(m => ({
    value: String(m),
    label: m === 0 ? t('admin.sslPage.idleOff') : m < 60 ? t('admin.sslPage.minutes', { n: m }) : t('admin.sslPage.hours', { n: m / 60 }),
  }))
  async function saveSession() {
    setSessSaving(true)
    try {
      if (sess.remember !== sessOrig.remember) await $fetch('/api/admin/settings/general', { method: 'PATCH', body: { session_remember_days: Number(sess.remember) } })
      if (sess.idle !== sessOrig.idle && !await putPolicy({ idle_timeout_minutes: Number(sess.idle) }, setSessSaved)) return
      setSessOrig({ ...sess })
      flash(setSessSaved)
    } catch (e: any) { addToast('error', e?.data?.detail || t('error.genericError')) }
    finally { setSessSaving(false) }
  }

  async function logoutAll() {
    if (!await confirmBox(t('admin.users.logoutAllBody'), { title: t('admin.users.logoutAllTitle'), confirmLabel: t('admin.users.logoutAllConfirm'), danger: true })) return
    try {
      const r = await $fetch<{ users_affected: number }>('/api/admin/sessions/logout-all', { method: 'POST' })
      addToast('success', t('admin.users.logoutAllDone', { n: r.users_affected }))
      setTimeout(() => void navigateTo('/login'), 1200)
    } catch (e: any) { addToast('error', e?.data?.detail || t('admin.users.logoutAllFailed')) }
  }

  useEffect(() => {
    void (async () => { const p = await loadPolicy(); void loadSession(p) })()
  }, [])

  return (
    <AdminPageShell title={t('shell.adminNav.label.secPolicy')} subtitle={t('admin.sslPage.policySubtitle')} width="form">
      {/* 로그인 보호 */}
      <SettingsCard title={t('admin.sslPage.protectTitle')} description={t('admin.sslPage.protectDesc')} saved={polSaved} flush>
        {polError ? (
          <UiErrorTile placement="card" title={t('admin.sslPage.policyLoadError')} className="mx-5 mb-4" onRetry={loadPolicy} />
        ) : !pol ? (
          <UiSkeleton preset="list" rows={3} />
        ) : (
          <>
            <div className="flex min-h-[52px] flex-wrap items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('admin.sslPage.require2fa')}</b>
                <span className="block text-xs text-muted-foreground">{t('admin.sslPage.require2faDesc')}</span>
              </span>
              <UiSelect
                modelValue={pol.require_2fa}
                onUpdateModelValue={v => { void putPolicy({ require_2fa: v as Policy['require_2fa'] }) }}
                options={scopeOptions}
                size="sm"
                aria-label={t('admin.sslPage.scopeAria')}
                className="w-40"
              />
            </div>
            <div className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('admin.sslPage.lockout', { n: pol.lockout_threshold, m: pol.lockout_minutes })}</b>
                <span className="block text-xs text-muted-foreground">{t('admin.sslPage.lockoutDesc')}</span>
              </span>
              <UiSwitch modelValue={pol.lockout_enabled} ariaLabel={t('admin.sslPage.lockout', { n: pol.lockout_threshold, m: pol.lockout_minutes })} onUpdateModelValue={v => { void putPolicy({ lockout_enabled: v }) }} />
            </div>
            {([['protocol_ip_fail_limit', 'mailIp'], ['ldap_ip_fail_limit', 'ldapIp']] as const).map(([key, label]) => (
              <div key={key} className="flex min-h-[52px] flex-wrap items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
                <span className="min-w-0 flex-1">
                  <b className="block font-semibold text-foreground">{t(`admin.sslPage.${label}`, { m: pol.protocol_ip_block_minutes })}</b>
                  <span className="block text-xs text-muted-foreground">{t(`admin.sslPage.${label}Desc`)}</span>
                </span>
                <UiSelect
                  modelValue={String(pol[key])}
                  onUpdateModelValue={v => { void putPolicy({ [key]: Number(v) }) }}
                  options={ipFailOptions}
                  size="sm"
                  aria-label={t(`admin.sslPage.${label}`, { m: pol.protocol_ip_block_minutes })}
                  className="w-40"
                />
              </div>
            ))}
            <div className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
              <span className="min-w-0 flex-1">
                <b className="block font-semibold text-foreground">{t('admin.sslPage.newDevice')}</b>
                <span className="block text-xs text-muted-foreground">{t('admin.sslPage.newDeviceDesc')}</span>
              </span>
              <UiSwitch modelValue={pol.new_device_alert} ariaLabel={t('admin.sslPage.newDevice')} onUpdateModelValue={v => { void putPolicy({ new_device_alert: v }) }} />
            </div>
            {([['stepup_enabled', 'stepup'], ...(pol.stepup_enabled ? [['stepup_admin', 'stepupAdmin']] : [])] as [keyof Policy, string][]).map(([key, label]) => (
              <div key={key} className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
                <span className="min-w-0 flex-1">
                  <b className="block font-semibold text-foreground">{t(`admin.security.${label}`)}</b>
                  <span className="block text-xs text-muted-foreground">{t(`admin.security.${label}Desc`)}</span>
                </span>
                <UiSwitch modelValue={!!pol[key]} ariaLabel={t(`admin.security.${label}`)} onUpdateModelValue={v => { void putPolicy({ [key]: v }) }} />
              </div>
            ))}
            {pol.stepup_enabled && (
              <div className="flex min-h-[52px] flex-wrap items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
                <span className="min-w-0 flex-1">
                  <b className="block font-semibold text-foreground">{t('admin.security.stepupWindow')}</b>
                  <span className="block text-xs text-muted-foreground">{t('admin.security.stepupWindowDesc')}</span>
                </span>
                <UiSelect
                  modelValue={String(pol.stepup_window_minutes)}
                  onUpdateModelValue={v => { void putPolicy({ stepup_window_minutes: Number(v) }) }}
                  options={stepupWindows}
                  size="sm"
                  aria-label={t('admin.security.stepupWindow')}
                  className="w-40"
                />
              </div>
            )}
            {pol.access_log_retention_days !== undefined && (
              <div className="flex min-h-[52px] flex-wrap items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
                <span className="min-w-0 flex-1">
                  <b className="block font-semibold text-foreground">{t('admin.sslPage.accessLogRetention')}</b>
                  <span className="block text-xs text-muted-foreground">{t('admin.sslPage.accessLogRetentionDesc')}</span>
                </span>
                <UiSelect
                  modelValue={String(pol.access_log_retention_days)}
                  onUpdateModelValue={v => { void putPolicy({ access_log_retention_days: Number(v) }) }}
                  options={retentionOptions}
                  size="sm"
                  aria-label={t('admin.sslPage.accessLogRetention')}
                  className="w-40"
                />
              </div>
            )}
          </>
        )}
      </SettingsCard>

      {/* 비밀번호 로그인의 차단 */}
      <LocalLoginCard />

      {/* 세션 */}
      <SettingsCard title={t('admin.sslPage.sessionTitle')} changes={sessChanges} saving={sessSaving} saved={sessSaved} onSave={saveSession} onReset={() => setSess({ ...sessOrig })}>
        <div className="grid gap-x-4 gap-y-3.5 sm:grid-cols-2">
          <UiSelect modelValue={sess.remember} onUpdateModelValue={v => setSess(s => ({ ...s, remember: String(v) }))} options={rememberOptions} label={t('admin.sslPage.remember')} hint={t('admin.sslPage.rememberHint')} />
          <UiSelect modelValue={sess.idle} onUpdateModelValue={v => setSess(s => ({ ...s, idle: String(v) }))} options={idleOptions} label={t('admin.sslPage.idle')} hint={t('admin.sslPage.idleHint')} />
        </div>
      </SettingsCard>

      {/* 전체 강제 로그아웃 */}
      <section aria-label={t('admin.users.logoutAllButton')} className="flex flex-wrap items-center gap-3 rounded-lg border border-border bg-card px-5 py-3.5 text-[13px]">
        <span className="min-w-0 flex-1 basis-60">
          <b className="block font-semibold text-foreground">{t('admin.users.logoutAllButton')}</b>
          <span className="block text-xs text-muted-foreground">{t('admin.sslPage.logoutAllDesc')}</span>
        </span>
        <UiButton variant="outline" size="sm" onClick={() => void logoutAll()}>{t('admin.users.logoutAllConfirm')}</UiButton>
      </section>
    </AdminPageShell>
  )
}
