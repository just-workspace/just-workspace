/**
 * 사용자 삭제 모달(관리 › 사람·권한 › 사용자 ⋮ › 삭제).
 * 시안에 해당 화면이 없어 파괴적 확인 + 기존 폼 규격으로 구성.
 * 1) GET /api/admin/users/{id}/delete-impact — 차단 사유(본인·마지막 관리자) · 이전이 필요한 공동 콘텐츠 · 삭제될 개인 데이터 · 잔존 파일
 * 2) 공동 콘텐츠가 있으면 인수자(transfer_to, 활성 사용자) 선택 필수
 * 3) 개인 파일이 있으면 "인계받을 사용자에게 옮기기"(transfer_files)를 선택할 수 있다 — 선택하면 인수자 필수.
 *    다른 사용자와 공유한 파일이 있으면 기본으로 선택한다(폴더만 남기면 공유와 채널 연결 폴더가 끊긴다)
 * 4) 인수자를 지정하면 함께 이전되는 항목(transfer_optional)을 표시하고 "삭제" 건수에서 제외한다(heir_saves)
 * 5) 사용자명을 정확히 입력해야 [삭제] 가 활성화된다 → DELETE /api/admin/users/{id}?confirm=&transfer_to=&transfer_files=
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { UiModal } from '~/components/ui/Modal'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSelect } from '~/components/ui/Select'
import { UiInput } from '~/components/ui/Input'
import { UiButton } from '~/components/ui/Button'
import { UiCheckbox } from '~/components/ui/Checkbox'

export interface AdminUserDeleteModalProps {
  /** 삭제 대상 사용자 */
  user: { id: string; username: string; display_name?: string | null }
  /** 닫기(취소) */
  onClose?: () => void
  /** 삭제 완료 시 호출 */
  onDeleted?: () => void
}

interface Impact {
  user: { id: string; username: string; status: string; is_admin: boolean }
  transfer_required: Record<string, number>
  /** 인수자를 지정하면 함께 이전되는 항목. 지정하지 않으면 삭제된다 */
  transfer_optional?: Record<string, number>
  /** 인수자를 지정하면 deleted 에서 제외되는 건수 */
  heir_saves?: Record<string, number>
  nullified: Record<string, number>
  deleted: Record<string, number>
  /** 옮길 수 있는 개인 파일 — 최상위 항목 수·이름 일부, 옮기지 않고 남는 항목 */
  files?: { entries: number; names?: string[]; kept?: string[] }
  kept_outside_db: { files_dir: string | null; mail_account: string | null }
  blocked: string | null
}

// 공동 콘텐츠 표 이름(table.column → i18n)
const TRANSFER_LABEL: Record<string, string> = {
  'channels.created_by': 'admin.users.delete.what.channels',
  'wiki_spaces.owner_id': 'admin.users.delete.what.wikiSpaces',
  'wiki_pages.author_id': 'admin.users.delete.what.wikiPages',
  'wiki_page_versions.author_id': 'admin.users.delete.what.wikiVersions',
  'posts.author_id': 'admin.users.delete.what.posts',
  'post_comments.author_id': 'admin.users.delete.what.comments',
  'meetings.host_user_id': 'admin.users.delete.what.meetings',
  'calendars.shared': 'admin.users.delete.what.sharedCalendars',
  'calendar_events.shared': 'admin.users.delete.what.sharedEvents',
  'ai_projects.shared': 'admin.users.delete.what.aiProjects',
}
// 인수자를 지정하면 함께 이전되는 항목(transfer_optional 키 → i18n)
const OPTIONAL_LABEL: Record<string, string> = {
  'meetings.host_user_id': 'admin.users.delete.optional.meetings',
  'calendars.shared': 'admin.users.delete.optional.sharedCalendars',
  'calendar_events.shared': 'admin.users.delete.optional.sharedEvents',
}
const sum = (o?: Record<string, number>) => Object.values(o || {}).reduce((a, b) => a + b, 0)

