/**
 * 관리 › 로그인·보안(/admin/security/<화면>) — 로그인 정책 · 로그인 방식 · 2단계 인증 · SSO 앱 · SSL 인증서.
 * 이전 주소(/admin/security, ?tab=)는 해당 화면으로 이동시킨다(securityRoutes).
 */
import { useEffect, type ReactElement } from 'react'
import { Navigate } from 'react-router'
import { useI18n } from '~/i18n'
import { useHead } from '~/lib/head'
import { navigateTo, useRoute } from '~/lib/router'
import { useAuth } from '~/composables/useAuth'
import { useSiteConfig } from '~/composables/useSiteConfig'
import { AdminSecApps } from '~/components/admin/security/AdminSecApps'
import { AdminSecMfa } from '~/components/admin/security/AdminSecMfa'
import { AdminSecPolicy } from '~/components/admin/security/AdminSecPolicy'
import { AdminSecSources } from '~/components/admin/security/AdminSecSources'
import { AdminSecSsl } from '~/components/admin/security/AdminSecSsl'
import { securityRedirect, securitySection, type SecuritySection } from '~/components/admin/security/securityRoutes'

const VIEW: Record<SecuritySection, { label: string; Component: () => ReactElement }> = {
  policy: { label: 'secPolicy', Component: AdminSecPolicy },
  sources: { label: 'secSources', Component: AdminSecSources },
  mfa: { label: 'secMfa', Component: AdminSecMfa },
  apps: { label: 'secApps', Component: AdminSecApps },
  ssl: { label: 'secSsl', Component: AdminSecSsl },
}

export default function AdminSecurityPage() {
  const { t } = useI18n()
  const { appName } = useSiteConfig()
  const { user } = useAuth()
  const route = useRoute()
  const section = securitySection(route.path)
  useHead({ title: t('admin.common.headTitle', { page: t(`shell.adminNav.label.${VIEW[section ?? 'policy'].label}`), app: appName }) })
  useEffect(() => { if (user && !user.is_admin) void navigateTo('/') }, [user])

  if (!user?.is_admin) return null
  if (!section) return <Navigate to={securityRedirect(route.path, route.query)!} replace />
  const { Component } = VIEW[section]
  return <Component />
}
