/** 비밀값 입력란. 저장된 값은 다시 표시하지 않으며, [변경]을 눌러 새 값을 입력한다. 비워 두면 변경하지 않는다. */
import { useState } from 'react'
import { useI18n } from '~/i18n'
import { UiButton } from '~/components/ui/Button'
import { UiIcon } from '~/components/ui/Icon'
import { UiPasswordInput } from '~/components/ui/PasswordInput'

export interface AdminSecretFieldProps {
  label: string
  /** 서버에 저장되어 있는지 여부 */
  saved: boolean
  value: string
  onChange: (v: string) => void
}

export function AdminSecretField({ label, saved, value, onChange }: AdminSecretFieldProps) {
  const { t } = useI18n()
  const [editing, setEditing] = useState(false)
  if (!saved || editing || value) {
    return (
      <UiPasswordInput
        label={label}
        modelValue={value}
        onUpdateModelValue={onChange}
        autocomplete="new-password"
        placeholder={saved ? t('admin.secret.keep') : ''}
        hint={t('admin.secret.hint')}
        autofocus={editing}
      />
    )
  }
  return (
    <div>
      <span className="mb-1.5 block text-xs font-semibold text-muted-foreground">{label}</span>
      <div className="flex h-10 items-center gap-2 rounded-md border border-border bg-muted/40 px-3 text-[13px]">
        <UiIcon name="lock" className="h-3.5 w-3.5 shrink-0 text-muted-foreground" />
        <span className="flex-1 text-muted-foreground">{t('admin.secret.saved')}</span>
        <UiButton type="button" variant="ghost" size="xs" onClick={() => setEditing(true)}>{t('admin.secret.change')}</UiButton>
      </div>
    </div>
  )
}