export function AdminUserDeleteModal({ user, onClose, onDeleted }: AdminUserDeleteModalProps) {
  const { t } = useI18n()

  const [impact, setImpact] = useState<Impact | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [heirs, setHeirs] = useState<{ value: string; label: string }[]>([])
  const [transferTo, setTransferTo] = useState<string | null>(null)
  const [transferFiles, setTransferFiles] = useState(false)
  const [confirmText, setConfirmText] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')

  const name = user.display_name || user.username

  const transferRows = Object.entries(impact?.transfer_required || {}).map(([k, n]) => ({ k, n, label: TRANSFER_LABEL[k] ? t(TRANSFER_LABEL[k]) : k }))
  const optionalRows = Object.entries(impact?.transfer_optional || {}).map(([k, n]) => ({ k, n, label: OPTIONAL_LABEL[k] ? t(OPTIONAL_LABEL[k]) : k }))
  const fileEntries = impact?.files?.entries ?? 0
  const fileNames = impact?.files?.names ?? []
  const keptNames = impact?.files?.kept ?? []
  const needsHeir = transferRows.length > 0 || transferFiles
  const showHeir = needsHeir || optionalRows.length > 0
  const filesMoved = transferFiles && !!transferTo
  const deletedCount = Math.max(0, sum(impact?.deleted) - (transferTo ? sum(impact?.heir_saves) : 0))
  const nullifiedCount = sum(impact?.nullified)
  const canDelete = !!impact && !impact.blocked && confirmText.trim() === user.username
    && (!needsHeir || !!transferTo) && !busy

  async function loadHeirs() {
    try {
      const r = await $fetch<{ users: { id: string; username: string; display_name: string | null }[] }>('/api/admin/users', {
        params: { status: 'active', sort: 'display_name', page: 1, size: 200 },
      })
      setHeirs(r.users.filter(u => u.id !== user.id).map(u => ({ value: u.id, label: u.display_name ? `${u.display_name} (${u.username})` : u.username })))
    } catch { setHeirs([]) }
  }
  async function load() {
    setLoading(true); setLoadError('')
    try {
      const imp = await $fetch<Impact>(`/api/admin/users/${user.id}/delete-impact`)
      setImpact(imp)
      const entries = imp.files?.entries ?? 0
      if (entries > 0 && (imp.deleted?.['file_shares.owner_id'] ?? 0) > 0) setTransferFiles(true)
      if ((sum(imp.transfer_required) > 0 || sum(imp.transfer_optional) > 0 || entries > 0) && !heirs.length) await loadHeirs()
    } catch (e: any) {
      setLoadError(e?.data?.detail || t('admin.users.delete.loadError'))
    } finally { setLoading(false) }
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void load() }, [])

  async function submit() {
    if (!canDelete) return
    setBusy(true); setError('')
    try {
      const params: Record<string, string> = { confirm: user.username }
      if (transferTo) params.transfer_to = transferTo
      if (filesMoved) params.transfer_files = 'true'
      await $fetch(`/api/admin/users/${user.id}`, { method: 'DELETE', params })
      addToast('success', t('admin.users.delete.done', { name }))
      onDeleted?.()
    } catch (e: any) {
      const d = e?.data?.detail
      if (e?.statusCode === 409 && d && typeof d === 'object' && d.transfer_required) {
        // 그사이 공동 콘텐츠가 생성됨 — 표를 갱신하여 표시하고 인수자를 선택하도록 한다
        setImpact(cur => (cur ? { ...cur, transfer_required: d.transfer_required } : cur))
        if (!heirs.length) await loadHeirs()
        setError(d.message || t('admin.users.delete.needHeir'))
      } else {
        setError(typeof d === 'string' ? d : (d?.message || t('admin.users.delete.failed')))
      }
    } finally { setBusy(false) }
  }

  const footer = (
    <>
      <UiButton variant="outline" size="sm" onClick={() => onClose?.()}>{t('common.cancel')}</UiButton>
      {impact && !impact.blocked && (
        <UiButton variant="danger" size="sm" disabled={!canDelete} onClick={submit}>{busy ? t('common.processing') : t('admin.users.delete.confirm')}</UiButton>
      )}
    </>
  )

  return (
    <UiModal title={t('admin.users.delete.title', { name })} size="480" danger persistent onClose={() => onClose?.()} footer={footer}>
      {loading
        ? <UiSkeleton preset="list" rows={3} />
        : loadError
          ? <UiErrorTile placement="panel" title={loadError} onRetry={load} />
          : impact
            ? (
              <div className="flex flex-col gap-4 text-[13px]">
                {impact.blocked
                  ? <UiErrorTile title={impact.blocked} noRetry />
                  : (
                    <>
                      <p className="text-foreground">{t('admin.users.delete.lead')}</p>

                      {fileEntries > 0 && (
                        <UiCheckbox
                          modelValue={transferFiles}
                          onUpdateModelValue={setTransferFiles}
                          label={t('admin.users.delete.transferFiles')}
                          description={t('admin.users.delete.transferFilesHint')}
                        />
                      )}

                      {/* 이전이 필요한 공동 콘텐츠 · 인수자를 지정하면 함께 이전되는 항목 */}
                      {showHeir && (
                        <section className={`flex flex-col gap-2 rounded-md border px-3.5 py-3 ${needsHeir ? 'border-warning/40 bg-warning/[0.08]' : 'border-border'}`}>
                          <div className="font-semibold text-foreground">{t(needsHeir ? 'admin.users.delete.transferTitle' : 'admin.users.delete.transferOptionalTitle')}</div>
                          {needsHeir && (
                            <ul className="flex flex-col gap-0.5 text-muted-foreground">
                              {transferRows.map(r => (
                                <li key={r.k} className="flex"><span className="flex-1">{r.label}</span><span className="font-mono text-foreground">{r.n}</span></li>
                              ))}
                              {transferFiles && (
                                <li className="flex flex-col">
                                  <span className="flex"><span className="flex-1">{t('admin.users.delete.what.files')}</span><span className="font-mono text-foreground">{fileEntries}</span></span>
                                  {fileNames.length > 0 && (
                                    <span className="mt-0.5 block max-h-24 overflow-y-auto break-all font-mono text-[11px]">
                                      {fileNames.join(', ')}{fileEntries > fileNames.length ? ` ${t('admin.users.delete.filesMore', { n: fileEntries - fileNames.length })}` : ''}
                                    </span>
                                  )}
                                </li>
                              )}
                            </ul>
                          )}
                          {optionalRows.length > 0 && (
                            <div className="flex flex-col gap-0.5 text-muted-foreground">
                              <div>{t('admin.users.delete.optionalLead')}</div>
                              <ul className="flex flex-col gap-0.5">
                                {optionalRows.map(r => (
                                  <li key={r.k} className="flex"><span className="flex-1">{r.label}</span><span className="font-mono text-foreground">{r.n}</span></li>
                                ))}
                              </ul>
                            </div>
                          )}
                          <UiSelect
                            modelValue={transferTo}
                            onUpdateModelValue={v => setTransferTo(v == null ? null : String(v))}
                            options={heirs}
                            label={t('admin.users.delete.heir')}
                            placeholder={t('admin.users.delete.heirPlaceholder')}
                            hint={heirs.length ? undefined : t('admin.users.delete.noHeirs')}
                          />
                        </section>
                      )}

                      <ul className="flex flex-col gap-1 text-muted-foreground">
                        {deletedCount > 0 && <li>· {t('admin.users.delete.deletedLine', { n: deletedCount })}</li>}
                        {nullifiedCount > 0 && <li>· {t('admin.users.delete.nullifiedLine', { n: nullifiedCount })}</li>}
                        <li>
                          · {t(filesMoved ? 'admin.users.delete.keptLineFilesMoved' : 'admin.users.delete.keptLine')}
                          {filesMoved && keptNames.length > 0 && (
                            <span className="block">{t('admin.users.delete.keptMailArchive', { names: keptNames.join(', ') })}</span>
                          )}
                          {impact.kept_outside_db.files_dir && <span className="block truncate font-mono text-[11px]">{impact.kept_outside_db.files_dir}</span>}
                          {impact.kept_outside_db.mail_account && <span className="block truncate font-mono text-[11px]">{impact.kept_outside_db.mail_account}</span>}
                        </li>
                      </ul>

                      <UiInput
                        modelValue={confirmText}
                        onUpdateModelValue={setConfirmText}
                        label={t('admin.users.delete.confirmLabel', { username: user.username })}
                        placeholder={user.username}
                        autocomplete="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        mono
                        onKeyDown={(e) => { if (e.key === 'Enter') { e.preventDefault(); void submit() } }}
                      />
                      {error && <UiErrorTile title={error} noRetry />}
                    </>
                  )}
              </div>
            )
            : null}
    </UiModal>
  )
}

export default AdminUserDeleteModal
