/**
 * 전송 패널의 "묶음 파일" 구역 — 큰 선택 항목의 다운로드 작업(useFileBundles).
 *  진행 중이면 진행률과 취소, 준비되면 다운로드·링크 복사(데스크톱)·삭제, 실패하면 사유와 삭제를 표시한다.
 *  모바일에서 패널이 하단 탭을 가리지 않도록 목록의 높이를 35dvh 로 제한한다.
 */
import { useI18n } from '~/i18n'
import { formatSize, formatStamp } from '~/lib/files'
import { writeClipboard } from '~/lib/clipboard'
import { addToast } from '~/composables/useToast'
import {
  bundleLink, cancelBundle, downloadBundle, isBundleActive, type FileBundleJob,
} from '~/composables/useFileBundles'
import { UiIcon } from '~/components/ui/Icon'

const ICON_BTN = 'relative grid h-8 w-8 shrink-0 place-items-center rounded-sm focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring before:absolute before:-inset-1 before:content-[\'\']'

export function BundleJobsSection({ jobs }: { jobs: FileBundleJob[] }) {
  const { t } = useI18n()
  if (!jobs.length) return null

  function line(j: FileBundleJob) {
    if (j.status === 'queued') return <div className="text-xs text-muted-foreground">{t('files.bundle.queued')}</div>
    if (j.status === 'running') {
      if (!j.total_bytes && !j.done_bytes) return <div className="text-xs text-muted-foreground">{t('files.bundle.counting')}</div>
      return (
        <div className="mt-1 flex items-center gap-2">
          <span className="h-1 flex-1 rounded-full bg-muted" aria-hidden="true">
            <span className="block h-full rounded-full bg-primary transition-all duration-200" style={{ width: `${j.percent}%` }} />
          </span>
          <span className="shrink-0 font-mono text-[11px] text-muted-foreground">
            {t('files.bundle.building', { percent: j.percent, done: formatSize(j.done_bytes, '0 B'), total: formatSize(j.total_bytes, '—') })}
          </span>
        </div>
      )
    }
    if (j.status === 'ready') {
      return (
        <div className="truncate text-xs">
          <span className="font-medium text-success">{t('files.bundle.ready', { size: formatSize(j.size, '0 B') })}</span>
          {j.expires_at && <span className="text-muted-foreground"> · {t('files.bundle.readyUntil', { time: formatStamp(j.expires_at) })}</span>}
          {!!j.skipped && <span className="text-muted-foreground"> · {t('files.bundle.skipped', { n: j.skipped })}</span>}
        </div>
      )
    }
    const why = j.error ? t(`files.bundle.errors.${j.error}`) : t('files.bundle.failed')
    return <div className="truncate text-xs font-medium text-danger" title={why}>{why}</div>
  }

  async function onDownload(j: FileBundleJob) {
    try { await downloadBundle(j) } catch (e: any) { addToast('error', e?.data?.detail || t('files.transfer.downloadFailed')) }
  }
  async function onCopy(j: FileBundleJob) {
    try {
      const url = await bundleLink(j)
      await writeClipboard(url)
      addToast('success', t('files.bundle.linkCopied'))
    } catch (e: any) { addToast('error', e?.data?.detail || t('files.transfer.downloadFailed')) }
  }
  async function onCancel(j: FileBundleJob) {
    try { await cancelBundle(j.id) } catch (e: any) { addToast('error', e?.data?.detail || t('files.transfer.failed')) }
  }

  return (
    <section aria-label={t('files.bundle.section')} className="border-b border-border">
      <h3 className="px-3.5 pb-1 pt-2 text-[11px] font-semibold uppercase tracking-wide text-muted-foreground">{t('files.bundle.section')}</h3>
      <ul className="max-h-[min(14rem,35dvh)] overflow-y-auto">
        {jobs.map(j => (
          <li key={j.id} className="flex min-h-12 items-center gap-2 border-t border-border py-1.5 pl-3.5 pr-1.5 text-[13px] md:min-h-[52px]">
            <div className="min-w-0 flex-1">
              <div className="truncate" title={j.name}>{j.name}</div>
              {line(j)}
            </div>
            {j.status === 'ready' && (
              <>
                <button
                  type="button"
                  className="relative inline-flex h-7 shrink-0 items-center rounded-sm bg-primary px-2.5 text-xs font-semibold text-primary-foreground hover:bg-primary/90 focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring before:absolute before:-inset-y-1.5 before:inset-x-0 before:content-['']"
                  onClick={() => void onDownload(j)}
                >{t('files.bundle.download')}</button>
                <button
                  type="button"
                  aria-label={t('files.bundle.copyLink')}
                  title={t('files.bundle.copyLink')}
                  className={`${ICON_BTN} hidden text-muted-foreground hover:bg-accent hover:text-foreground md:grid`}
                  onClick={() => void onCopy(j)}
                ><UiIcon name="link" strokeWidth={2} className="h-[15px] w-[15px]" /></button>
              </>
            )}
            <button
              type="button"
              aria-label={t(isBundleActive(j) ? 'files.bundle.cancel' : 'files.bundle.remove', { name: j.name })}
              className={`${ICON_BTN} text-muted-foreground hover:bg-accent hover:text-foreground`}
              onClick={() => void onCancel(j)}
            ><UiIcon name="close" strokeWidth={2.2} className="h-[15px] w-[15px]" /></button>
          </li>
        ))}
      </ul>
      <p className="px-3.5 py-2 text-xs text-muted-foreground">{t('files.bundle.hint')}</p>
    </section>
  )
}

export default BundleJobsSection
