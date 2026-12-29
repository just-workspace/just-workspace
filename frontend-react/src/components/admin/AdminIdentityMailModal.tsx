/**
 * 신원 확인 메일 모달(관리 › 사람·권한 › 사용자 ⋮ › 신원 확인 메일, 승인 대기 사용자 전용).
 * 저장된 양식이 없으면 화면 언어의 기본 문구를 사용한다. 치환 항목({name} 등)은 서버가 발송할 때 바꾼다.
 *   GET  /api/admin/users/{id}/identity-mail   저장된 양식·받는 주소·답장 주소의 기본값·이전 발송
 *   POST /api/admin/users/{id}/identity-mail   {subject, body, reply_to}
 *   PUT  /api/admin/identity-mail/template     {subject, body}
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { UiModal } from '~/components/ui/Modal'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiInput } from '~/components/ui/Input'
import { UiTextarea } from '~/components/ui/Textarea'
import { UiCheckbox } from '~/components/ui/Checkbox'
import { UiButton } from '~/components/ui/Button'

export interface AdminIdentityMailModalProps {
  user: { id: string; username: string; display_name?: string | null }
  onClose?: () => void
}

interface MailState {
  to: string | null
  reply_to: string | null
  template: { subject: string | null; body: string | null }
  last_sent_at: string | null
  sent_count: number
}

const TOKENS = ['name', 'username', 'requested_at', 'site', 'admin'] as const

export function AdminIdentityMailModal({ user, onClose }: AdminIdentityMailModalProps) {
  const { t } = useI18n()
  const [state, setState] = useState<MailState | null>(null)
  const [loadError, setLoadError] = useState('')
  const [subject, setSubject] = useState('')
  const [body, setBody] = useState('')
  const [replyTo, setReplyTo] = useState('')
  const [saveDefault, setSaveDefault] = useState(false)
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const defSubject = t('admin.users.identity.defaultSubject')
  const defBody = t('admin.users.identity.defaultBody')

  async function load() {
    setState(null); setLoadError('')
    try {
      const s = await $fetch<MailState>(`/api/admin/users/${user.id}/identity-mail`)
      setSubject(s.template.subject || defSubject)
      setBody(s.template.body || defBody)
      setReplyTo(s.reply_to || '')
      setState(s)
    } catch (e: any) { setLoadError(e?.data?.detail || t('admin.users.identity.loadError')) }
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void load() }, [])

  async function send() {
    setBusy(true); setError('')
    try {
      const r = await $fetch<{ message: string }>(`/api/admin/users/${user.id}/identity-mail`, {
        method: 'POST', body: { subject, body, reply_to: replyTo.trim() || null },
      })
      addToast('success', r.message)
      if (saveDefault) {
        // 기본 문구와 같으면 저장하지 않는다. 저장하면 화면 언어를 바꾸어도 이 문구가 표시된다
        const own = (v: string, d: string) => (v.trim() === d.trim() ? null : v)
        await $fetch('/api/admin/identity-mail/template', { method: 'PUT', body: { subject: own(subject, defSubject), body: own(body, defBody) } })
          .catch(() => addToast('error', t('admin.users.identity.saveFailed')))
      }
      onClose?.()
    } catch (e: any) {
      const d = e?.data?.detail
      setError(typeof d === 'string' ? d : t('admin.users.identity.sendFailed'))
    } finally { setBusy(false) }
  }

  const canSend = !!state?.to && !!subject.trim() && !!body.trim() && !busy

  return (
    <UiModal
      size="680"
      title={t('admin.users.identity.title', { name: user.display_name || user.username })}
      onClose={onClose}
      persistent={busy}
      footer={(
        <>
          <UiButton variant="outline" size="sm" onClick={() => onClose?.()}>{t('common.cancel')}</UiButton>
          <UiButton size="sm" icon="send" disabled={!canSend} onClick={() => void send()}>{t('admin.users.identity.send')}</UiButton>
        </>
      )}
    >
      {loadError ? (
        <UiErrorTile title={loadError} onRetry={() => void load()} />
      ) : !state ? (
        <UiSkeleton preset="list" rows={4} />
      ) : (
        <div className="space-y-4">
          <dl className="m-0 grid grid-cols-[auto_1fr] gap-x-4 gap-y-1 text-[13px]">
            <dt className="text-muted-foreground">{t('admin.users.identity.to')}</dt>
            <dd className="m-0">{state.to || <span className="text-danger">{t('admin.users.identity.noRecovery')}</span>}</dd>
            {state.sent_count > 0 && state.last_sent_at && (
              <>
                <dt className="text-muted-foreground">{t('admin.users.identity.prev')}</dt>
                <dd className="m-0">{t('admin.users.identity.prevValue', { n: state.sent_count, at: new Date(state.last_sent_at).toLocaleString() })}</dd>
              </>
            )}
          </dl>
          <UiInput label={t('admin.users.identity.replyTo')} hint={t('admin.users.identity.replyToHint')} modelValue={replyTo} onUpdateModelValue={v => setReplyTo(String(v))} type="email" />
          <UiInput label={t('admin.users.identity.subject')} modelValue={subject} onUpdateModelValue={v => setSubject(String(v))} maxLength={200} />
          <UiTextarea label={t('admin.users.identity.body')} modelValue={body} onUpdateModelValue={setBody} rows={12} maxLength={5000} />
          <p className="m-0 text-xs text-muted-foreground">
            {t('admin.users.identity.placeholders')}{' '}
            {TOKENS.map(k => (
              <span key={k} className="mr-3 whitespace-nowrap"><code>{`{${k}}`}</code> {t(`admin.users.identity.tokens.${k}`)}</span>
            ))}
          </p>
          <div className="flex flex-wrap items-center justify-between gap-2">
            <UiCheckbox modelValue={saveDefault} onUpdateModelValue={setSaveDefault} label={t('admin.users.identity.saveDefault')} />
            <UiButton variant="ghost" size="sm" onClick={() => { setSubject(defSubject); setBody(defBody) }}>{t('admin.users.identity.resetDefault')}</UiButton>
          </div>
          {error && <p className="m-0 text-[13px] text-danger" role="alert">{error}</p>}
        </div>
      )}
    </UiModal>
  )
}
