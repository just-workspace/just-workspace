/** 여러 항목의 선택 — 선택한 항목은 칩으로 표시한다. */
import { UiChip } from '~/components/ui/Chip'
import { UiSelect } from '~/components/ui/Select'

export interface PickOption { value: string; label: string }
export interface MultiPickProps {
  label: string
  icon: string
  options: PickOption[]
  value: string[]
  onChange: (v: string[]) => void
  /** 목록에 없는 값의 표시(삭제된 그룹 등). 기본은 값 그대로 */
  unknown?: string
}

export function MultiPick({ label, icon, options, value, onChange, unknown }: MultiPickProps) {
  const rest = options.filter(o => !value.includes(o.value))
  return (
    <div className="flex flex-wrap items-center gap-2">
      {value.map(v => <UiChip key={v} label={options.find(o => o.value === v)?.label ?? unknown ?? v} icon={icon} variant="static" removable onRemove={() => onChange(value.filter(x => x !== v))} />)}
      {rest.length > 0 && <UiSelect size="sm" search options={rest} modelValue={null} placeholder={label} aria-label={label} onUpdateModelValue={(v) => { if (v) onChange([...value, String(v)]) }} className="w-52" />}
    </div>
  )
}
