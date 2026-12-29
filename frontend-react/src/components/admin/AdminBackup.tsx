/**
 * 백업 구역 — 관리 › 인프라 › 저장소·백업.
 * 머리 = 이름 + [지금 백업](확인 모달 → POST /api/admin/backup/run, 3초 간격 최대 6회 재조회).
 * 설정 줄 = 예약 백업 스위치 · 매일 실행할 시각(본 브라우저의 시간대로 선택하고 UTC 시로 저장) · 보관 · 파일 포함 여부 · 저장 위치(읽기 전용).
 *   변경하면 바로 저장하고 실패하면 되돌린다(PUT /api/admin/backup/schedule/config).
 * 결과 행 = 시작 시각 · 구분 · 크기 · 결과 배지, 항목별 결과(저장 · 제외 · 실패), 다운로드 · 삭제. 최근 10개.
 *
 * @example <AdminBackup id="backup" className="scroll-mt-4" />
 */
import { useEffect, useState } from 'react'
import { cn } from '~/lib/utils'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { refreshAdminOps, RUN_STATUS_KEY, RUN_STATUS_TONE } from '~/composables/useAdminOps'
import { UiSwitch } from '~/components/ui/Switch'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSelect } from '~/components/ui/Select'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiBadge } from '~/components/ui/Badge'
import { UiIcon } from '~/components/ui/Icon'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiButton } from '~/components/ui/Button'

interface Backup { id: string; created_at: string; status: string; kind: string; components: Record<string, string>; size_bytes: number; error: string }
interface Sched { enabled: boolean; hour_utc: number | string; retention_days: number | string; include_files?: boolean; target?: string }

/** 바이트 → "1.5 MB"(0 이면 빈 문자열) */
export function fmtBackupSize(n: number) {
  if (!n) return ''
  const u = ['B', 'KB', 'MB', 'GB', 'TB']; let i = 0; let v = n
  while (v >= 1024 && i < u.length - 1) { v /= 1024; i++ }
  return `${v.toFixed(1)} ${u[i]}`
}
/**
 * UTC 시(0~23) → 본 브라우저 시간대의 "HH:MM".
 * 서버는 UTC 의 "시"만 저장하고 해당 시각에 실행한다. 30분·45분 단위 시간대에서는 분이 00 이 아니다.
 * `offsetMin` 은 `Date#getTimezoneOffset()` 과 동일한 의미(UTC − 현지, 분) — 테스트에서 주입한다.
 */
export function localTimeFromUtcHour(hourUtc: number | string, offsetMin: number = new Date().getTimezoneOffset()) {
  const m = ((((Number(hourUtc) || 0) * 60 - offsetMin) % 1440) + 1440) % 1440
  return `${String(Math.floor(m / 60)).padStart(2, '0')}:${String(m % 60).padStart(2, '0')}`
}
/** 시각 선택지 — 값은 UTC 시, 표시 문자열은 현지 시각. 현지 시각 순으로 정렬한다 */
export function backupHourOptions(offsetMin: number = new Date().getTimezoneOffset()) {
  return Array.from({ length: 24 }, (_, h) => ({ value: String(h), label: localTimeFromUtcHour(h, offsetMin) }))
    .sort((a, b) => a.label.localeCompare(b.label))
}

/** 백업 항목(backend app/backup/format.py ITEMS) — 결과의 표시 순서 */
const ITEMS = ['db', 'config', 'mail', 'gitea', 'plugins-data', 'certs', 'app-signing', 'sso', 'files']
/** 항목별 결과: ok 저장 · skip 제외(사유) · 그 외 실패 */
export function backupItems(components: Record<string, string> | null | undefined): { key: string; state: 'ok' | 'skip' | 'fail' }[] {
  return Object.entries(components ?? {})
    .map(([key, v]) => ({ key, state: v.startsWith('ok') ? 'ok' as const : v.startsWith('skip') ? 'skip' as const : 'fail' as const }))
    .sort((a, b) => (ITEMS.indexOf(a.key) + 1 || 99) - (ITEMS.indexOf(b.key) + 1 || 99))
}
const ITEM_TONE = { ok: 'success', skip: 'neutral', fail: 'danger' } as const

const hourOptions = backupHourOptions()

export interface AdminBackupProps {
  /** 루트 카드 id(딥링크 #backup) */
  id?: string
  /** 루트 카드에 추가할 클래스 */
  className?: string
}

