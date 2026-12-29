// 관리 › 사람·권한 › 사용자 › 삭제 — 인수자 필수 조건, 개인 파일 옮기기, 함께 이전되는 항목과 삭제 건수. $fetch 는 가짜.
import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'

const api = vi.hoisted(() => ({ calls: [] as { url: string; opts?: any }[], impact: {} as any }))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const f = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    if (url.endsWith('/delete-impact')) return api.impact
    if (url === '/api/admin/users') return { users: [{ id: 'u1', username: 'kim', display_name: null }, { id: 'u2', username: 'lee', display_name: '이' }] }
    return { message: 'ok' }
  }
  return { ...real, $fetch: Object.assign(f, { raw: f, native: fetch, create: () => f }) }
})
// 선택 상자는 본 시험의 대상이 아니므로 기본 select 로 대체한다
vi.mock('~/components/ui/Select', () => ({
  UiSelect: (p: any) => (
    <select data-testid="heir" value={p.modelValue ?? ''} onChange={e => p.onUpdateModelValue(e.target.value || null)}>
      <option value="" />{p.options.map((o: any) => <option key={o.value} value={o.value}>{o.label}</option>)}
    </select>
  ),
}))
const { AdminUserDeleteModal } = await import('~/components/admin/AdminUserDeleteModal')
const { i18n } = await import('~/i18n')
const t = (k: string, v?: any) => i18n.t(k, v)

const base = () => ({
  user: { id: 'u1', username: 'kim', status: 'active', is_admin: false },
  transfer_required: {}, transfer_optional: {}, heir_saves: {}, nullified: {}, deleted: { 'tasks.user_id': 3 },
  files: { entries: 0, names: [], kept: [] }, kept_outside_db: { files_dir: null, mail_account: null }, blocked: null,
})
beforeEach(() => { api.calls = []; api.impact = base() })

async function open() {
  render(<AdminUserDeleteModal user={{ id: 'u1', username: 'kim' }} />)
  fireEvent.change(await screen.findByPlaceholderText('kim'), { target: { value: 'kim' } })
}
const del = () => screen.getByRole('button', { name: t('admin.users.delete.confirm') }) as HTMLButtonElement
const sent = () => api.calls.find(c => c.opts?.method === 'DELETE')?.opts.params

describe('사용자 삭제', () => {
  it('예정 회의가 있으면 인수자를 지정해야 삭제할 수 있다', async () => {
    api.impact = { ...base(), transfer_required: { 'meetings.host_user_id': 1 } }
    await open()
    expect(screen.getByText(t('admin.users.delete.what.meetings'))).toBeTruthy()
    expect(del().disabled).toBe(true)
    fireEvent.change(screen.getByTestId('heir'), { target: { value: 'u2' } })
    fireEvent.click(del())
    await waitFor(() => expect(sent()).toEqual({ confirm: 'kim', transfer_to: 'u2' }))
  })

  it('공유한 파일이 있으면 파일 옮기기가 기본으로 선택되고, 해제하면 폴더만 남긴다', async () => {
    api.impact = { ...base(), deleted: { 'file_shares.owner_id': 1 }, files: { entries: 2, names: ['a.txt', 'proj/'], kept: ['메일보관'] } }
    await open()
    expect(screen.getByText(/a\.txt, proj\//)).toBeTruthy()
    expect(del().disabled).toBe(true)
    fireEvent.change(screen.getByTestId('heir'), { target: { value: 'u2' } })
    expect(screen.getByText(t('admin.users.delete.keptMailArchive', { names: '메일보관' }))).toBeTruthy()
    fireEvent.click(del())
    await waitFor(() => expect(sent()).toEqual({ confirm: 'kim', transfer_to: 'u2', transfer_files: 'true' }))
  })

  it('파일 옮기기를 선택하지 않으면 인수자 없이 삭제한다', async () => {
    api.impact = { ...base(), files: { entries: 1, names: ['a.txt'], kept: [] } }
    await open()
    fireEvent.click(del())
    await waitFor(() => expect(sent()).toEqual({ confirm: 'kim' }))
  })

  it('인수자를 지정하면 함께 이전되는 건수를 삭제 건수에서 제외한다', async () => {
    api.impact = {
      ...base(), transfer_optional: { 'meetings.host_user_id': 2 }, heir_saves: { 'meetings.host_user_id': 2 },
      deleted: { 'tasks.user_id': 3, 'meetings.host_user_id': 2 },
    }
    await open()
    expect(screen.getByText(t('admin.users.delete.deletedLine', { n: 5 }), { exact: false })).toBeTruthy()
    expect(del().disabled).toBe(false)                       // 지난 회의만 있으면 인수자는 선택 사항이다
    fireEvent.change(screen.getByTestId('heir'), { target: { value: 'u2' } })
    expect(screen.getByText(t('admin.users.delete.deletedLine', { n: 3 }), { exact: false })).toBeTruthy()
  })
})
