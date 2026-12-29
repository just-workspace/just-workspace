/**
 * 관리 › 로그인·보안 › SSL 인증서(/admin/security/ssl).
 *  ⓪ 인증서(AdminCertCard) — 설치 관리자가 인증서를 관리하는 설치: 상태, 재발급, 인증서 올리기, 진행·실패.
 *     이 경우 ①은 렌더링하지 않는다(①의 올리기로는 설치 관리자가 배치한 인증서를 교체할 수 없다).
 *     설치 관리자 없이 구성한 설치에서는 ⓪이 안내 한 줄로 축소되고 ①을 표시한다.
 *  ① SSL 인증서 — 머리 배지(만료 30일 이내 "갱신 필요"), 인증서 행(도메인 600 + "MM/DD 만료 · D-n", 상태 배지).
 *     서버 effective(관리 개요 ops-summary 의 ssl 과 동일 출처) 하나를 표시한다. 재발급 버튼은 두지 않는다.
 *     머리 오른쪽 [인증서 업로드](outline) → AdminSslUploadModal(미리 읽기·짝 검사) + 기존 삭제 줄.
 *  ② 회의 구역이 설치된 경우 회의 서버의 인증서 설정(시스템 › 서비스 상태)의 링크.
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { useZoneInstalled } from '~/composables/useSiteConfig'
import { daysUntil, refreshAdminOps } from '~/composables/useAdminOps'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { NuxtLink } from '~/components/NuxtLink'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiButton } from '~/components/ui/Button'
import { AdminSslUploadModal } from '~/components/admin/AdminSslUploadModal'
import { AdminCertCard } from '~/components/admin/AdminCertCard'

interface Effective { not_after: string | null; days_left: number | null; source: string | null; name?: string | null; issuer?: string | null }
interface Ssl { installed: boolean; subject?: string; issuer?: string; not_before?: string; not_after?: string; has_key?: boolean; error?: string; effective?: Effective }
interface Shown { name: string; issuer: string; notAfter: string; source: string }

const SRC_KEY: Record<string, string> = { file: 'srcFile', local: 'srcLocal', probe: 'srcProbe', remote: 'srcRemote' }

/** 표시할 인증서 = 서버 effective. effective 가 없는 구버전 서버에서는 업로드된 인증서 정보로 대체 */
function shownCert(s: Ssl | null): Shown | null {
  if (!s) return null
  const e = s.effective
  if (e?.source && e.not_after) return { name: e.name || '—', issuer: e.issuer || '', notAfter: e.not_after, source: e.source }
  if (e === undefined && s.installed && s.not_after) {
    const cn = (s.subject || '').match(/CN\s*=\s*([^,/]+)/)?.[1]
    const org = (s.issuer || '').match(/O\s*=\s*([^,/]+)/)?.[1]
    return { name: (cn || s.subject || '—').trim(), issuer: (org || '').trim(), notAfter: s.not_after, source: 'local' }
  }
  return null
}
// 시안 "10/27 만료 · D-12" — 관리 개요와 동일한 MM/DD 형식
function mmdd(iso: string) { const d = new Date(iso); return `${String(d.getMonth() + 1).padStart(2, '0')}/${String(d.getDate()).padStart(2, '0')}` }

