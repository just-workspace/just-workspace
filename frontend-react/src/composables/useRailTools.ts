/**
 * 레일 '도구' 묶음 — 외부 출처를 새 탭에서 여는 항목들.
 * 순서: 격리 브라우저(사용 가능한 대상 + rbi 출처가 있을 때) → 네트워크 랩(NETLAB_URL 이 https 일 때).
 * 둘 다 키트 UiAppRail 의 external 항목(target=_blank · 오른쪽 external-link · 툴팁 "새 탭에서 열기 · 이름").
 * category "tools" 플러그인과는 레일에서 한 묶음으로 표시한다. 외부 링크는 TOOL_EXTERNAL_ORDER 위치에 추가한다(mergeToolItems).
 * 항목이 없으면 묶음을 생성하지 않는다. 모바일 탭·명령 팔레트(useNav)에는 포함하지 않는다 — 라우터 경로가 아니기 때문.
 */
import { useMemo } from 'react'
import { useI18n } from '~/i18n'
import { useRbiLauncher } from '~/composables/useRbiLauncher'
import { useNetLabUrl } from '~/composables/useNetLab'
import type { UiAppRailGroup, UiAppRailItem } from '~/components/ui/AppRail'

/** 외부 링크의 위치 — 플러그인의 manifest order 와 같은 기준 */
export const TOOL_EXTERNAL_ORDER: Record<string, number> = { rbi: 20, netlab: 30 }

/** 플러그인 항목(order 순으로 정렬됨)과 외부 링크의 병합. order 가 없는 플러그인은 맨 뒤, 같은 order 이면 플러그인이 우선한다 */
export function mergeToolItems<T extends { id: string }>(pluginItems: T[], orderOf: (id: string) => number | null | undefined, externals: T[]): T[] {
  const rows = [
    ...pluginItems.map(it => ({ it, rank: orderOf(it.id) ?? Infinity })),
    ...externals.map(it => ({ it, rank: TOOL_EXTERNAL_ORDER[it.id] ?? Infinity })),
  ]
  return rows.sort((a, b) => (a.rank === b.rank ? 0 : a.rank - b.rank)).map(r => r.it)
}

export function railToolItems(opts: { rbiUrl: string | null; netlabUrl: string | null; rbiLabel: string; netlabLabel: string }): UiAppRailItem[] {
  const out: UiAppRailItem[] = []
  if (opts.rbiUrl) out.push({ id: 'rbi', label: opts.rbiLabel, icon: 'globe', to: opts.rbiUrl, external: true })
  if (opts.netlabUrl) out.push({ id: 'netlab', label: opts.netlabLabel, icon: 'server', to: opts.netlabUrl, external: true })
  return out
}

export function useRailTools(): UiAppRailGroup | null {
  const { t } = useI18n()
  const rbiUrl = useRbiLauncher()
  const netlabUrl = useNetLabUrl()
  return useMemo(() => {
    const items = railToolItems({ rbiUrl, netlabUrl, rbiLabel: t('nav.rbi'), netlabLabel: t('nav.netlab') })
    return items.length ? { key: 'tools', label: t('shell.navGroup.tools'), items } : null
  }, [rbiUrl, netlabUrl, t])
}
