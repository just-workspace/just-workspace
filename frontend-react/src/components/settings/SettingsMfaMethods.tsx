/**
 * 설정 › 보안 — 2단계 인증 방법(Duo · OTP 앱 코드 · 복구 코드)과 기본 방법의 선택.
 * Duo 가 적용되는 계정에만 표시한다. 그 외의 계정은 2단계 인증 카드(SettingsTwoFactor)만 사용한다.
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiBadge } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiIcon } from '~/components/ui/Icon'
import { errorDetail } from '~/components/auth/mfaMessages'

export interface MfaMethods {
  totp: boolean
  duo: boolean
  duo_required: boolean
  /** 로그인할 때 Duo 를 제시하는지 여부 */
  duo_used: boolean
  /** 2단계 필수 정책의 대상 여부 */
  policy_required: boolean
  recovery_remaining: number
  preference: 'totp' | 'duo' | null
}

export function SettingsMfaMethods({ refreshKey }: { refreshKey: number }) {
  const { t } = useI18n()
  const [m, setM] = useState<MfaMethods | null>(null)
  const [saved, setSaved] = useState(false)
  const load = () => $fetch<MfaMethods>('/api/auth/mfa/methods').then(setM).catch(() => setM(null))
  useEffect(() => { void load() }, [refreshKey])
  if (!m?.duo) return null

  async function choose(method: MfaMethods['preference']) {
    if (method === null && !await confirmBox(t('settings.mfa.stopDuoBody'), { title: t('settings.mfa.stopDuoTitle'), confirmLabel: t('settings.mfa.stopDuo'), danger: true })) return
    try {
      await $fetch('/api/auth/mfa/preference', { method: 'PUT', body: { method } })
      await load()
      setSaved(true)
      setTimeout(() => setSaved(false), 2000)
    } catch (e) { addToast('error', errorDetail(e) || t('settings.mfa.prefFailed')) }
  }

  // OTP 앱과 Duo 를 모두 사용할 수 있으면 하나가 기본이다(선택하지 않았으면 OTP 앱)
  const both = m.totp && !m.duo_required
  const duoDefault = both && m.preference === 'duo'
  let duoBadge = m.duo_used ? t('settings.mfa.inUse') : t('settings.mfa.notChosen')
  let duoAction: [string, MfaMethods['preference']] | null = null
  if (both) {
    duoBadge = duoDefault ? t('settings.mfa.default') : t('settings.mfa.available')
    if (!duoDefault) duoAction = [t('settings.mfa.makeDefault'), 'duo']
  } else if (!m.duo_used) duoAction = [t('settings.mfa.useDuo'), 'duo']
  else if (!m.duo_required && !m.policy_required) duoAction = [t('settings.mfa.stopDuo'), null]

  const rows: { icon: string; name: string; badge: string; on: boolean; desc: string; action?: typeof duoAction }[] = [
    { icon: 'shield', name: 'Duo', badge: duoBadge, on: m.duo_used, desc: t('settings.mfa.duoDesc'), action: duoAction },
    {
      icon: 'smartphone',
      name: t('auth.mfa.totpName'),
      on: both,
      badge: both && !duoDefault ? t('settings.mfa.default') : m.totp ? t('settings.mfa.registered') : t('settings.mfa.notRegistered'),
      desc: !m.totp ? t('settings.mfa.totpNoneDesc') : m.duo_required ? t('settings.mfa.totpPolicyDesc') : t('settings.mfa.totpDesc'),
      action: duoDefault ? [t('settings.mfa.makeDefault'), 'totp'] : null,
    },
  ]
  if (m.recovery_remaining > 0) {
    rows.push({ icon: 'lock', name: t('authScreens.twoFactor.recoveryCode'), on: false, badge: t('settings.mfa.recoveryLeft', { n: m.recovery_remaining }), desc: t('settings.mfa.recoveryDesc') })
  }

  return (
    <SettingsCard title={t('settings.mfa.title')} flush saved={saved} header={m.duo_required ? <span className="shrink-0 text-xs text-muted-foreground">{t('settings.mfa.policyDuo')}</span> : undefined}>
      <ul>
        {rows.map(r => (
          <li key={r.name} className="flex min-h-[60px] flex-wrap items-center gap-3 border-t border-border px-5 py-2.5 text-[13px]">
            <UiIcon name={r.icon} className="h-5 w-5 shrink-0 text-muted-foreground" />
            <span className="min-w-0 flex-1">
              <span className="flex items-center gap-2 font-semibold text-foreground">{r.name} <UiBadge tone={r.on ? 'success' : 'neutral'} tint size={18}>{r.badge}</UiBadge></span>
              <span className="block text-xs text-muted-foreground [word-break:keep-all]">{r.desc}</span>
            </span>
            {r.action && <UiButton variant="outline" size="xs" onClick={() => void choose(r.action![1])}>{r.action[0]}</UiButton>}
          </li>
        ))}
      </ul>
    </SettingsCard>
  )
}
