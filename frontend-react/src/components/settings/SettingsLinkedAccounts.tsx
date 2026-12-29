/** 설정 › 보안 — 연결된 외부 계정(외부 IdP). 사용 중인 IdP 도 연결된 계정도 없으면 표시하지 않는다. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { hardNav } from '~/lib/hardNav'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiButton } from '~/components/ui/Button'
import { UiIcon } from '~/components/ui/Icon'
import { errorDetail, idpErrorMessage } from '~/components/auth/mfaMessages'

export interface IdpLink { provider_id: string; name: string; email: string | null; linked_at: string | null; enabled: boolean; can_unlink: boolean }
interface Links { links: IdpLink[]; available: { id: string; name: string }[] }
const API = '/api/auth/idp/links'

export function SettingsLinkedAccounts() {
  const { t } = useI18n()
  const [data, setData] = useState<Links | null>(null)
  const [busy, setBusy] = useState(false)
  const load = () => $fetch<Links>(API).then(setData).catch(() => {})

  useEffect(() => {
    void load()
    // IdP 에서 돌아온 결과를 한 번 표시하고 주소에서 삭제한다
    const sp = new URLSearchParams(window.location.search)
    const linked = sp.get('idp_linked'), error = sp.get('idp_error')
    if (!linked && !error) return
    if (error) { const m = idpErrorMessage(t, error); addToast('error', [m.title, m.body].filter(Boolean).join('. ')) }
    else addToast('success', t('settings.idp.linked'))
    sp.delete('idp_linked'); sp.delete('idp_error')
    window.history.replaceState(window.history.state, '', window.location.pathname + (sp.size ? `?${sp}` : ''))
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  async function link(id: string) {
    setBusy(true)
    try { hardNav.go((await $fetch<{ auth_url: string }>(`${API}/${id}`, { method: 'POST', body: { return_to: '/settings/security' } })).auth_url) }
    catch (e) { setBusy(false); addToast('error', errorDetail(e) || t('settings.idp.linkFailed')) }
  }
  async function unlink(l: IdpLink) {
    if (!await confirmBox(t('settings.idp.unlinkBody', { name: l.name }), { title: t('settings.idp.unlinkTitle'), confirmLabel: t('settings.idp.unlink'), danger: true })) return
    try { await $fetch(`${API}/${l.provider_id}`, { method: 'DELETE' }); await load() }
    catch (e) { addToast('error', errorDetail(e) || t('settings.idp.unlinkFailed')) }
  }

  if (!data?.links?.length && !data?.available?.length) return null
  return (
    <SettingsCard title={t('settings.idp.title')} description={t('settings.idp.desc')} flush>
      {data.links.map(l => (
        <div key={l.provider_id} className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
          <UiIcon name="link" className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1">
            <b className="block truncate font-semibold text-foreground">{l.name}</b>
            <span className="block truncate text-xs text-muted-foreground">{[l.email, !l.enabled && t('settings.idp.off'), !l.can_unlink && t('settings.idp.locked')].filter(Boolean).join(' · ')}</span>
          </span>
          {l.can_unlink && <UiButton variant="ghost" size="xs" onClick={() => void unlink(l)}>{t('settings.idp.unlink')}</UiButton>}
        </div>
      ))}
      {data.available.map(p => (
        <div key={p.id} className="flex min-h-[52px] items-center gap-3 border-t border-border px-5 py-2 text-[13px]">
          <UiIcon name="link" className="h-4 w-4 shrink-0 text-muted-foreground" />
          <span className="min-w-0 flex-1"><b className="block truncate font-semibold text-foreground">{p.name}</b><span className="block text-xs text-muted-foreground">{t('settings.idp.none')}</span></span>
          <UiButton variant="outline" size="xs" disabled={busy} onClick={() => void link(p.id)}>{t('settings.idp.link')}</UiButton>
        </div>
      ))}
    </SettingsCard>
  )
}
