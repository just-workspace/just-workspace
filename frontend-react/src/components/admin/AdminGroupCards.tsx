/** 관리 › 개요의 묶음 카드 — 묶음별 하위 항목의 링크와 확인이 필요한 항목의 배지. 모바일에서는 관리 메뉴의 목록을 겸한다. */
import { useI18n } from '~/i18n'
import { NuxtLink } from '~/components/NuxtLink'
import { useSettingsNav } from '~/composables/useSettingsNav'
import { UiBadge } from '~/components/ui/Badge'
import { UiIcon } from '~/components/ui/Icon'

const GROUP_ICON: Record<string, string> = { people: 'users', auth: 'shield', workspace: 'settings', ai: 'sparkles', infra: 'server', system: 'activity' }

export function AdminGroupCards() {
  const { t } = useI18n()
  const groups = useSettingsNav('admin').groups.filter(g => g.label)
  return (
    <section aria-label={t('shell.adminNav.groupTabs')} className="grid grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-3">
      {groups.map(g => (
        <div key={g.key} className="flex flex-col gap-2 rounded-lg border border-border bg-card px-4 py-3.5">
          <h2 className="flex items-center gap-2 text-[15px] font-semibold text-foreground">
            <UiIcon name={GROUP_ICON[g.key]} className="h-4 w-4 text-muted-foreground" />
            {g.label}
          </h2>
          <ul className="-mx-1.5 flex flex-wrap gap-x-1 gap-y-0.5 text-[13px]">
            {g.items.map(it => (
              <li key={it.to}>
                <NuxtLink to={it.to} className="inline-flex min-h-9 items-center gap-1.5 rounded-sm px-1.5 text-muted-foreground hover:bg-accent/40 hover:text-foreground md:min-h-7">
                  {it.label}
                  {it.meta && <UiBadge tone={it.metaTone === 'warning' ? 'warning' : 'neutral'} tint size={18}>{it.meta}</UiBadge>}
                </NuxtLink>
              </li>
            ))}
          </ul>
        </div>
      ))}
    </section>
  )
}
