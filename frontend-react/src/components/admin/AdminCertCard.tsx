/**
 * 관리 › 로그인·보안 › SSL 인증서 — 인증서 카드. 접속 주소에 사용하는 인증서의 상태와 교체 수단.
 *
 *  · 상태: 종류(자동 발급 / 올린 인증서 / 임시) · 접속 주소 · 만료일과 잔여 일수 · 발급자 · 인증서에 포함된 이름.
 *    임시(자체 서명) 인증서인 경우 경고와 함께 보류된 구역 연결 건수를 표시한다.
 *  · [다시 발급](Let's Encrypt) · [인증서 업로드](인증서·개인 키 파일 2개 + 사설 CA 인 경우의 CA 인증서) ·
 *    [CA 인증서 업로드](업로드한 인증서를 사용하는 설치에서 발급 CA 만 추가한다 — 인증서를 1개만 업로드하여 Git 의
 *    로그인 연동이 보류로 남은 경우 해당 사실과 함께 안내한다). 모두 작업으로 실행된다 —
 *    발급 → 재로드 → 구역 재연결. 진행 상태는 1.5초마다 재조회하며, 실패 시 사용 중이던 인증서가 유지된다.
 *    업로드한 인증서가 검증을 통과하지 못하면 미통과 항목을 창 내부에 표시한다.
 *  · 화면을 다시 열어도 진행 중인 작업과 직전에 종료된(또는 하루 이내에 실패한) 작업이 표시된다.
 *  · 프런트 프록시가 인증서를 담당하는 설치에서는 안내만 표시한다.
 *  · 설치 관리자 없이 구성한 설치(또는 인증서 경로가 없는 이전 버전 설치 관리자)는 안내 한 줄만 표시한다 — 이 경우 `onLegacy(true)` 로
 *    통지하여 호출 화면이 기존 방식의 인증서 카드를 대신 표시하도록 한다.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useI18n } from '~/i18n'
import { cn } from '~/lib/utils'
import { daysUntil } from '~/composables/useAdminOps'
import { zonesApi, errorCode, isActive, type ZoneJob } from '~/composables/useSystemZones'
import { certApi, failedChecks, fixKey, shownCertJob, CERT_FILE_MAX, type CertCheck, type CertState } from '~/composables/useSystemCert'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiCallout } from '~/components/ui/Callout'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiIcon } from '~/components/ui/Icon'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiModal } from '~/components/ui/Modal'
import { UiProgress } from '~/components/ui/Progress'
import { UiSkeleton } from '~/components/ui/Skeleton'

/** 진행 상태 재조회 간격 */
export const certTiming = { pollMs: 1500 }

/** 본 코드로 실패하면 설치 관리자가 인증서를 담당하지 않는 설치이다 */
const LEGACY_CODES = ['installer_unavailable', 'installer_unsupported']
const REQUEST_ERRORS = ['busy', 'cert_managed_by_proxy', 'not_installed', 'cert_auto_needs_domain', 'file_too_large', 'cert_invalid', 'cert_ca_needs_upload']
const FAIL_CAUSES = ['cert_issue_failed', 'cert_service_start_failed', 'cert_acme_challenge_failed', 'cert_rate_limited', 'cert_dns_mismatch',
  'cert_dir_managed', 'cert_invalid', 'service_start_failed', 'service_not_ready']
const STAGES = ['issue', 'reload', 'reconnect']

export interface AdminCertCardProps {
  /** true = 설치 관리자가 인증서를 담당하지 않는 설치(기존 방식 카드 사용) · false = 본 카드가 담당 */
  onLegacy?: (legacy: boolean) => void
  className?: string
}

function Row({ label, children }: { label: string; children: React.ReactNode }) {
  return (
    <div className="flex min-h-11 flex-wrap items-center gap-x-3 gap-y-0.5 border-t border-border px-5 py-1.5">
      <dt className="w-[112px] shrink-0 text-muted-foreground">{label}</dt>
      <dd className="m-0 min-w-0 flex-1 basis-[200px]">{children}</dd>
    </div>
  )
}

