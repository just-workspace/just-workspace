/**
 * 관리 › 로그인·보안 › 로그인 방식(/admin/security/sources).
 *  ① 방식의 순서와 사용 여부, LDAP 연결 = AdminLoginMethods(이전의 관리 › 일반)
 *  ② 외부 IdP = AdminIdpPanel. 시험 로그인은 ?idp_test= 로 복귀한다.
 */
import { useI18n } from '~/i18n'
import { navigateTo, useRoute } from '~/lib/router'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { AdminLoginMethods } from '~/components/admin/AdminLoginMethods'
import { AdminIdpPanel } from './AdminIdpPanel'

export function AdminSecSources() {
  const { t } = useI18n()
  const { path, query } = useRoute()
  return (
    <AdminPageShell title={t('shell.adminNav.label.secSources')} subtitle={t('admin.sslPage.sourcesSubtitle')} width="form">
      <AdminLoginMethods />
      <div id="idp" className="flex scroll-mt-4 flex-col gap-3.5">
        <AdminIdpPanel testHandle={typeof query.idp_test === 'string' ? query.idp_test : ''} onTestSeen={() => void navigateTo(path, { replace: true })} />
      </div>
    </AdminPageShell>
  )
}
