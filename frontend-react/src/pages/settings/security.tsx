// 설정 › 보안: 비밀번호 카드 · 2단계 인증 방법(Duo 적용 계정만) · 2단계 인증 행 · 연결된 외부 계정(외부 IdP 가 있는 경우만) · 재인증 안내(정책을 켠 경우만) · 내 세션 표.
// 관리자 정책상 2단계 인증이 필수이나 미등록 상태이면(?enroll=1 로 진입) 등록 모달을 즉시 연다.
// 연동 앱(OAuth 인가·SAML)이 등록 강제로 이동시킨 경우 ?next= 에 원래 요청 주소가 있다 — 등록을 마치면 그 주소로 복귀한다.
import { useState } from 'react'
import { useI18n } from '~/i18n'
import { useHead } from '~/lib/head'
import { useRoute } from '~/lib/router'
import { useSiteConfig } from '~/composables/useSiteConfig'
import { useAuth } from '~/composables/useAuth'
import { SettingsHeader } from '~/components/settings/SettingsHeader'
import { SettingsPasswordCard } from '~/components/settings/SettingsPasswordCard'
import { SettingsTwoFactor, enrollReturnPath } from '~/components/settings/SettingsTwoFactor'
import { SettingsSessionsTable } from '~/components/settings/SettingsSessionsTable'
import { SettingsMfaMethods } from '~/components/settings/SettingsMfaMethods'
import { SettingsLinkedAccounts } from '~/components/settings/SettingsLinkedAccounts'
import { SettingsStepUpInfo } from '~/components/settings/SettingsStepUpInfo'

export default function SettingsSecurityPage() {
  const { t } = useI18n()
  const { appName } = useSiteConfig()
  useHead({ title: `${t('profile.navSecurity')} | ${appName}` })

  const route = useRoute()
  const { user } = useAuth()
  const returnTo = enrollReturnPath(route.query.next)
  // OTP 앱의 등록·해제 후 다른 카드가 상태를 다시 조회하게 하는 값
  const [changed, setChanged] = useState(0)

  return (
    <>
      <SettingsHeader title={t('profile.navSecurity')} subtitle={t('settings.security.subtitle')} />
      <SettingsPasswordCard />
      <SettingsMfaMethods refreshKey={changed} />
      <SettingsTwoFactor autoEnroll={route.query.enroll === '1' || !!user?.totp_setup_required}
        onChanged={() => setChanged(n => n + 1)}
        onEnrolled={returnTo ? () => { window.location.href = returnTo } : undefined} />
      <SettingsLinkedAccounts />
      <SettingsStepUpInfo refreshKey={changed} />
      <SettingsSessionsTable />
    </>
  )
}
