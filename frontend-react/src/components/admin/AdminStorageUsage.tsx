/**
 * 관리 › 인프라 › 저장소·백업의 구성 요소별 사용량(GET /api/admin/storage/usage) — 비율 막대와 항목별 크기, [다시 측정].
 * 서버는 저장된 결과를 즉시 반환하고 측정은 백그라운드에서 수행한다. 측정 중이면 완료될 때까지 주기적으로 조회한다.
 */
import { useCallback, useEffect, useRef, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { formatSize } from '~/lib/date'
import { cn } from '~/lib/utils'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiSkeleton } from '~/components/ui/Skeleton'

interface Usage { components: { key: string; bytes: number | null }[] | null; measured_at: number | null; measuring: boolean }
export const usageTiming = { pollMs: 5_000 }
/** 막대의 색 — 큰 항목부터 진하게 */
const ALPHA = [1, 0.7, 0.5, 0.35, 0.22]

export function AdminStorageUsage() {
  const { t, locale } = useI18n()
  const [usage, setUsage] = useState<Usage | null>(null)
  const [error, setError] = useState(false)
  const timer = useRef<ReturnType<typeof setTimeout> | undefined>(undefined)

  const load = useCallback(async (opts: { refresh?: boolean; poll?: boolean } = {}) => {
    clearTimeout(timer.current)
    try {
      const u = await $fetch<Usage>('/api/admin/storage/usage', {
        params: opts.refresh ? { refresh: 1 } : {}, ...(opts.poll ? { headers: { 'X-Background': '1' } } : {}),
      })
      setUsage(u); setError(false)
      if (u.measuring) timer.current = setTimeout(() => void load({ poll: true }), usageTiming.pollMs)
    } catch { setError(true) }
  }, [])
  useEffect(() => { void load(); return () => clearTimeout(timer.current) }, [load])

  const list = usage?.components ?? []
  const known = list.filter((c): c is { key: string; bytes: number } => c.bytes != null)
  const total = known.reduce((sum, c) => sum + c.bytes, 0)
  const rank = [...known].sort((a, b) => b.bytes - a.bytes).map(c => c.key)
  const color = (key: string) => (rank.includes(key) ? `hsl(var(--primary) / ${ALPHA[rank.indexOf(key)] ?? 0.22})` : 'hsl(var(--muted-foreground) / 0.3)')

  return (
    <div className="flex flex-col gap-3 border-t border-border px-5 py-3.5 text-[13px]">
      <div className="flex items-center gap-2">
        <span className="min-w-0 flex-1">
          <b className="block font-semibold text-foreground">{t('admin.storageUsage.title')}</b>
          <span role="status" className="block text-xs text-muted-foreground">
            {usage?.measuring ? t('admin.storageUsage.measuring')
              : usage?.measured_at ? t('admin.storageUsage.measuredAt', { t: new Date(usage.measured_at * 1000).toLocaleString(locale === 'ko' ? 'ko-KR' : 'en-US', { dateStyle: 'short', timeStyle: 'short' }) }) : ''}
          </span>
        </span>
        <UiIconButton icon="refresh" label={t('admin.storageUsage.remeasure')} variant="ghost" size="sm" disabled={!usage || usage.measuring} onClick={() => void load({ refresh: true })} />
      </div>
      {error || (usage?.components && !list.length && !usage.measuring) ? (
        <UiErrorTile placement="card" title={t('admin.storageUsage.loadError')} onRetry={() => void load({ refresh: true })} />
      ) : !usage?.components ? (
        <UiSkeleton preset="text" rows={2} />
      ) : (
        <>
          <div aria-hidden="true" className="flex h-2.5 gap-0.5 overflow-hidden rounded-full bg-muted-foreground/15">
            {total > 0 && known.map(c => <span key={c.key} style={{ width: `${(c.bytes / total) * 100}%`, background: color(c.key) }} />)}
          </div>
          <dl className="grid grid-cols-2 gap-x-4 gap-y-3 sm:grid-cols-3">
            {list.map(c => (
              <div key={c.key} className="flex min-w-0 flex-col gap-0.5">
                <dt className="flex items-center gap-1.5 text-xs text-muted-foreground">
                  <span aria-hidden="true" className="h-2 w-2 shrink-0 rounded-[2px]" style={{ background: color(c.key) }} />
                  {t(`admin.storageUsage.item.${c.key}`, c.key)}
                </dt>
                <dd className={cn('m-0', c.bytes == null ? 'text-muted-foreground' : 'font-mono font-medium text-foreground')}>{c.bytes == null ? t('admin.storageUsage.unknown') : formatSize(c.bytes)}</dd>
              </div>
            ))}
          </dl>
        </>
      )}
    </div>
  )
}
