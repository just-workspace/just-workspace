/** 관리 › 로그인·보안 › SSO 앱(/admin/security/apps) — 워크스페이스 계정으로 로그인하는 서비스의 등록부, 서명 키, SAML 설정(AdminSsoPanel). */
import { useI18n } from '~/i18n'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { AdminSsoPanel } from './AdminSsoPanel'

export function AdminSecApps() {
  const { t } = useI18n()
  return (
    <AdminPageShell title={t('shell.adminNav.label.secApps')} subtitle={t('admin.sslPage.appsSubtitle')} width="wide">
      <AdminSsoPanel />
    </AdminPageShell>
  )
}
