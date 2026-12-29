/**
 * 관리 › 보안 › 2단계 인증(Duo) — 사용자별 등록 상태(Duo 관리 API 를 설정한 경우).
 * 적용 대상과 워크스페이스에서 잠긴 사용자를 표시한다. 행의 작업은 상태에 따라 잠금 해제·활성화·우회 해제·등록 메일이다.
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { confirmBox } from '~/composables/useDialog'
import { UiBadge, type UiBadgeTone } from '~/components/ui/Badge'
import { UiButton } from '~/components/ui/Button'
import { UiChip } from '~/components/ui/Chip'
import { UiEmptyState } from '~/components/ui/EmptyState'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiInput } from '~/components/ui/Input'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { errorDetail, untilClock } from '~/components/auth/mfaMessages'
import { duoUserAction, duoUserBadges, shortTime, type DuoBadge, type DuoUserAction, type DuoUserRow } from './duoTypes'

const API = '/api/admin/auth/duo-admin'
const TONE: Record<DuoBadge, UiBadgeTone> = { enrolled: 'success', unenrolled: 'warning', lockedDuo: 'danger', lockedWs: 'danger', bypass: 'neutral', disabled: 'neutral' }
interface UsersReply { configured: boolean; error: string | null; users: DuoUserRow[] }

export interface AdminDuoUsersTableProps {
  /** 값이 바뀌면 다시 조회한다 */
  refreshKey: number
  /** 적용 대상과 등록 완료 인원(연결 상태 줄에 표시) */
  onSummary: (s: { total: number; enrolled: number } | null) => void
}

