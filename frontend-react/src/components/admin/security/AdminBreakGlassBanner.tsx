/** 관리 화면 상단 — Duo 를 거치지 않고 로그인한 비상 계정의 유효한 세션을 표시한다. 해당 세션이 없으면 아무것도 표시하지 않는다. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { navigateTo } from '~/lib/router'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { UiButton } from '~/components/ui/Button'
import { UiIcon } from '~/components/ui/Icon'
import { errorDetail } from '~/components/auth/mfaMessages'
import { shortTime } from './duoTypes'

interface BreakGlassLogin { username: string; sid: string; ip: string; at: number; active: boolean }

export function AdminBreakGlassBanner() {
  const { t } = useI18n()
  const [items, setItems] = useState<BreakGlassLogin[]>([])

  async function load() {
    // 화면이 자동으로 수행하는 조회이므로 재인증 창을 표시하지 않는다
    try {
      const r = await $fetch<{ items: BreakGlassLogin[] }>('/api/admin/auth/duo/break-glass', { headers: { 'X-Background': '1' } })
      setItems((r?.items ?? []).filter(x => x.active))
    } catch { setItems([]) }
  }
  useEffect(() => { void load() }, [])

  async function revoke(it: BreakGlassLogin) {
    if (!await confirmBox(t('admin.breakGlass.revokeBody', { u: it.username }), { title: t('admin.breakGlass.revokeTitle'), confirmLabel: t('admin.breakGlass.revoke'), danger: true })) return
    try { await $fetch(`/api/admin/sessions/${encodeURIComponent(it.sid)}/revoke`, { method: 'POST' }); await load() }
    catch (e) { addToast('error', errorDetail(e) || t('admin.breakGlass.revokeFailed')) }
  }

  if (!items.length) return null
  return (
    <div className="flex flex-col gap-2 px-4 pt-4 md:px-7">
      {items.map(it => (
        <div key={it.sid} role="alert" className="flex flex-wrap items-center gap-3 rounded-lg border border-danger/45 bg-danger/10 px-4 py-3 text-[13px] leading-relaxed">
          <UiIcon name="alert-triangle" className="h-4 w-4 shrink-0 text-danger" />
          <span className="min-w-0 flex-1 [word-break:keep-all]">
            {t('admin.breakGlass.body', { u: it.username, t: shortTime(it.at) })}{' '}
            <span className="text-muted-foreground">{t('admin.breakGlass.meta', { ip: it.ip || '—' })}</span>
          </span>
          <UiButton variant="outline" size="xs" onClick={() => void navigateTo('/admin/logs')}>{t('admin.breakGlass.logs')}</UiButton>
          <UiButton variant="danger" size="xs" onClick={() => void revoke(it)}>{t('admin.breakGlass.revoke')}</UiButton>
        </div>
      ))}
    </div>
  )
}
