/** 관리 › 사람·권한 › 사용자 › 외부 계정 연결 — 사용자가 직접 해제할 수 없는 연결을 관리자가 해제한다. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { UiButton } from '~/components/ui/Button'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiModal } from '~/components/ui/Modal'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { errorDetail } from '~/components/auth/mfaMessages'
import { ymd } from './security/ssoTypes'

interface Link { provider_id: string; name: string; email: string | null; last_login_at: string | null }

export function AdminUserIdpModal({ user, onClose }: { user: { id: string; username: string; display_name?: string | null }; onClose: () => void }) {
  const { t } = useI18n()
  const [links, setLinks] = useState<Link[] | null>(null)
  const [error, setError] = useState(false)
  const url = `/api/admin/users/${user.id}/idp-links`

  async function load() {
    setError(false)
    try { setLinks((await $fetch<{ links: Link[] }>(url)).links) } catch { setError(true) }
  }
  useEffect(() => {
    void load()
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])
  async function unlink(l: Link) {
    if (!await confirmBox(t('admin.users.idp.unlinkBody', { name: l.name }), { title: t('settings.idp.unlinkTitle'), confirmLabel: t('settings.idp.unlink'), danger: true })) return
    try { await $fetch(`${url}/${l.provider_id}`, { method: 'DELETE' }); await load() }
    catch (e) { addToast('error', errorDetail(e) || t('settings.idp.unlinkFailed')) }
  }

  return (
    <UiModal title={t('admin.users.idp.title', { name: user.display_name || user.username })} size="480" onClose={onClose} footer={<UiButton variant="outline" size="sm" onClick={onClose}>{t('common.close')}</UiButton>}>
      {error ? <UiErrorTile placement="panel" title={t('admin.users.idp.loadError')} onRetry={() => void load()} />
        : !links ? <UiSkeleton preset="list" rows={1} />
          : !links.length ? <p className="text-[13px] text-muted-foreground">{t('admin.users.idp.none')}</p>
            : links.map(l => (
              <div key={l.provider_id} className="flex min-h-[48px] items-center gap-3 text-[13px]">
                <span className="min-w-0 flex-1">
                  <b className="block truncate font-semibold text-foreground">{l.name}</b>
                  <span className="block truncate text-xs text-muted-foreground">{[l.email, t('admin.sso.lastLogin', { date: ymd(l.last_login_at) })].filter(Boolean).join(' · ')}</span>
                </span>
                <UiButton variant="outline" size="xs" onClick={() => void unlink(l)}>{t('settings.idp.unlink')}</UiButton>
              </div>
            ))}
    </UiModal>
  )
}
