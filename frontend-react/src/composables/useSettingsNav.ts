/**
 * /settings/* (개인) 와 /admin/* (관리) 좌측 내비 정의 + "설정 검색" 검색 색인.
 * 색인은 클라이언트 전용 — 항목 이름·키워드로 필터링하여 해당 페이지로 이동시킨다. 서버 검색 없음.
 *
 * 관리 셸은 groups 를 상단의 묶음 탭(모바일은 칩)으로, 현재 묶음의 items 를 왼쪽 메뉴로 표시한다.
 *
 * React: const { groups, flat, find, labelFor, groupKeyFor } = useSettingsNav('settings' | 'admin')   — groups·flat 은 배열 값
 */
import { useCallback, useEffect, useMemo } from 'react'
import { useStore } from 'zustand'
import { usePlatform } from '~/composables/usePlatform'
import { siteConfigStore, zoneInstalledIn } from '~/composables/useSiteConfig'
import { useAdminOps } from '~/composables/useAdminOps'
import { authStore } from '~/composables/useAuth'
import { useI18n } from '~/i18n'
import { isDesktopShellNow } from '~/composables/useDesktopShell'

export interface SettingsNavItem {
  to: string
  label: string
  /** 보조 텍스트(mono) 또는 경고 배지 */
  meta?: string
  metaTone?: 'plain' | 'warning'
  /** 설정 찾기용 키워드 */
  keywords?: string[]
  /** 모듈 비활성 시 숨김 */
  module?: string
  /** 해당 구역 미설치 시 숨김(활성화/비활성화 대상인 모듈과 별개 — AI 설정처럼 모듈 활성화 전에도 표시되어야 하는 항목) */
  zone?: string
  adminOnly?: boolean
  /** 데스크톱 앱 안에서만 표시한다(설정 › 데스크톱 앱) */
  desktopOnly?: boolean
}
/** label 이 빈 문자열이면 이름 없이 표시한다(관리 › 개요) */
export interface SettingsNavGroup { key: string; label: string; items: SettingsNavItem[] }
export type SettingsNavFlatItem = SettingsNavItem & { group: string }
export type SettingsNavMatch = SettingsNavFlatItem & { matched: string | undefined }

