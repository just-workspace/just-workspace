/**
 * 관리 콘솔의 묶음 전환.
 *  · 데스크톱(md 이상): 상단바 아래의 묶음 탭 줄과 오른쪽 끝의 설정 검색(전체 묶음 대상, 결과에 묶음 이름 표시).
 *  · 모바일: 가로로 스크롤하는 묶음 칩과 하위 항목 선택 상자(바텀시트). 항목이 하나인 묶음은 선택 상자를 표시하지 않는다.
 * 묶음을 선택하면 첫 항목으로 이동한다. 묶음과 항목은 useSettingsNav('admin') 이 정의한다.
 */
import { useEffect, useRef, useState, type KeyboardEvent } from 'react'
import { cn } from '~/lib/utils'
import { useI18n } from '~/i18n'
import { navigateTo, useRoute } from '~/lib/router'
import { NuxtLink } from '~/components/NuxtLink'
import { groupTabLabel, useSettingsNav, type SettingsNavGroup } from '~/composables/useSettingsNav'
import { UiTabs } from '~/components/ui/Tabs'
import { UiIcon } from '~/components/ui/Icon'
import { UiBadge } from '~/components/ui/Badge'
import { UiActionSheet } from '~/components/ui/ActionSheet'
import { UiEmptyState } from '~/components/ui/EmptyState'

const openGroup = (g: SettingsNavGroup | undefined) => { if (g?.items[0]) void navigateTo(g.items[0].to) }

/** 묶음 탭 줄(데스크톱) */
export function AdminGroupTabs({ className }: { className?: string }) {
  const { t } = useI18n()
  const { groups, groupKeyFor } = useSettingsNav('admin')
  const path = useRoute().path
  return (
    <div className={cn('shrink-0 items-center gap-3 border-b border-border px-6', className)}>
      <UiTabs
        ariaLabel={t('shell.adminNav.groupTabs')}
        flush
        className="min-w-0 flex-1 border-b-0"
        modelValue={groupKeyFor(path)}
        onUpdateModelValue={k => openGroup(groups.find(g => g.key === k))}
        items={groups.map(g => ({ key: g.key, label: groupTabLabel(g) }))}
      />
      {/* 탭 줄은 가로로 스크롤되어 넘친 내용이 잘리므로, 결과 목록을 펼치는 검색은 그 밖에 둔다 */}
      <AdminSettingsFind />
    </div>
  )
}

const optionId = (i: number) => `admin-find-${i}`

/** 설정 검색 — 전체 묶음의 항목 이름과 키워드 */
function AdminSettingsFind() {
  const { t } = useI18n()
  const { find } = useSettingsNav('admin')
  const [q, setQ] = useState('')
  const [active, setActive] = useState(0)
  const box = useRef<HTMLDivElement | null>(null)
  const results = find(q)

  useEffect(() => { setActive(0) }, [q])
  useEffect(() => {
    if (!q) return
    const onDown = (e: MouseEvent) => { if (!box.current?.contains(e.target as Node)) setQ('') }
    document.addEventListener('mousedown', onDown)
    return () => document.removeEventListener('mousedown', onDown)
  }, [q])

  function onKey(e: KeyboardEvent<HTMLInputElement>) {
    // 한글 조합 중의 Enter 는 글자를 확정하는 입력이다
    if (e.nativeEvent.isComposing) return
    if (e.key === 'Escape') { setQ(''); return }
    if (!results.length) return
    const step = e.key === 'ArrowDown' ? 1 : e.key === 'ArrowUp' ? -1 : 0
    if (step) {
      e.preventDefault()
      const next = (active + step + results.length) % results.length
      setActive(next)
      document.getElementById(optionId(next))?.scrollIntoView({ block: 'nearest' })
    } else if (e.key === 'Enter') { e.preventDefault(); setQ(''); void navigateTo((results[active] ?? results[0]).to) }
  }

  return (
    <div ref={box} className="relative shrink-0">
      <UiIcon name="search" className="pointer-events-none absolute left-2 top-1/2 h-[13px] w-[13px] -translate-y-1/2 text-muted-foreground" />
      <input
        value={q}
        onChange={e => setQ(e.target.value)}
        onKeyDown={onKey}
        type="search"
        role="combobox"
        aria-expanded={!!q.trim()}
        aria-controls="admin-find-results"
        aria-activedescendant={q.trim() && results.length ? optionId(active) : undefined}
        placeholder={t('shell.settingsNav.find')}
        aria-label={t('shell.settingsNav.find')}
        autoComplete="off"
        className="h-7 w-[180px] rounded-md border border-input bg-card pl-7 pr-2 text-xs text-foreground outline-hidden placeholder:text-muted-foreground focus:border-ring focus:ring-2 focus:ring-ring/35"
      />
      {q.trim() && (
        <div id="admin-find-results" role="listbox" aria-label={t('shell.settingsNav.results')} className="absolute right-0 top-[calc(100%+6px)] z-dropdown max-h-[60vh] w-[340px] overflow-y-auto rounded-lg border border-border bg-popover p-1.5 shadow-lg">
          {!results.length && <UiEmptyState variant="inline" title={t('shell.settingsNav.noMatch')} />}
          {results.map((r, i) => (
            <NuxtLink
              key={r.to}
              id={optionId(i)}
              to={r.to}
              role="option"
              tabIndex={-1}
              aria-selected={i === active}
              className={cn('flex h-9 items-center gap-2 rounded-sm px-2.5 text-[13px]', i === active ? 'bg-primary/[0.13]' : 'hover:bg-accent/40')}
              onMouseEnter={() => setActive(i)}
              onClick={() => setQ('')}
            >
              <span className="min-w-0 flex-1 truncate text-foreground">{r.label}{r.matched && <span className="text-xs text-muted-foreground"> · {r.matched}</span>}</span>
              {r.group && <span className="shrink-0 text-[11px] text-muted-foreground">{r.group}</span>}
            </NuxtLink>
          ))}
        </div>
      )}
    </div>
  )
}

