/** 서비스 선택 창 — 외부 IdP 추가와 SSO 앱 등록이 공용한다. */
import { useState } from 'react'
import { useI18n } from '~/i18n'
import { UiButton } from '~/components/ui/Button'
import { UiModal } from '~/components/ui/Modal'
import { UiRadioCard } from '~/components/ui/RadioCard'

export interface TemplateCard { id: string; name: string; meta?: string; description?: string; disabled?: boolean }
export interface AdminTemplatePickerProps {
  title: string
  description: string
  cards: TemplateCard[]
  /** 선택한 항목에 따른 버튼의 문구 */
  nextLabel: (id: string | null) => string
  busy?: boolean
  onNext: (id: string) => void
  onClose: () => void
}

export function AdminTemplatePicker({ title, description, cards, nextLabel, busy = false, onNext, onClose }: AdminTemplatePickerProps) {
  const { t } = useI18n()
  const [picked, setPicked] = useState<string | null>(null)
  return (
    <UiModal
      title={title}
      size="680"
      onClose={onClose}
      footer={(
        <>
          <UiButton variant="ghost" size="sm" onClick={onClose}>{t('common.cancel')}</UiButton>
          <UiButton size="sm" disabled={!picked || busy} onClick={() => { if (picked) onNext(picked) }}>{nextLabel(picked)}</UiButton>
        </>
      )}
    >
      <p className="mb-3 text-[13px] leading-relaxed text-muted-foreground [word-break:keep-all]">{description}</p>
      <div role="radiogroup" aria-label={title} className="grid gap-2 sm:grid-cols-2">
        {cards.map(c => <UiRadioCard key={c.id} value={c.id} title={c.name} meta={c.meta} description={c.description} disabled={c.disabled} modelValue={picked} onUpdateModelValue={v => setPicked(String(v))} />)}
      </div>
    </UiModal>
  )
}
