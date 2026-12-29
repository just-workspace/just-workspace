/**
 * 묶음 파일(큰 선택 항목의 다운로드) — 서버가 zip 을 먼저 만들고 이어받기가 가능한 주소를 제공한다(backend app/files/bundles.py).
 *
 *  - 여러 항목·폴더를 다운로드하기 전에 POST /api/files/bundles {dry_run} 으로 처리 방식을 조회한다. mode=stream 이면 바로 다운로드하고,
 *    mode=job 이면 확인을 받은 뒤 작업을 만든다. 서버의 제한으로 만들 수 없으면 mode=stream 과 reason 이 반환된다.
 *  - 진행 상태는 {type:"files.bundle", job} 이벤트로 받는다. 소켓이 끊긴 경우에 대비하여 진행 중인 작업이 있는 동안 주기적으로 조회한다.
 *  - 목록은 전송 패널(TransferPanel)에 표시한다.
 */
import { createStore, useStore } from 'zustand'
import { $fetch } from '~/lib/api'
import { apiUrl, bundledAuthHeaders } from '~/lib/runtimeConfig'
import { onChatEvent } from '~/composables/useChat'

export const FILES_BUNDLE_EVENT = 'files.bundle'
const POLL_MS = 4000

export type BundleStatus = 'queued' | 'running' | 'ready' | 'failed' | 'canceled' | 'expired'

export interface FileBundleJob {
  id: string
  name: string
  status: BundleStatus
  error: string | null
  total_bytes: number | null
  total_files: number | null
  done_bytes: number
  done_files: number
  skipped: number
  size: number | null
  percent: number
  item_count: number
  created_at: string
  finished_at: string | null
  expires_at: string | null
  download_url: string | null
}

export interface BundleEstimate { bytes: number; files: number; exact: boolean; threshold_bytes: number }
export interface BundlePlan { mode: 'stream' | 'job'; reason?: string | null; estimate?: BundleEstimate; job?: FileBundleJob }

export const bundlesStore = createStore<{ jobs: FileBundleJob[]; loaded: boolean }>()(() => ({ jobs: [], loaded: false }))

const ACTIVE: BundleStatus[] = ['queued', 'running']
export const isBundleActive = (j: FileBundleJob) => ACTIVE.includes(j.status)
/** 패널에 표시하는 작업 — 진행 중·준비됨·실패(만료·취소는 표시하지 않는다) */
export const isBundleVisible = (j: FileBundleJob) => isBundleActive(j) || j.status === 'ready' || j.status === 'failed'

function sortJobs(list: FileBundleJob[]) {
  return [...list].sort((a, b) => (b.created_at || '').localeCompare(a.created_at || ''))
}

export function putBundle(job: FileBundleJob) {
  if (!job?.id) return
  const cur = bundlesStore.getState().jobs
  const next = cur.some(j => j.id === job.id) ? cur.map(j => (j.id === job.id ? job : j)) : [job, ...cur]
  bundlesStore.setState({ jobs: sortJobs(next) })
  schedulePoll()
}

function dropBundle(id: string) {
  bundlesStore.setState(s => ({ jobs: s.jobs.filter(j => j.id !== id) }))
}

export async function fetchBundles() {
  try {
    const r = await $fetch<{ jobs: FileBundleJob[] }>('/api/files/bundles', { headers: { 'X-Background': '1' } })
    bundlesStore.setState({ jobs: sortJobs(r?.jobs ?? []), loaded: true })
  } catch { /* 목록을 조회하지 못해도 다운로드에는 영향이 없다 */ }
  schedulePoll()
}

let _pollTimer: ReturnType<typeof setTimeout> | null = null
function schedulePoll() {
  if (_pollTimer || !bundlesStore.getState().jobs.some(isBundleActive)) return
  _pollTimer = setTimeout(() => { _pollTimer = null; void fetchBundles() }, POLL_MS)
}

/** 선택한 항목의 처리 방식을 조회한다(dry_run) */
export async function planBundle(paths: string[]): Promise<BundlePlan> {
  try {
    const r = await $fetch<BundlePlan>('/api/files/bundles', { method: 'POST', body: { paths, dry_run: true } })
    return r?.mode === 'job' ? r : { ...r, mode: 'stream' }
  } catch (e: any) {
    const status = e?.statusCode ?? e?.status ?? e?.response?.status
    // 권한 오류는 표시한다. 그 밖의 오류로 다운로드를 중단하지 않는다
    if (status === 403 || status === 400) throw e
    return { mode: 'stream' }
  }
}

export async function createBundle(paths: string[]): Promise<FileBundleJob | null> {
  const r = await $fetch<BundlePlan>('/api/files/bundles', { method: 'POST', body: { paths, force_job: true } })
  if (r?.job) putBundle(r.job)
  return r?.job ?? null
}

export async function cancelBundle(id: string) {
  const r = await $fetch<{ status: string }>(`/api/files/bundles/${id}`, { method: 'DELETE' })
  if (r?.status === 'removed') dropBundle(id)
  else {
    const cur = bundlesStore.getState().jobs.find(j => j.id === id)
    if (cur) putBundle({ ...cur, status: 'canceled' })
  }
}

function clickLink(href: string) {
  const a = document.createElement('a')
  a.href = href
  a.download = ''
  a.rel = 'noopener'
  document.body.appendChild(a); a.click(); document.body.removeChild(a)
}

/** 브라우저가 직접 다운로드한다(이어받기 가능). 헤더로 인증하는 번들 앱은 서명 링크를 사용한다 */
export async function downloadBundle(job: FileBundleJob) {
  if (!job.download_url) return
  if (!Object.keys(bundledAuthHeaders()).length) { clickLink(apiUrl(job.download_url)); return }
  const link = await $fetch<{ url: string }>(`/api/files/bundles/${job.id}/link`, { method: 'POST' })
  clickLink(apiUrl(link.url))
}

/** 다운로드 관리자에 입력할 주소(로그인하지 않고 4시간 동안 유효) */
export async function bundleLink(job: FileBundleJob): Promise<string> {
  const link = await $fetch<{ url: string }>(`/api/files/bundles/${job.id}/link`, { method: 'POST' })
  return new URL(apiUrl(link.url), typeof location !== 'undefined' ? location.href : 'http://localhost').href
}

export function handleBundleEvent(data: any) {
  if (data?.type !== FILES_BUNDLE_EVENT || !data.job?.id) return
  putBundle(data.job as FileBundleJob)
}

let _unsub: (() => void) | null = null
/** 파일 화면을 열 때 목록을 조회하고 소켓을 구독한다 */
export function ensureFileBundles() {
  if (!_unsub) _unsub = onChatEvent(handleBundleEvent)
  void fetchBundles()
}

export function _resetFileBundles() {
  _unsub?.()
  _unsub = null
  if (_pollTimer) { clearTimeout(_pollTimer); _pollTimer = null }
  bundlesStore.setState({ jobs: [], loaded: false })
}

export function useFileBundles() {
  const jobs = useStore(bundlesStore, s => s.jobs)
  return { jobs, visible: jobs.filter(isBundleVisible) }
}
