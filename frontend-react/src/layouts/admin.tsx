/**
 * 관리 셸: 기본 셸 안의 묶음 전환(AdminGroupBar)과 본문.
 *  · 데스크톱 — 상단바 아래의 묶음 탭 줄과 설정 검색, 왼쪽 메뉴 220(현재 묶음의 항목만). 항목이 하나인 묶음(개요)은 왼쪽 메뉴가 없다.
 *  · 모바일 — 묶음 칩과 하위 항목 선택 상자. 제목은 공용 상단바가 표시한다.
 * 표·분석 페이지는 전체 폭 사용, 설정 폼은 720 — 폭은 각 페이지가 결정한다.
 *
 * 라우터에서 DefaultLayout 의 자식(pathless)으로 연결된다 → 내부만 렌더링한다.
 * 규약: children 이 있으면 children 을, 없으면 <Outlet/> 을 렌더링한다.
 */
import type { ReactNode } from 'react'
import { Outlet } from 'react-router'
import { useI18n } from '~/i18n'
import { useRoute } from '~/lib/router'
import { useAuth } from '~/composables/useAuth'
import { useSettingsNav } from '~/composables/useSettingsNav'
import { useBreadcrumb } from '~/composables/useBreadcrumb'
import { LayoutSettingsNav } from '~/components/layout/SettingsNav'
import { AdminGroupChips, AdminGroupTabs } from '~/components/layout/AdminGroupBar'
import { AdminBreakGlassBanner } from '~/components/admin/security/AdminBreakGlassBanner'
import { UiErrorTile } from '~/components/ui/ErrorTile'

export function AdminLayout({ children }: { children?: ReactNode }) {
  const { t } = useI18n()
  const route = useRoute()
  const { user } = useAuth()
  const { groups, labelFor, groupKeyFor } = useSettingsNav('admin')
  const group = groups.find(g => g.key === groupKeyFor(route.path))
  useBreadcrumb(labelFor(route.path))

  if (!user?.is_admin) {
    return <UiErrorTile placement="page" title={t('error.adminRequired')} noRetry secondaryLabel={t('shell.toHome')} secondaryTo="/" />
  }

  return (
    <div className="flex h-full min-h-0 flex-col">
      <AdminGroupTabs className="hidden md:flex" />
      <AdminGroupChips className="md:hidden" />
      <div className="flex min-h-0 flex-1">
        {group && group.items.length > 1 && <LayoutSettingsNav scope="admin" groupKey={group.key} className="hidden md:flex" />}
        <main className="min-h-0 min-w-0 flex-1 overflow-y-auto">
          <AdminBreakGlassBanner />
          {children ?? <Outlet />}
        </main>
      </div>
    </div>
  )
}

export default AdminLayout
