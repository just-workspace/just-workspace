/**
 * 관리 › 로그인·보안 › 2단계 인증(/admin/security/mfa).
 *  ① 로그인할 때 요구하는 수단의 결정 순서(app/auth/mfa.py plan_second_factor)와 관련 설정의 링크
 *  ② Duo — 연결·정책(AdminDuoPanel), 관리 API(AdminDuoAdminPanel), 사용자별 등록 상태(AdminDuoUsersTable)
 */
import { useState } from 'react'
import { useI18n } from '~/i18n'
import { NuxtLink } from '~/components/NuxtLink'
import { AdminPageShell } from '~/components/admin/AdminPageShell'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { AdminDuoAdminPanel } from './AdminDuoAdminPanel'
import { AdminDuoPanel } from './AdminDuoPanel'
import { AdminDuoUsersTable } from './AdminDuoUsersTable'

const ORDER: { key: string; to?: string; link?: string }[] = [
  { key: 'Idp', to: '/admin/security/sources#idp', link: 'secSources' },
  { key: 'Duo' },
  { key: 'Totp', to: '/admin/security/policy', link: 'secPolicy' },
]

export function AdminSecMfa() {
  const { t } = useI18n()
  const [summary, setSummary] = useState<{ total: number; enrolled: number } | null>(null)
  const [refresh, setRefresh] = useState(0)
  return (
    <AdminPageShell title={t('shell.adminNav.label.secMfa')} subtitle={t('admin.sslPage.mfaSubtitle')} width="wide">
      <SettingsCard title={t('admin.sslPage.mfaOrder')} flush>
        <ol>
          {ORDER.map((o, i) => (
            <li key={o.key} className="flex flex-wrap items-center gap-x-3 gap-y-1 border-t border-border px-5 py-2.5 text-[13px]">
              <span aria-hidden="true" className="grid h-5 w-5 shrink-0 place-items-center rounded-full bg-muted font-mono text-[11px] font-semibold text-foreground">{i + 1}</span>
              <span className="min-w-0 flex-1 basis-56 text-foreground [word-break:keep-all]">{t(`admin.sslPage.mfaOrder${o.key}`)}</span>
              {o.to && <NuxtLink to={o.to} className="text-xs font-semibold text-primary hover:underline">{t(`shell.adminNav.label.${o.link}`)}</NuxtLink>}
            </li>
          ))}
        </ol>
      </SettingsCard>
      <AdminDuoPanel summary={summary} />
      <AdminDuoAdminPanel onSaved={() => setRefresh(n => n + 1)} />
      <AdminDuoUsersTable refreshKey={refresh} onSummary={setSummary} />
    </AdminPageShell>
  )
}
