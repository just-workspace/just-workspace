// 묶음 파일 — 처리 방식의 판정, 작업 생성, 진행 상태와 다운로드
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, fireEvent, waitFor } from '@testing-library/react'

const dialog = vi.hoisted(() => ({ answer: true, messages: [] as string[] }))
vi.mock('~/composables/useDialog', async (orig) => {
  const real = await orig<typeof import('~/composables/useDialog')>()
  return {
    ...real,
    confirmBox: vi.fn(async (message: string) => { dialog.messages.push(message); return dialog.answer }),
  }
})

import { downloadMultiple, downloadFile } from '~/composables/useFiles'
import {
  bundlesStore, handleBundleEvent, planBundle, _resetFileBundles, type FileBundleJob,
} from '~/composables/useFileBundles'
import { FilesTransferPanel } from '~/components/files/TransferPanel'
import { _resetTransfersStore } from '~/composables/useTransfers'
import { toastStore } from '~/composables/useToast'

function job(over: Partial<FileBundleJob> = {}): FileBundleJob {
  return {
    id: '11111111-1111-4111-8111-111111111111', name: '사진 외 2개.zip', status: 'running', error: null,
    total_bytes: 10 * 1024 ** 3, total_files: 300, done_bytes: 4 * 1024 ** 3, done_files: 100, skipped: 0,
    size: null, percent: 40, item_count: 3, created_at: '2026-12-08T03:00:00Z', finished_at: null,
    expires_at: null, download_url: null, ...over,
  }
}

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'content-type': 'application/json' } })
}

interface Call { url: string; method: string; body: any }
function server(handler: (c: Call) => Response) {
  const calls: Call[] = []
  vi.stubGlobal('fetch', vi.fn(async (input: any, init?: any) => {
    const url = typeof input === 'string' ? input : input?.url ?? String(input)
    const method = (init?.method || input?.method || 'GET').toUpperCase()
    let body: any = init?.body
    if (typeof body === 'string') { try { body = JSON.parse(body) } catch { /* 폼 등 */ } }
    const c = { url, method, body }
    calls.push(c)
    return handler(c)
  }))
  return calls
}

beforeEach(() => {
  _resetFileBundles()
  _resetTransfersStore()
  dialog.answer = true
  dialog.messages = []
})
afterEach(() => { vi.restoreAllMocks() })

describe('판정·작업 생성', () => {
  it('큰 선택은 확인 후 작업을 만들고 바로 다운로드하지 않는다', async () => {
    const created = job({ status: 'queued', percent: 0, done_bytes: 0 })
    const calls = server((c) => {
      if (c.url.endsWith('/api/files/bundles') && c.body?.dry_run) {
        return json({ mode: 'job', estimate: { bytes: 14.3 * 1024 ** 3, files: 812, exact: true, threshold_bytes: 2 * 1024 ** 3 } })
      }
      if (c.url.endsWith('/api/files/bundles') && c.body?.force_job) return json({ mode: 'job', job: created })
      return json({}, 404)
    })
    await downloadMultiple(['my/사진', 'my/영상', 'my/문서'])
    expect(calls.some(c => c.url.includes('download-multi'))).toBe(false)
    expect(dialog.messages[0]).toContain('14.3 GB')
    expect(calls.filter(c => c.method === 'POST').map(c => c.body)).toEqual([
      { paths: ['my/사진', 'my/영상', 'my/문서'], dry_run: true },
      { paths: ['my/사진', 'my/영상', 'my/문서'], force_job: true },
    ])
    expect(bundlesStore.getState().jobs.map(j => j.id)).toEqual([created.id])
  })

  it('확인에서 취소하면 아무것도 만들지 않는다', async () => {
    dialog.answer = false
    const calls = server(c => (c.body?.dry_run ? json({ mode: 'job', estimate: { bytes: 0, files: 0, exact: false, threshold_bytes: 1 } }) : json({}, 500)))
    await downloadFile('my/큰폴더', true)
    expect(dialog.messages[0]).toContain('크기를 바로 셀 수 없습니다')
    expect(calls).toHaveLength(1)
    expect(bundlesStore.getState().jobs).toEqual([])
  })

  it('서버의 제한으로 만들 수 없으면 안내하고 바로 다운로드한다', async () => {
    vi.stubGlobal('URL', Object.assign(URL, { createObjectURL: () => 'blob:x', revokeObjectURL: () => {} }))
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(() => {})
    const calls = server(c => (c.body?.dry_run ? json({ mode: 'stream', reason: 'space' }) : new Response('z', { status: 200 })))
    await downloadMultiple(['my/a', 'my/b'])
    expect(dialog.messages).toEqual([])
    expect(calls.map(c => c.url.replace(/^https?:\/\/[^/]+/, ''))).toEqual(['/api/files/bundles', '/api/files/download-multi'])
    expect(toastStore.getState().toasts.some(x => JSON.stringify(x).includes('저장 공간이 부족하여'))).toBe(true)
  })

  it('판정에 실패해도 다운로드를 중단하지 않는다', async () => {
    server(() => json({ detail: 'Not Found' }, 404))
    expect((await planBundle(['my/a'])).mode).toBe('stream')
  })
})

describe('진행·준비됨', () => {
  it('소켓 이벤트로 진행률이 갱신되고, 준비되면 [다운로드]가 다운로드 주소를 연다', async () => {
    server(() => json({ jobs: [] }))
    render(<FilesTransferPanel />)
    handleBundleEvent({ type: 'files.bundle', job: job() })
    expect(await screen.findByText('사진 외 2개.zip')).toBeTruthy()
    expect(screen.getByText(/40% · 4\.0 GB \/ 10\.0 GB/)).toBeTruthy()

    const ready = job({
      status: 'ready', percent: 100, size: 10 * 1024 ** 3, finished_at: '2026-12-08T03:10:00Z',
      expires_at: '2026-12-09T03:10:00Z', download_url: `/api/files/bundles/${job().id}/download`,
    })
    handleBundleEvent({ type: 'files.bundle', job: ready })
    expect(await screen.findByText(/준비됨 · 10\.0 GB/)).toBeTruthy()
    const hrefs: string[] = []
    vi.spyOn(HTMLAnchorElement.prototype, 'click').mockImplementation(function (this: HTMLAnchorElement) { hrefs.push(this.getAttribute('href') || '') })
    fireEvent.click(screen.getByRole('button', { name: '다운로드' }))
    await waitFor(() => expect(hrefs).toEqual([ready.download_url]))
  })

  it('진행 중인 작업을 취소한다', async () => {
    const calls = server(c => (c.method === 'DELETE' ? json({ ok: true, status: 'canceled' }) : json({ jobs: [] })))
    handleBundleEvent({ type: 'files.bundle', job: job() })
    render(<FilesTransferPanel />)
    fireEvent.click(await screen.findByRole('button', { name: '사진 외 2개.zip 만들기 취소' }))
    await waitFor(() => expect(calls.some(c => c.method === 'DELETE' && c.url.endsWith(`/api/files/bundles/${job().id}`))).toBe(true))
    await waitFor(() => expect(screen.queryByText('사진 외 2개.zip')).toBeNull())
  })

  it('실패 사유를 번역하여 표시한다', async () => {
    server(() => json({ jobs: [] }))
    handleBundleEvent({ type: 'files.bundle', job: job({ status: 'failed', error: 'no_space' }) })
    render(<FilesTransferPanel />)
    expect(await screen.findByText('저장 공간이 부족하여 중단되었습니다')).toBeTruthy()
  })
})