export function AdminSecSsl() {
  const { t } = useI18n()
  const hasMeetings = useZoneInstalled('meetings')
  function flash(set: (v: boolean) => void) { set(true); setTimeout(() => { set(false) }, 2000) }

  // ── ⓪ 설치 관리자가 인증서를 관리하는지 여부 — null: 미확인 · true: 관리하지 않음(① 표시) · false: 관리함(⓪ 만 표시) ──
  const [legacyCert, setLegacyCert] = useState<boolean | null>(null)

  // ── ① 인증서 ──
  const [ssl, setSsl] = useState<Ssl | null>(null)
  const [sslError, setSslError] = useState(false)
  async function loadSsl() {
    setSslError(false)
    try { setSsl(await $fetch<Ssl>('/api/admin/settings/ssl')) } catch { setSslError(true) }
  }
  const shown = shownCert(ssl)
  const certDesc = !shown
    ? (ssl?.effective !== undefined ? t('admin.sslPage.certDescUnknown') : t('admin.sslPage.certDescNone'))
    : t('admin.sslPage.certDescSrc', { name: shown.name, issuer: shown.issuer || '—', src: t(`admin.sslPage.${SRC_KEY[shown.source] || 'srcRemote'}`) })
  const days = daysUntil(shown?.notAfter)
  const certBadge = days == null ? null
    : days < 0 ? { tone: 'danger' as const, text: t('admin.common.expired') }
      : days <= 30 ? { tone: 'warning' as const, text: `D-${days}` }
        : { tone: 'success' as const, text: t('admin.sslPage.ok') }
  let expiryText = ''
  const na = shown?.notAfter
  if (na) {
    if (Number.isNaN(Date.parse(na))) expiryText = na
    else {
      const date = mmdd(na)
      expiryText = days != null && days >= 0 ? t('admin.sslPage.expiresShort', { date, n: days }) : t('admin.sslPage.expiredOn', { date })
    }
  }

  // ── 인증서 올리기 ──
  const [uploaded, setUploaded] = useState(false)
  const [uploadOpen, setUploadOpen] = useState(false)
  async function onUploaded() {
    addToast('success', t('admin.sslUpload.applied'))
    await loadSsl(); void refreshAdminOps()
    flash(setUploaded)
  }
  async function removeCert() {
    if (!await confirmBox(t('admin.security.removeBody'), { title: t('admin.settings.ssl.deleteConfirm'), confirmLabel: t('common.delete'), danger: true })) return
    try { await $fetch('/api/admin/settings/ssl', { method: 'DELETE' }); setUploadOpen(false); await loadSsl(); void refreshAdminOps() }
    catch (e: any) { addToast('error', e?.data?.detail || t('error.genericError')) }
  }

  useEffect(() => { void loadSsl() }, [])

  return (
    <AdminPageShell title={t('shell.adminNav.label.secSsl')} subtitle={t('admin.sslPage.sslSubtitle')} width="form">
      {/* ⓪ 인증서(설치 관리자) */}
      <AdminCertCard onLegacy={setLegacyCert} />

      {/* ① SSL 인증서 — 설치 관리자가 인증서를 관리하지 않는 설치에서만 표시 */}
      {legacyCert === true && <SettingsCard
        title={t('admin.sslPage.certTitle')}
        description={ssl ? certDesc : ''}
        flush
        saved={uploaded}
        header={(
          <>
            {certBadge && certBadge.tone !== 'success' && <UiBadge tone={certBadge.tone} tint>{certBadge.tone === 'danger' ? t('admin.common.expired') : t('admin.sslPage.renewNeeded')}</UiBadge>}
            <UiButton variant="outline" size="sm" className="shrink-0" onClick={() => setUploadOpen(true)}>{t('admin.sslPage.uploadCert')}</UiButton>
          </>
        )}
      >
        {sslError ? (
          <UiErrorTile placement="card" title={t('admin.security.loadError')} className="mx-5 mb-4" onRetry={loadSsl} />
        ) : !ssl ? (
          <UiSkeleton preset="list" rows={1} />
        ) : !shown ? (
          <UiEmptyState
            variant="inline"
            inset
            title={ssl.effective !== undefined ? t('admin.sslPage.unknownTitle') : t('admin.settings.ssl.noCert')}
            className="border-t border-border"
          />
        ) : (
          <div className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
            <span className="min-w-0 flex-1">
              <b className="block truncate font-semibold text-foreground">{shown.name}</b>
              <span className="block truncate text-xs text-muted-foreground">{expiryText}{shown.source === 'local' && ssl.has_key === false && <> · {t('admin.security.noKey')}</>}</span>
            </span>
            {certBadge && <UiBadge tone={certBadge.tone} tint>{certBadge.text}</UiBadge>}
          </div>
        )}
      </SettingsCard>}

      {/* ② 회의 서버의 인증서 */}
      {hasMeetings && (
        <p className="px-1 text-xs text-muted-foreground">
          {t('admin.sslPage.turnNote')}{' '}
          <NuxtLink to="/admin/system" className="font-semibold text-primary hover:underline">{t('shell.adminNav.label.system')}</NuxtLink>
        </p>
      )}

      {/* 인증서 올리기(SSL 카드 머리 버튼 → 모달). 삭제 줄은 기존 기능 유지 */}
      {uploadOpen && (
        <AdminSslUploadModal
          onUploaded={() => void onUploaded()}
          onClose={() => setUploadOpen(false)}
          extra={ssl?.installed && (
            <div className="flex items-center justify-between gap-3 border-t border-border pt-3 text-xs text-muted-foreground">
              <span>{t('admin.settings.ssl.nginxHint')}</span>
              <button type="button" className="relative shrink-0 font-semibold text-danger hover:underline after:absolute after:-inset-3 after:content-['']" onClick={removeCert}>{t('admin.settings.ssl.deleteCert')}</button>
            </div>
          )}
        />
      )}
    </AdminPageShell>
  )
}