/** withStatus=false 이면 관리 메뉴의 보조 텍스트(운영 요약)를 조회하지 않는다 — 관리 화면 밖에서 항목 목록만 사용하는 경우 */
export function useSettingsNav(scope: 'settings' | 'admin', withStatus = true) {
  const { isModuleEnabled } = usePlatform()
  const zones = useStore(siteConfigStore, s => s.zones)
  const { ops, ensure } = useAdminOps()
  const { t } = useI18n()

  // 관리 내비 보조 텍스트(승인 대기·SSL·서비스) — 관리자인 경우에만 호출한다(비관리자는 불필요한 403 발생). 마운트 시 1회.
  useEffect(() => {
    if (withStatus && scope === 'admin' && authStore.getState().user?.is_admin) ensure()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  const groups = useMemo<SettingsNavGroup[]>(() => {
    // 항목 이름·찾기 키워드는 i18n(<ns>.label.<id> · <ns>.kw.<id>, 키워드는 쉼표 구분)
    const L = (ns: string, id: string) => ({
      label: t(`${ns}.label.${id}`),
      keywords: t(`${ns}.kw.${id}`).split(',').map(s => s.trim()).filter(Boolean),
    })
    // 비활성 모듈·미설치 구역의 항목은 제외한다(항목이 모두 제외된 묶음은 묶음 전체 제외)
    const shown = (i: SettingsNavItem) => (!i.module || isModuleEnabled(i.module)) && (!i.zone || zoneInstalledIn(zones, i.zone))
      && (!i.desktopOnly || isDesktopShellNow())
    const build = (list: SettingsNavGroup[]) => list.map(g => ({ ...g, items: g.items.filter(shown) })).filter(g => g.items.length)
    if (scope === 'settings') {
      return build([
        { key: 'account', label: t('shell.settingsNav.group.account'), items: [
          { to: '/settings/account', ...L('shell.settingsNav', 'account') },
          { to: '/settings/security', ...L('shell.settingsNav', 'security') },
          { to: '/settings/notifications', ...L('shell.settingsNav', 'notifications') },
          { to: '/settings/display', ...L('shell.settingsNav', 'display') },
        ] },
        { key: 'connect', label: t('shell.settingsNav.group.connect'), items: [
          { to: '/settings/apps', ...L('shell.settingsNav', 'apps') },
          { to: '/settings/desktop', ...L('shell.settingsNav', 'desktop'), desktopOnly: true },
        ] },
        { key: 'modules', label: t('shell.settingsNav.group.modules'), items: [
          { to: '/settings/mail', ...L('shell.settingsNav', 'mail'), module: 'mail' },
          { to: '/settings/calendar', ...L('shell.settingsNav', 'calendar'), module: 'calendar' },
          { to: '/settings/chat', ...L('shell.settingsNav', 'chat'), module: 'chat' },
        ] },
        { key: 'ai', label: t('shell.settingsNav.group.ai'), items: [
          { to: '/settings/ai', ...L('shell.settingsNav', 'ai'), zone: 'ai' },
          { to: '/settings/ai/memory', ...L('shell.settingsNav', 'aiMemory'), zone: 'ai' },
          { to: '/settings/ai/mcp', ...L('shell.settingsNav', 'aiMcp'), zone: 'ai' },
        ] },
      ])
    }
    // 보조 텍스트는 운영 요약(useAdminOps)에서 조회하며 확인이 필요한 경우에만 표시한다: 승인 대기 n · SSL D-n(30일 이하) · 서비스 이상 n
    const o = ops
    const warn = (meta: string | null) => (meta ? { meta, metaTone: 'warning' as const } : {})
    const sslDays = o.ssl?.days
    const down = o.services ? o.services.total - o.services.ok : 0
    return build([
      { key: 'top', label: '', items: [
        { to: '/admin/dashboard', ...L('shell.adminNav', 'dashboard') },
      ] },
      { key: 'people', label: t('shell.adminNav.group.people'), items: [
        { to: '/admin/users', ...L('shell.adminNav', 'users'), ...warn(o.pending ? String(o.pending) : null) },
        { to: '/admin/groups', ...L('shell.adminNav', 'groups') },
        { to: '/admin/scim', ...L('shell.adminNav', 'scim') },
      ] },
      // 이전의 보안·SSL 화면 — /admin/security(?tab=) 는 pages/admin/security 가 아래 경로로 이동시킨다
      { key: 'auth', label: t('shell.adminNav.group.auth'), items: [
        { to: '/admin/security/policy', ...L('shell.adminNav', 'secPolicy') },
        { to: '/admin/security/sources', ...L('shell.adminNav', 'secSources') },
        { to: '/admin/security/mfa', ...L('shell.adminNav', 'secMfa') },
        { to: '/admin/security/apps', ...L('shell.adminNav', 'secApps') },
        { to: '/admin/security/ssl', ...L('shell.adminNav', 'secSsl'), ...warn(sslDays == null || sslDays > 30 ? null : sslDays < 0 ? t('shell.adminNav.sslExpired') : `D-${sslDays}`) },
      ] },
      { key: 'workspace', label: t('shell.adminNav.group.workspace'), items: [
        { to: '/admin/settings', ...L('shell.adminNav', 'settings') },
        { to: '/admin/branding', ...L('shell.adminNav', 'branding') },
        { to: '/admin/dashboard-layout', ...L('shell.adminNav', 'dashLayout') },
        { to: '/admin/modules', ...L('shell.adminNav', 'modules') },
      ] },
      { key: 'ai', label: t('shell.adminNav.group.ai'), items: [
        { to: '/admin/ai', ...L('shell.adminNav', 'ai'), zone: 'ai' },
        { to: '/admin/ai-ops', ...L('shell.adminNav', 'aiOps'), zone: 'ai' },
      ] },
      // 격리 브라우저는 사용자 메뉴에 없으며 사용자는 전용 출처(rbi.<도메인>)로 직접 접속한다
      { key: 'infra', label: t('shell.adminNav.group.infra'), items: [
        { to: '/admin/mail', ...L('shell.adminNav', 'mail') },
        { to: '/admin/storage', ...L('shell.adminNav', 'storage') },
        { to: '/admin/rbi', ...L('shell.adminNav', 'rbi'), zone: 'rbi' },
        { to: '/admin/app-build', ...L('shell.adminNav', 'appBuild') },
      ] },
      { key: 'system', label: t('shell.adminNav.group.system'), items: [
        { to: '/admin/system', ...L('shell.adminNav', 'system'), ...warn(down > 0 ? String(down) : null) },
        { to: '/admin/zones', ...L('shell.adminNav', 'zones') },
        { to: '/admin/update', ...L('shell.adminNav', 'update') },
        { to: '/admin/logs', ...L('shell.adminNav', 'logs') },
      ] },
    ])
  }, [scope, t, isModuleEnabled, zones, ops])

  const flat = useMemo<SettingsNavFlatItem[]>(() => groups.flatMap(g => g.items.map(i => ({ ...i, group: g.label }))), [groups])

  /** 설정 찾기: 이름·키워드 부분 일치 */
  const find = useCallback((q: string): SettingsNavMatch[] => {
    const s = q.trim().toLowerCase()
    if (!s) return []
    return flat
      .map(i => {
        const hitLabel = i.label.toLowerCase().includes(s)
        const kw = (i.keywords ?? []).find(k => k.toLowerCase().includes(s))
        return hitLabel || kw ? { ...i, matched: hitLabel ? undefined : kw } : null
      })
      .filter((x): x is SettingsNavMatch => !!x)
  }, [flat])

  // 최장 일치 항목(/settings/ai/mcp 는 "AI 설정" 이 아니라 "AI 연동(MCP)")
  const itemFor = useCallback((path: string) => groups
    .flatMap(g => g.items.map(item => ({ item, group: g.key })))
    .filter(({ item }) => path === item.to || path.startsWith(item.to + '/'))
    .sort((a, b) => b.item.to.length - a.item.to.length)[0] ?? null, [groups])
  const labelFor = useCallback((path: string) => itemFor(path)?.item.label ?? '', [itemFor])
  /** 경로가 속한 묶음의 key. 메뉴에 없는 경로이면 null */
  const groupKeyFor = useCallback((path: string) => itemFor(path)?.group ?? null, [itemFor])

  return { groups, flat, find, itemFor, labelFor, groupKeyFor }
}

/** 묶음 탭·칩의 이름 — 이름이 없는 묶음(관리 › 개요)은 첫 항목의 이름 */
export const groupTabLabel = (g: SettingsNavGroup) => g.label || g.items[0]?.label || ''