export function AdminBackup({ id, className }: AdminBackupProps) {
  const { t, locale } = useI18n()
  const [backups, setBackups] = useState<Backup[]>([])
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState(false)
  const [running, setRunning] = useState(false)
  const [sched, setSched] = useState<Sched>({ enabled: false, hour_utc: 18, retention_days: 30 })
  const [target, setTarget] = useState('')
  const [schedSaving, setSchedSaving] = useState(false)

  function fmtWhen(iso: string) {
    return new Date(iso).toLocaleString(locale === 'ko' ? 'ko-KR' : 'en-US', { month: '2-digit', day: '2-digit', hour: '2-digit', minute: '2-digit', hour12: false })
  }
  /** 조회한 기록 목록을 반환한다(지금 백업 폴링이 최신 값을 참조해야 하므로) */
  async function load(): Promise<Backup[]> {
    setLoading(true); setLoadError(false)
    try {
      const [b, s] = await Promise.all([
        $fetch<{ backups: Backup[] }>('/api/admin/backup', { credentials: 'include' }),
        $fetch<Sched>('/api/admin/backup/schedule/config', { credentials: 'include' }),
      ])
      const list = [...(b.backups || [])].sort((x, y) => (y.created_at || '').localeCompare(x.created_at || ''))
      setBackups(list)
      setSched({ enabled: s.enabled, hour_utc: s.hour_utc, retention_days: s.retention_days, include_files: s.include_files })
      setTarget(s.target || '')
      return list
    } catch { setLoadError(true); return [] } finally { setLoading(false) }
  }
  useEffect(() => { void load() }, [])

  async function runNow() {
    if (!await confirmBox(t('adminParts.backup.runConfirmBody'), { title: t('adminParts.backup.runConfirmTitle'), confirmLabel: t('adminParts.backup.runNow') })) return
    setRunning(true)
    try {
      await $fetch('/api/admin/backup/run', { method: 'POST', credentials: 'include' })
      for (let i = 0; i < 6; i++) {
        await new Promise(r => setTimeout(r, 3000))
        const list = await load()
        if (!list.some(x => x.status === 'running')) break
      }
      void refreshAdminOps()
    } catch (e: any) {
      addToast('error', t('adminParts.backup.runFailed', { error: e?.data?.detail || e?.message || e }))
    } finally { setRunning(false) }
  }

  async function remove(b: Backup) {
    if (!await confirmBox(t('adminParts.backup.deleteConfirm', { when: fmtWhen(b.created_at) }), { title: t('adminParts.backup.deleteTitle'), confirmLabel: t('common.delete'), danger: true })) return
    try {
      await $fetch(`/api/admin/backup/${b.id}`, { method: 'DELETE', credentials: 'include' })
      setBackups(list => list.filter(x => x.id !== b.id))
      void refreshAdminOps()
    } catch (e: any) { addToast('error', t('adminParts.deleteFailed', { error: e?.data?.detail || e?.message || e })) }
  }
  async function download(bid: string) {
    // 링크를 통한 다운로드에는 재인증 창을 표시할 수 없으므로 관리 API 를 먼저 조회하여 확인한다
    try { await $fetch('/api/admin/backup', { credentials: 'include' }) }
    catch (e: any) { addToast('error', e?.data?.detail || t('error.genericError')); return }
    const a = document.createElement('a')
    a.href = `/api/admin/backup/${bid}/download`
    a.download = ''
    document.body.appendChild(a)
    a.click()
    a.remove()
  }

  async function change(patch: Partial<Sched>) {
    const prev = sched
    setSched({ ...prev, ...patch })
    setSchedSaving(true)
    try {
      await $fetch('/api/admin/backup/schedule/config', { method: 'PUT', credentials: 'include', body: patch })
      addToast('success', t('settingsCard.saved'))
    } catch (e: any) {
      setSched(prev)
      addToast('error', t('adminParts.saveFailed', { error: e?.data?.detail || e?.message || e }))
    } finally { setSchedSaving(false) }
  }

  const retentionDays = String(sched.retention_days)
  const retention = [...new Set(['7', '14', '30', '60', '90', '180', '365', retentionDays])].map(d => ({ value: d, label: t('adminParts.backup.keepDays', { n: d }) }))
  const kind = (k: string) => (k === 'manual' ? t('adminParts.backup.kindManual') : t('adminParts.backup.kindScheduled'))

  return (
    <section id={id} aria-label={t('adminParts.backup.cardTitle')} className={cn('rounded-lg border border-border bg-card', className)}>
      <div className="flex flex-wrap items-center gap-2.5 px-5 pb-3 pt-4">
        <h2 className="min-w-0 flex-1 text-[13px] font-semibold text-foreground">{t('adminParts.backup.cardTitle')}</h2>
        <UiButton size="sm" disabled={running || loadError} onClick={runNow}>{running ? t('adminParts.backup.running') : t('adminParts.backup.runNow')}</UiButton>
      </div>
      {loading && !backups.length ? (
        <UiSkeleton preset="list" rows={3} className="px-5" />
      ) : loadError ? (
        <UiErrorTile placement="card" title={t('adminParts.backup.loadError')} className="mx-5 mb-4" onRetry={load} />
      ) : (
        <>
          <div className="grid gap-x-4 gap-y-3.5 border-t border-border px-5 py-4 sm:grid-cols-2">
            <UiSwitch className="sm:col-span-2" modelValue={sched.enabled} label={t('adminParts.backup.scheduleDaily')} description={sched.enabled ? undefined : t('adminParts.backup.descOff')} disabled={schedSaving} onUpdateModelValue={v => void change({ enabled: v })} />
            {/* 선택지의 값이 UTC 시이므로 그대로 저장한다 — 표시 문자열만 본 브라우저의 시간대 기준 */}
            <UiSelect modelValue={String(Number(sched.hour_utc) || 0)} label={t('adminParts.backup.time')} options={hourOptions} disabled={!sched.enabled || schedSaving} onUpdateModelValue={v => void change({ hour_utc: Number(v ?? 0) })} />
            <UiSelect modelValue={retentionDays} label={t('adminParts.backup.retention')} options={retention} disabled={!sched.enabled || schedSaving} onUpdateModelValue={v => void change({ retention_days: Number(v) })} />
            <UiSwitch className="sm:col-span-2" modelValue={sched.include_files !== false} label={t('adminParts.backup.includeFiles')} description={t('adminParts.backup.includeFilesHint')} disabled={schedSaving} onUpdateModelValue={v => void change({ include_files: v })} />
            <div className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground sm:col-span-2">
              <span className="shrink-0">{t('adminParts.backup.target')}</span>
              <UiIcon name="lock" className="h-3 w-3 shrink-0" />
              <span className="min-w-0 truncate font-mono" title={target}>{target || '—'}</span>
            </div>
          </div>

          {!backups.length && <UiEmptyState variant="inline" inset title={t('adminParts.backup.empty')} className="border-t border-border" />}
          {backups.slice(0, 10).map(b => (
            <div key={b.id} className="flex flex-wrap items-center gap-x-3 gap-y-2 border-t border-border px-5 py-2.5 text-[13px]">
              <span className="w-[132px] shrink-0">
                <b className="block font-mono font-semibold text-foreground">{fmtWhen(b.created_at)}</b>
                <span className="block text-xs text-muted-foreground">{[kind(b.kind), fmtBackupSize(b.size_bytes)].filter(Boolean).join(' · ')}</span>
              </span>
              <span className="order-last flex min-w-0 basis-full flex-wrap items-center gap-1 lg:order-none lg:flex-1 lg:basis-0">
                {backupItems(b.components).map(c => (
                  <UiBadge key={c.key} tone={ITEM_TONE[c.state]} tint size={18} title={b.components[c.key]}>
                    {t(`adminParts.backup.item.${c.key}`, c.key)}{c.state !== 'ok' && ` · ${t(`adminParts.backup.${c.state}`)}`}
                  </UiBadge>
                ))}
                {b.error && <span className="basis-full text-xs text-danger [overflow-wrap:anywhere]">{b.error}</span>}
              </span>
              <UiBadge tone={RUN_STATUS_TONE[b.status] ?? 'neutral'} tint className="ml-auto lg:ml-0">{RUN_STATUS_KEY[b.status] ? t(RUN_STATUS_KEY[b.status]) : b.status}</UiBadge>
              <span className="flex shrink-0 items-center gap-1">
                <UiIconButton icon="download" label={`${t('adminParts.backup.download')} — ${fmtWhen(b.created_at)}`} variant="ghost" size="sm" disabled={b.status === 'running'} onClick={() => void download(b.id)} />
                <UiIconButton icon="trash" label={`${t('common.delete')} — ${fmtWhen(b.created_at)}`} variant="ghost" size="sm" onClick={() => void remove(b)} />
              </span>
            </div>
          ))}
        </>
      )}
    </section>
  )
}

export default AdminBackup