function FilePick({ label, hint, file, onPick }: { label: string; hint: string; file: File | null; onPick: (f: File | null) => void }) {
  const { t } = useI18n()
  const input = useRef<HTMLInputElement | null>(null)
  return (
    <div className="flex flex-col gap-1.5">
      <span className="text-sm font-medium">{label} <span className="text-xs font-normal text-muted-foreground">{hint}</span></span>
      <div className="flex min-h-11 flex-wrap items-center gap-2.5 rounded-md border border-border px-3 py-1.5 text-[13px]">
        <UiIcon name="file" className="h-4 w-4 shrink-0 text-muted-foreground" />
        <span className={cn('min-w-0 flex-1 basis-[140px] truncate', file ? 'font-mono' : 'text-muted-foreground')}>{file ? file.name : t('admin.certCard.modal.none')}</span>
        <UiButton variant="outline" size="xs" onClick={() => input.current?.click()}>{file ? t('admin.certCard.modal.replace') : t('admin.certCard.modal.choose')}</UiButton>
      </div>
      <input ref={input} type="file" accept=".pem,.crt,.cer,.key,.txt" className="hidden" aria-label={label} onChange={e => onPick(e.target.files?.[0] || null)} />
    </div>
  )
}

export function AdminCertCard({ onLegacy, className }: AdminCertCardProps) {
  const { t, te, locale } = useI18n()
  const [cert, setCert] = useState<CertState | null>(null)
  const [errCode, setErrCode] = useState('')
  const [job, setJob] = useState<ZoneJob | null>(null)
  const [hidden, setHidden] = useState('')            // 닫은 작업 id
  const [busy, setBusy] = useState(false)
  const [actionError, setActionError] = useState('')
  const [reconnecting, setReconnecting] = useState(false)
  const [uploadOpen, setUploadOpen] = useState(false)
  const [caOnly, setCaOnly] = useState(false)         // 업로드 창의 "CA 인증서만" 모드 여부
  const [certFile, setCertFile] = useState<File | null>(null)
  const [keyFile, setKeyFile] = useState<File | null>(null)
  const [caFile, setCaFile] = useState<File | null>(null)
  const [uploadError, setUploadError] = useState('')
  const [checks, setChecks] = useState<CertCheck[]>([])
  const alive = useRef(true)
  const legacyCb = useRef(onLegacy)
  legacyCb.current = onLegacy

  const requestError = useCallback((e: unknown) => {
    const code = errorCode(e)
    if (REQUEST_ERRORS.includes(code)) return t(`admin.certCard.error.${code}`)
    return (e as { data?: { detail?: string } } | null)?.data?.detail || t('admin.certCard.error.generic')
  }, [t])

  const load = useCallback(async () => {
    try {
      const [c, recent] = await Promise.all([
        certApi.get(),
        zonesApi.jobs().then(r => (Array.isArray(r?.jobs) ? r.jobs : [])).catch(() => null),
      ])
      if (!alive.current) return
      setCert(c); setErrCode(''); setReconnecting(false)
      legacyCb.current?.(false)
      // 진행 중인 작업 우선, 없으면 가장 최근 인증서 작업(직전에 종료되었거나 하루 이내에 실패한 작업)
      const last = shownCertJob(c?.job) ?? (recent ? shownCertJob(recent.find(j => j?.kind === 'cert')) : undefined)
      if (last !== undefined) setJob(last)
    } catch (e) {
      if (!alive.current) return
      const code = errorCode(e) || 'error'
      setErrCode(code)
      legacyCb.current?.(LEGACY_CODES.includes(code))
    }
  }, [])

  useEffect(() => {
    alive.current = true
    void load()
    return () => { alive.current = false }
  }, [load])

  // 진행 중인 작업을 재조회한다. 인증서 재로드 중 연결이 일시적으로 끊길 수 있으므로 조회를 계속한다
  const activeId = isActive(job) ? job.id : ''
  useEffect(() => {
    if (!activeId) return
    let stopped = false
    let running = false
    const tick = async () => {
      if (running || stopped) return
      running = true
      try {
        const next = await zonesApi.job(activeId)
        if (stopped) return
        setReconnecting(false)
        setJob(next)
        if (!isActive(next)) await load()
      } catch {
        if (!stopped) setReconnecting(true)
      } finally { running = false }
    }
    const id = setInterval(() => { void tick() }, certTiming.pollMs)
    return () => { stopped = true; clearInterval(id) }
  }, [activeId, load])

  async function reissue() {
    setBusy(true); setActionError('')
    try { setJob(await certApi.reissueAuto()); setHidden('') } catch (e) { setActionError(requestError(e)) } finally { setBusy(false) }
  }

  function openUpload(onlyCa = false) {
    setCertFile(null); setKeyFile(null); setCaFile(null); setUploadError(''); setChecks([]); setCaOnly(onlyCa); setUploadOpen(true)
  }
  function pick(which: 'cert' | 'key' | 'ca', f: File | null) {
    if (which === 'cert') setCertFile(f); else if (which === 'key') setKeyFile(f); else setCaFile(f)
    setUploadError(''); setChecks([])
  }
  const ready = caOnly ? !!caFile : !!certFile && !!keyFile
  async function upload() {
    if (!ready) return
    const files = caOnly ? [caFile] : [certFile, keyFile, caFile]
    if (files.some(f => f && f.size > CERT_FILE_MAX)) { setUploadError(t('admin.certCard.error.file_too_large')); return }
    setBusy(true); setUploadError(''); setChecks([])
    try {
      let texts: string[] = []
      try { texts = await Promise.all(files.map(f => (f ? f.text() : Promise.resolve('')))) } catch { setUploadError(t('admin.certCard.modal.readError')); return }
      setJob(caOnly ? await certApi.uploadCa(texts[0]) : await certApi.reissueUpload(texts[0], texts[1], texts[2]))
      setHidden(''); setActionError(''); setUploadOpen(false)
    } catch (e) {
      const failed = failedChecks(e)
      setChecks(failed)
      setUploadError(failed.length ? t(caOnly ? 'admin.certCard.modal.caChecksTitle' : 'admin.certCard.modal.checksTitle') : requestError(e))
    } finally { setBusy(false) }
  }

  // ── 설치 관리자가 담당하지 않는 설치 · 조회 실패 ──
  if (errCode && !cert) {
    if (LEGACY_CODES.includes(errCode)) {
      const ns = errCode === 'installer_unavailable' ? 'noInstaller' : 'unsupported'
      return (
        <UiCallout tone="neutral" role="status" className={className} title={t(`admin.certCard.${ns}.title`)} data-testid="cert-legacy">
          <span className="text-muted-foreground">{t(`admin.certCard.${ns}.body`)}</span>
        </UiCallout>
      )
    }
    return <UiErrorTile placement="card" title={t('admin.certCard.loadError')} onRetry={() => { void load() }} className={className} />
  }
  if (!cert) {
    return <SettingsCard title={t('admin.certCard.title')} flush className={className}><UiSkeleton preset="list" rows={3} /></SettingsCard>
  }

  // ── 프런트 프록시가 담당하는 설치 ──
  if (cert.managed !== true) {
    return (
      <SettingsCard title={t('admin.certCard.title')} className={className} data-testid="cert-card" data-state="proxy">
        <UiCallout tone="neutral" role="status" title={t('admin.certCard.proxy.title')}>
          <span className="text-muted-foreground">{t('admin.certCard.proxy.body')}</span>
        </UiCallout>
      </SettingsCard>
    )
  }

  const active = isActive(job)
  const shownJob = job && job.id !== hidden ? job : null
  const days = cert.days_left ?? daysUntil(cert.not_after)
  const parsed = cert.not_after ? new Date(cert.not_after) : null
  const date = parsed && !Number.isNaN(parsed.getTime())
    ? parsed.toLocaleDateString(locale === 'ko' ? 'ko-KR' : 'en-US', { year: 'numeric', month: '2-digit', day: '2-digit' })
    : cert.not_after || ''
  const expiry = !date
    ? { tone: '', text: t('admin.certCard.expiry.unknown') }
    : days == null
      ? { tone: '', text: date }
      : days < 0
        ? { tone: 'text-danger', text: t('admin.certCard.expiry.expired', { date }) }
        : { tone: days <= 30 ? 'text-warning' : '', text: t('admin.certCard.expiry.left', { date, n: days }) }
  const badge = cert.temporary
    ? { tone: 'warning' as const, text: t('admin.certCard.badge.temporary') }
    : days != null && days < 0
      ? { tone: 'danger' as const, text: t('admin.certCard.badge.expired') }
      : days != null && days <= 30
        ? { tone: 'warning' as const, text: t('admin.certCard.badge.renew') }
        : null
  // 자동 갱신 상태(자동 발급 설치만). 이 항목이 없는 응답(이전 설치 관리자)에서는 행을 표시하지 않는다
  const renewal = cert.renewal && cert.renewal.applicable ? cert.renewal : null
  const dateOf = (iso: string | null, withTime = false) => {
    const d = iso ? new Date(iso) : null
    if (!d || Number.isNaN(d.getTime())) return ''
    const loc = locale === 'ko' ? 'ko-KR' : 'en-US'
    return withTime
      ? d.toLocaleString(loc, { year: 'numeric', month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit' })
      : d.toLocaleDateString(loc, { year: 'numeric', month: '2-digit', day: '2-digit' })
  }
  const renewalService = renewal && ['running', 'stopped', 'missing'].includes(renewal.service) ? renewal.service : 'missing'
  const renewalParts = renewal
    ? [
        dateOf(renewal.last_run_at, true)
          ? `${t('admin.certCard.renewal.lastRun', { time: dateOf(renewal.last_run_at, true) })}${renewal.last_result ? `(${t(`admin.certCard.renewal.result.${renewal.last_result === 'ok' ? 'ok' : 'failed'}`)})` : ''}`
          : '',
        dateOf(renewal.next_renewal_at) ? t('admin.certCard.renewal.next', { date: dateOf(renewal.next_renewal_at) }) : '',
      ].filter(Boolean)
    : []
  const modeKey = cert.mode && ['auto', 'upload', 'temporary', 'proxy'].includes(cert.mode) ? cert.mode : 'unknown'
  const cause = shownJob?.error?.cause || ''
  const failVars = { domain: cert.domain || '', ...(shownJob?.error?.vars as Record<string, unknown> | undefined) }
  const warnings = (shownJob?.warnings ?? []).filter(w => w && typeof w.key === 'string')
  // 업로드한 인증서이나 발급 CA 가 미확인이고, 이로 인해 구역 연결이 보류 상태로 남음 — CA 인증서를 업로드하면 해소된다
  const caNeeded = cert.mode === 'upload' && !!cert.ca_uploadable && !cert.site_ca && cert.pending.length > 0

  return (
    <>
      <SettingsCard
        title={t('admin.certCard.title')}
        description={t('admin.certCard.desc')}
        flush
        className={className}
        data-testid="cert-card"
        data-state={active ? 'busy' : cert.temporary ? 'temporary' : 'ok'}
        header={badge && <UiBadge tone={badge.tone} tint>{badge.text}</UiBadge>}
      >
        <dl className="m-0 flex flex-col text-[13px]">
          <Row label={t('admin.certCard.row.kind')}><span data-testid="cert-mode">{t(`admin.certCard.mode.${modeKey}`)}</span></Row>
          {cert.domain && <Row label={t('admin.certCard.row.domain')}><span className="break-all font-mono">{cert.domain}</span></Row>}
          <Row label={t('admin.certCard.row.expiry')}><span className={cn('font-medium', expiry.tone)} data-testid="cert-expiry">{expiry.text}</span></Row>
          {renewal && (
            <Row label={t('admin.certCard.renewal.label')}>
              <span data-testid="cert-renewal" data-service={renewalService} className="flex flex-col gap-0.5">
                <span>
                  <span className={cn('font-medium', renewalService === 'running' ? 'text-success' : 'text-danger')}>{t(`admin.certCard.renewal.service.${renewalService}`)}</span>
                  {renewalParts.map(part => <span key={part} className="text-muted-foreground"> · {part}</span>)}
                </span>
                {renewalService !== 'running' && <span className="text-xs text-muted-foreground">{t('admin.certCard.renewal.down')}</span>}
              </span>
            </Row>
          )}
          {cert.issuer && <Row label={t('admin.certCard.row.issuer')}><span className="break-words">{cert.issuer}{cert.self_signed && !cert.temporary ? ` · ${t('admin.certCard.badge.selfSigned')}` : ''}</span></Row>}
          {cert.names.length > 0 && <Row label={t('admin.certCard.row.names')}><span className="break-all font-mono" data-testid="cert-names">{cert.names.join(', ')}</span></Row>}
          {cert.ca_uploadable && <Row label={t('admin.certCard.row.ca')}><span data-testid="cert-ca" className={cert.site_ca ? '' : 'text-muted-foreground'}>{t(cert.site_ca ? 'admin.certCard.ca.trusted' : 'admin.certCard.ca.none')}</span></Row>}
        </dl>

        <div className="flex flex-col gap-3 border-t border-border px-5 py-4 text-[13px]">
          {cert.temporary && (
            <UiCallout tone="warning" role="status" title={t('admin.certCard.temporary.title')} data-testid="cert-temporary">
              <span className="text-muted-foreground">
                {t('admin.certCard.temporary.body')}
                {cert.pending.length > 0 && <>{' '}{t('admin.certCard.temporary.pending', { n: cert.pending.length })}</>}
              </span>
            </UiCallout>
          )}

          {caNeeded && !active && (
            <UiCallout tone="warning" role="status" title={t('admin.certCard.caNeeded.title')} data-testid="cert-ca-needed"
              actions={<UiButton size="xs" variant="outline" icon="upload" disabled={busy} onClick={() => openUpload(true)}>{t('admin.certCard.uploadCa')}</UiButton>}>
              <span className="text-muted-foreground">{t('admin.certCard.caNeeded.body')}</span>
            </UiCallout>
          )}

          {/* 진행 중 */}
          {shownJob && active && (
            <div className="flex flex-col gap-2" role="status" data-testid="cert-job">
              <span className="inline-flex items-center gap-1.5 font-medium text-primary">
                <UiIcon name="loader" className="h-4 w-4 animate-spin motion-reduce:animate-none" />
                {reconnecting || shownJob.status === 'unknown' ? t('admin.certCard.job.reconnecting') : t('admin.certCard.job.running')}
              </span>
              {shownJob.stages.map(s => {
                const label = STAGES.includes(s.id) ? t(`admin.certCard.stage.${s.id}`) : s.id
                return (
                  <div key={s.id} className="flex items-center gap-3 text-xs leading-4" data-testid={`cert-stage-${s.id}`}>
                    <span className="w-[112px] shrink-0 truncate text-muted-foreground">{label}</span>
                    <UiProgress className="min-w-0 flex-1" size="sm" label={label} value={s.status === 'done' ? 100 : s.status === 'running' ? null : 0} />
                    <span className="w-[52px] shrink-0 text-right text-muted-foreground">{t(`admin.zones.stageStatus.${s.status}`)}</span>
                  </div>
                )
              })}
            </div>
          )}

          {/* 종료 직후 */}
          {shownJob && shownJob.status === 'done' && (
            <UiCallout tone="success" role="status" title={t('admin.certCard.job.done')} data-testid="cert-done"
              actions={<UiIconButton label={t('common.close')} icon="close" size="sm" onClick={() => setHidden(shownJob.id)} />}>
              <span className="text-muted-foreground">
                {t('admin.certCard.job.doneBody')}
                {warnings.map(w => <span key={w.key} className="block" data-warning={w.key}>{t(te(`admin.certCard.warn.${w.key}`) ? `admin.certCard.warn.${w.key}` : 'admin.certCard.warn.other', { key: w.key })}</span>)}
              </span>
            </UiCallout>
          )}

          {/* 실패 */}
          {shownJob && shownJob.status === 'failed' && (
            <UiCallout tone="danger" role="alert" title={t('admin.certCard.job.failed')} data-testid="cert-failed"
              actions={<UiIconButton label={t('common.close')} icon="close" size="sm" onClick={() => setHidden(shownJob.id)} />}>
              <span className="text-muted-foreground">
                {t(FAIL_CAUSES.includes(cause) ? `admin.certCard.fail.${cause}` : 'admin.certCard.fail.other', failVars)}{' '}
                {t('admin.certCard.job.kept')}
                {cause && (
                  <details className="mt-1 text-xs" data-testid="cert-fail-code">
                    <summary className="cursor-pointer">{t('admin.certCard.fail.details')}</summary>
                    <span className="font-mono">{t('admin.certCard.fail.code', { cause })}</span>
                  </details>
                )}
              </span>
            </UiCallout>
          )}

          {actionError && <UiCallout tone="danger" role="alert" data-testid="cert-error">{actionError}</UiCallout>}

          <div className="flex flex-wrap items-center gap-2">
            <UiButton size="sm" icon="refresh" disabled={busy || active} onClick={() => { void reissue() }}>{t('admin.certCard.reissue')}</UiButton>
            <UiButton size="sm" variant="outline" icon="upload" disabled={busy || active} onClick={() => openUpload()}>{t('admin.certCard.upload')}</UiButton>
            {cert.ca_uploadable && !caNeeded && <UiButton size="sm" variant="ghost" disabled={busy || active} onClick={() => openUpload(true)} data-testid="cert-upload-ca">{t('admin.certCard.uploadCa')}</UiButton>}
          </div>
        </div>
      </SettingsCard>

      {uploadOpen && (
        <UiModal
          size="480"
          title={t(caOnly ? 'admin.certCard.modal.caTitle' : 'admin.certCard.modal.title')}
          onClose={() => { if (!busy) setUploadOpen(false) }}
          footer={
            <>
              {!ready && <span className="mr-auto min-w-0 text-[13px] text-muted-foreground">{t(caOnly ? 'admin.certCard.modal.needCa' : 'admin.certCard.modal.needBoth')}</span>}
              <UiButton variant="outline" size="sm" disabled={busy} onClick={() => setUploadOpen(false)}>{t('common.cancel')}</UiButton>
              <UiButton size="sm" disabled={busy || !ready} onClick={() => { void upload() }}>{busy ? t('admin.certCard.modal.submitting') : t(caOnly ? 'admin.certCard.modal.caSubmit' : 'admin.certCard.modal.submit')}</UiButton>
            </>
          }
        >
          <div className="flex flex-col gap-4 text-[13.5px]">
            <p className="m-0 text-muted-foreground">{t(caOnly ? 'admin.certCard.modal.caLead' : 'admin.certCard.modal.lead')}</p>
            {!caOnly && <FilePick label={t('admin.certCard.modal.certSlot')} hint={t('admin.certCard.modal.certHint')} file={certFile} onPick={f => pick('cert', f)} />}
            {!caOnly && <FilePick label={t('admin.certCard.modal.keySlot')} hint={t('admin.certCard.modal.keyHint')} file={keyFile} onPick={f => pick('key', f)} />}
            <FilePick label={t('admin.certCard.modal.caSlot')} hint={t(caOnly ? 'admin.certCard.modal.caOnlyHint' : 'admin.certCard.modal.caHint')} file={caFile} onPick={f => pick('ca', f)} />
            {!caOnly && <p className="m-0 -mt-2 text-xs leading-[18px] text-muted-foreground" data-testid="cert-ca-note">{t('admin.certCard.modal.caNote')}</p>}
            {uploadError && (
              <UiCallout tone="danger" role="alert" title={uploadError} data-testid="cert-upload-error">
                {checks.length > 0 && (
                  <ul className="m-0 flex list-none flex-col gap-2 p-0">
                    {checks.map((c) => {
                      const k = fixKey(c)
                      return (
                        <li key={c.id} data-check={c.id}>
                          <b className="block font-semibold text-foreground">{t(`admin.certCard.msg.${k}.title`)}</b>
                          <span className="text-muted-foreground">{t(`admin.certCard.msg.${k}.body`, { domain: cert.domain || '', ...(c.fix?.vars ?? {}), code: c.fix?.key || c.id })}</span>
                        </li>
                      )
                    })}
                  </ul>
                )}
              </UiCallout>
            )}
            {!caOnly && <p className="m-0 text-xs leading-[18px] text-muted-foreground">{t('admin.certCard.modal.footnote')}</p>}
          </div>
        </UiModal>
      )}
    </>
  )
}

export default AdminCertCard