export function AdminDuoUsersTable({ refreshKey, onSummary }: AdminDuoUsersTableProps) {
  const { t } = useI18n()
  const [data, setData] = useState<UsersReply | null>(null)
  const [loadError, setLoadError] = useState(false)
  const [q, setQ] = useState('')
  const [onlyUnenrolled, setOnlyUnenrolled] = useState(false)
  const [busy, setBusy] = useState(false)

  async function load() {
    setLoadError(false)
    try {
      const d = await $fetch<UsersReply>(`${API}/users`)
      const scoped = d.users.filter(u => u.in_scope)
      setData(d)
      onSummary(d.configured && !d.error ? { total: scoped.length, enrolled: scoped.filter(u => u.is_enrolled).length } : null)
    } catch { setLoadError(true); onSummary(null) }
  }
  useEffect(() => {
    void load()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [refreshKey])

  if (loadError) return <UiErrorTile placement="card" title={t('admin.duoUsers.loadError')} onRetry={() => void load()} />
  if (!data) return <UiSkeleton preset="table" rows={4} framed />
  if (!data.configured) {
    return (
      <div className="rounded-lg border border-border bg-card">
        <UiEmptyState variant="panel" icon="users" title={t('admin.duoUsers.noApiTitle')} description={t('admin.duoUsers.noApiBody')} />
      </div>
    )
  }

  // 관리 API 를 조회하지 못하면 전원이 미등록으로 보이므로 Duo 의 상태와 작업을 표시하지 않는다
  const failed = !!data.error
  const badges = (u: DuoUserRow) => duoUserBadges(u).filter(b => !failed || b === 'lockedWs')
  const rows = data.users.filter(u => u.in_scope || u.workspace_locked_seconds > 0)
  const missing = failed ? 0 : rows.filter(u => u.in_scope && !u.in_duo).length
  const needle = q.trim().toLowerCase()
  const shown = rows.filter(u => (!onlyUnenrolled || badges(u).includes('unenrolled'))
    && [u.username, u.display_name, u.duo_username].some(x => x.toLowerCase().includes(needle)))

  async function run(fn: () => Promise<string>, failedText: string) {
    setBusy(true)
    try { addToast('success', await fn()); await load() }
    catch (e) { addToast('error', errorDetail(e) || failedText) }
    finally { setBusy(false) }
  }

  const ACTION: Record<NonNullable<DuoUserAction>, string> = {
    unlockWs: t('admin.duoUsers.unlock'), unlockDuo: t('admin.duoUsers.unlock'), reenable: t('admin.duoUsers.reenable'),
    bypassOff: t('admin.duoUsers.bypassOff'), enroll: t('admin.duoUsers.enroll'),
  }

  async function act(u: DuoUserRow, action: NonNullable<DuoUserAction>) {
    const name = u.display_name
    if (action === 'enroll') {
      await run(async () => {
        const r = await $fetch<{ sent_to: string }>(`${API}/users/${u.user_id}/enroll`, { method: 'POST' })
        return t('admin.duoUsers.enrollSent', { to: r.sent_to })
      }, t('admin.duoUsers.enrollFailed'))
      return
    }
    const [title, body] = {
      unlockWs: [t('admin.duoUsers.unlockTitle', { name }), t('admin.duoUsers.unlockWsBody', { at: untilClock(u.workspace_locked_seconds) })],
      unlockDuo: [t('admin.duoUsers.unlockTitle', { name }), t('admin.duoUsers.unlockDuoBody')],
      reenable: [t('admin.duoUsers.reenableTitle', { name }), t('admin.duoUsers.reenableBody')],
      bypassOff: [t('admin.duoUsers.bypassTitle', { name }), t('admin.duoUsers.bypassBody')],
    }[action]
    if (!await confirmBox(body, { title, confirmLabel: ACTION[action] })) return
    await run(async () => {
      await $fetch(`${API}/users/${u.user_id}/unlock`, { method: 'POST', body: { kind: action === 'unlockWs' ? 'workspace' : 'duo' } })
      return t('admin.duoUsers.unlocked', { name })
    }, t('admin.duoUsers.unlockFailed'))
  }

  async function enrollAll() {
    if (!await confirmBox(t('admin.duoUsers.enrollAllBody', { n: missing }), { title: t('admin.duoUsers.enrollAllTitle'), confirmLabel: t('admin.duoUsers.enroll') })) return
    await run(async () => {
      const { sent, failed: n } = await $fetch<{ sent: number; failed: number }>(`${API}/enroll-unregistered`, { method: 'POST' })
      return t('admin.duoUsers.enrollAllDone', { sent, failed: n })
    }, t('admin.duoUsers.enrollFailed'))
  }

  const th = 'px-3 py-2 font-semibold first:pl-5 last:pr-5'
  const td = 'px-3 py-2.5 first:pl-5 last:pr-5'
  return (
    <section aria-label={t('admin.duoUsers.title')} className="rounded-lg border border-border bg-card">
      <div className="flex flex-wrap items-center gap-2 px-5 py-3">
        <h3 className="mr-auto text-[13px] font-semibold text-foreground">{t('admin.duoUsers.title')}</h3>
        <UiInput aria-label={t('admin.duoUsers.searchPh')} placeholder={t('admin.duoUsers.searchPh')} icon="search" modelValue={q} onUpdateModelValue={setQ} className="w-full sm:w-48" />
        <UiChip label={t('admin.duoUsers.onlyUnenrolled')} modelValue={onlyUnenrolled} onUpdateModelValue={setOnlyUnenrolled} />
        <UiButton variant="outline" size="sm" icon="mail" disabled={busy || !missing} onClick={() => void enrollAll()}>{t('admin.duoUsers.enrollAll')}</UiButton>
      </div>
      {failed && <p role="alert" className="px-5 pb-2 text-xs text-danger">{data.error}</p>}
      {shown.length === 0 ? (
        <UiEmptyState variant="inline" inset title={t('admin.duoUsers.none')} className="border-t border-border" />
      ) : (
        <div className="overflow-x-auto border-t border-border">
          <table className="w-full min-w-[640px] text-left text-[13px]">
            <thead>
              <tr className="text-xs text-muted-foreground">
                <th scope="col" className={th}>{t('admin.duoUsers.colUser')}</th>
                <th scope="col" className={th}>{t('admin.duoUsers.colStatus')}</th>
                <th scope="col" className={th}>{t('admin.duoUsers.colDevices')}</th>
                <th scope="col" className={th}>{t('admin.duoUsers.colLast')}</th>
                <td className={th} />
              </tr>
            </thead>
            <tbody>
              {shown.map((u) => {
                const action = failed && !u.workspace_locked_seconds ? null : duoUserAction(u)
                return (
                  <tr key={u.user_id} className="border-t border-border">
                    <td className={td}><span className="font-semibold text-foreground">{u.display_name}</span> <span className="text-xs text-muted-foreground">{u.duo_username}</span></td>
                    <td className={td}><span className="flex flex-wrap gap-1">{badges(u).map(b => <UiBadge key={b} tone={TONE[b]} tint size={18}>{t(`admin.duoUsers.${b}`)}</UiBadge>)}</span></td>
                    <td className={`${td} text-muted-foreground`}>{u.devices ?? '—'}</td>
                    <td className={`${td} font-mono text-xs text-muted-foreground`}>{shortTime(u.last_login)}</td>
                    <td className={`${td} text-right`}>{action && <UiButton variant="ghost" size="xs" disabled={busy} onClick={() => void act(u, action)}>{ACTION[action]}</UiButton>}</td>
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </section>
  )
}
