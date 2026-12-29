/** 설정 › 보안 — 재인증이 필요한 작업의 안내. 관리자가 재인증을 켠 경우에만 표시한다. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { useAuth } from '~/composables/useAuth'
import type { StepUpStatus } from '~/composables/useStepUp'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { untilClock } from '~/components/auth/mfaMessages'

export function SettingsStepUpInfo({ refreshKey }: { refreshKey: number }) {
  const { t } = useI18n()
  const { user } = useAuth()
  const [st, setSt] = useState<StepUpStatus | null>(null)
  useEffect(() => { $fetch<StepUpStatus>('/api/auth/stepup/status').then(setSt).catch(() => setSt(null)) }, [refreshKey])
  if (!st?.enabled) return null

  const tasks = [
    t('settings.stepup.taskPassword'), t('settings.stepup.task2fa'), t('settings.stepup.taskAppPassword'), t('settings.stepup.taskToken'),
    ...(user?.is_admin ? [t('settings.stepup.taskAdmin')] : []),
  ]
  return (
    <SettingsCard title={t('settings.stepup.title')}>
      <p className="text-[13px] leading-relaxed text-muted-foreground">
        {t('settings.stepup.body', { n: st.window_minutes })}
        {st.fresh_until && ` ${t('settings.stepup.freshUntil', { at: untilClock(st.fresh_until - Date.now() / 1000) })}`}
      </p>
      <div className="mt-3 flex flex-wrap gap-1.5">{tasks.map(x => <UiBadge key={x} tone="neutral" tint>{x}</UiBadge>)}</div>
    </SettingsCard>
  )
}