/** 묶음 칩과 하위 항목 선택 상자(모바일) */
export function AdminGroupChips({ className }: { className?: string }) {
  const { t } = useI18n()
  const { groups, itemFor } = useSettingsNav('admin')
  const current = itemFor(useRoute().path)
  const group = groups.find(g => g.key === current?.group)
  const [sheet, setSheet] = useState(false)
  const row = useRef<HTMLDivElement | null>(null)

  // 현재 묶음의 칩이 보이도록 스크롤한다
  useEffect(() => {
    row.current?.querySelector('[aria-selected="true"]')?.scrollIntoView({ block: 'nearest', inline: 'center' })
  }, [current?.group])

  return (
    <div className={cn('shrink-0 border-b border-border bg-background', className)}>
      <div ref={row} role="tablist" aria-label={t('shell.adminNav.groupTabs')} className="flex gap-1.5 overflow-x-auto px-4 py-2.5 scrollbar-none">
        {groups.map((g) => {
          const on = g === group
          return (
            <button
              key={g.key}
              type="button"
              role="tab"
              aria-selected={on}
              className={cn(
                'flex h-9 shrink-0 items-center rounded-full border px-3.5 text-[13.5px] transition-colors',
                on ? 'border-primary/50 bg-primary/[0.13] font-semibold text-foreground' : 'border-border text-muted-foreground',
              )}
              onClick={() => openGroup(g)}
            >
              {groupTabLabel(g)}
              {!on && g.items.some(i => i.metaTone === 'warning') && <span role="img" aria-label={t('shell.adminNav.groupAttention')} className="ml-1.5 h-1.5 w-1.5 rounded-full bg-warning" />}
            </button>
          )
        })}
      </div>
      {group && current && group.items.length > 1 && (
        <div className="px-4 pb-2.5">
          <button
            type="button"
            aria-haspopup="dialog"
            aria-expanded={sheet}
            className="flex h-11 w-full items-center gap-2 rounded-md border border-input bg-card px-3.5 text-left text-[15px] text-foreground"
            onClick={() => setSheet(true)}
          >
            <span className="min-w-0 flex-1 truncate">{current.item.label}</span>
            {current.item.meta && <UiBadge tone={current.item.metaTone === 'warning' ? 'warning' : 'neutral'} tint size={18}>{current.item.meta}</UiBadge>}
            <UiIcon name="chevron-down" className="h-4 w-4 text-muted-foreground" />
          </button>
        </div>
      )}
      {sheet && group && (
        <UiActionSheet
          label={groupTabLabel(group)}
          title={groupTabLabel(group)}
          items={group.items.map(i => ({ key: i.to, label: i.label, radio: true, checked: i.to === current?.item.to, badge: i.meta }))}
          onClose={() => setSheet(false)}
          onSelect={(to) => { setSheet(false); void navigateTo(to) }}
        />
      )}
    </div>
  )
}
