/**
 * 재인증 — 보호 대상 API 가 403 과 X-Stepup-Required 로 응답하면 확인 창을 표시하고, 확인되면 원래 요청을 다시 보낸다.
 *
 * - lib/api 의 $fetch 가 모든 요청을 runWithStepUp 으로 감싼다. 여기의 requestStepUp 이 그 처리기이다(installStepUp).
 * - 창은 앱 루트의 StepUpHost(components/auth/StepUpModal) 하나만 렌더링한다. 동시에 여러 요청이 거부되면 하나의 창을 함께 기다린다.
 * - Duo 화면이나 외부 IdP 로 이동하는 방식은 원래 요청을 sessionStorage 에 보관하고, 같은 화면으로 돌아온 후 한 번 다시 보낸다.
 *   비밀값이 포함된 요청, 응답을 한 번만 받을 수 있는 요청, 파일 업로드는 보관하지 않으며, 돌아온 후 작업을 다시 실행하도록 안내한다.
 */
import { createStore, useStore } from 'zustand'
import { $fetch, setStepUpHandler, type StepUpRequest } from '~/lib/api'

export interface StepUpStatus {
  enabled: boolean
  window_minutes: number
  fresh: boolean
  fresh_until: number | null
  /** duo · duo_push(푸시·패스코드) · totp · recovery · password · idp */
  methods: string[]
  /** methods 에 idp 가 있을 때 사용할 수 있는 외부 IdP */
  idps?: { id: string; name: string }[]
  duo_down: boolean
  locked_seconds: number
  remaining_attempts: number
}

export interface StepUpReturn { reason: string; remaining: number | null }

interface StepUpState {
  open: boolean
  /** 거부된 원래 요청 */
  request: StepUpRequest | null
  /** Duo 화면에서 돌아온 주소의 실패 사유 — 창의 첫 화면에 표시한다 */
  initialError: StepUpReturn | null
}

const CLOSED: StepUpState = { open: false, request: null, initialError: null }
export const stepUpStore = createStore<StepUpState>()(() => CLOSED)

let waiters: ((ok: boolean) => void)[] = []

/** 확인 창을 연다. 이미 열려 있으면 그 결과를 함께 기다린다. 성공 true, 취소 false */
export function requestStepUp(request: StepUpRequest | null = null, initialError: StepUpReturn | null = null): Promise<boolean> {
  return new Promise((resolve) => {
    waiters.push(resolve)
    if (!stepUpStore.getState().open) stepUpStore.setState({ open: true, request, initialError })
  })
}

/** 창을 닫고 대기 중인 요청에 결과를 전달한다 */
export function finishStepUp(ok: boolean) {
  const done = waiters
  waiters = []
  stepUpStore.setState(CLOSED)
  for (const resolve of done) resolve(ok)
}

/** lib/api 에 처리기를 등록한다(앱 루트에서 한 번). 반환값은 해제 함수이다 */
export function installStepUp(): () => void {
  setStepUpHandler(req => requestStepUp(req))
  return () => setStepUpHandler(null)
}

export const useStepUpState = () => useStore(stepUpStore)

// ── 다른 화면(Duo, 외부 IdP)으로 이동하는 동안의 요청 보관 ──

export const PENDING_KEY = 'jw:stepup-pending'
const PENDING_TTL_MS = 15 * 60 * 1000
/** 이름이 이 규칙에 해당하는 필드가 있으면 보관하지 않는다. sessionStorage 는 암호화되지 않는다 */
const SECRET_FIELD = /pass|secret|skey|token|api_?key|private|credential|^code$|^key$/i

/**
 * 응답에 한 번만 표시하는 값(발급된 비밀값)이나 이동할 주소가 있는 요청. 자동으로 다시 보내면 결과를 표시할 화면이 없어 값이 유실되므로
 * 보관하지 않고, 돌아온 후 작업을 다시 실행하도록 안내한다.
 */
const ONE_TIME = /\/(app-passwords|ai-connect\/tokens|2fa\/(setup|recovery-codes)|password-reset-link|invites|sso\/apps(\/[^/]+\/secret)?|idp\/links\/[^/]+|idp\/[^/]+\/test)$/

export interface PendingStepUp {
  method: string
  url: string
  body?: unknown
  /** 이동하기 전의 화면 경로 — 같은 화면으로 돌아온 경우에만 다시 보낸다 */
  page: string
  at: number
}

function hasSecret(v: unknown): boolean {
  if (typeof v === 'string') return false
  if (Array.isArray(v)) return v.some(hasSecret)
  return !!v && typeof v === 'object' && Object.entries(v).some(([k, x]) => (SECRET_FIELD.test(k) && x != null && x !== '') || hasSecret(x))
}

/** 이동 후 자동으로 다시 보낼 수 있는 요청인지 여부 */
export function canResume(req: StepUpRequest | null): boolean {
  return !!req && req.resumable && !req.locked && typeof req.body !== 'string' && !hasSecret(req.body)
    && !(req.method === 'POST' && ONE_TIME.test(req.url.split('?')[0]))
}

export function clearPendingStepUp() {
  try { sessionStorage.removeItem(PENDING_KEY) } catch { /* ignore */ }
}

export function savePendingStepUp(req: StepUpRequest | null) {
  clearPendingStepUp()
  const page = window.location.pathname
  // 자동으로 다시 보낼 수 없는 요청은 화면만 기록하여 돌아온 후 안내한다
  const saved = canResume(req) ? { method: req!.method, url: req!.url, body: req!.body, page, at: Date.now() } : { page, at: Date.now() }
  try { sessionStorage.setItem(PENDING_KEY, JSON.stringify(saved)) } catch { /* ignore */ }
}

/** 보관한 요청을 꺼내고 삭제한다. 유효 시간이 지났거나 다른 화면이면 null */
export function takePendingStepUp(): Partial<PendingStepUp> | null {
  try {
    const p = JSON.parse(sessionStorage.getItem(PENDING_KEY) || 'null') as Partial<PendingStepUp> | null
    clearPendingStepUp()
    if (!p || Date.now() - (p.at || 0) > PENDING_TTL_MS || p.page !== window.location.pathname) return null
    return p.url && !p.url.startsWith('/api/') ? null : p
  } catch { return null }
}

/** 돌아올 주소 — 현재 주소에서 재인증 결과 매개변수를 제외한 값 */
export function stepUpReturnTo(): string {
  const sp = new URLSearchParams(window.location.search)
  sp.delete('stepup_error')
  sp.delete('remaining')
  const qs = sp.toString()
  return window.location.pathname + (qs ? `?${qs}` : '') + window.location.hash
}

/** 주소의 재인증 실패 사유를 읽고 주소에서 삭제한다 */
export function readStepUpReturn(): StepUpReturn | null {
  const sp = new URLSearchParams(window.location.search)
  const reason = sp.get('stepup_error')
  if (!reason) return null
  const n = Number.parseInt(sp.get('remaining') || '', 10)
  window.history.replaceState(window.history.state, '', stepUpReturnTo())
  return { reason, remaining: Number.isNaN(n) ? null : n }
}

export type ResumeResult = 'resumed' | 'failed' | 'verified' | 'none'

/**
 * Duo 화면이나 외부 IdP 에서 돌아온 직후 한 번 호출한다(StepUpHost). 실패하여 돌아왔으면 창을 다시 열고, 확인되면 보관한 요청을 다시 보낸다.
 * 반환값: resumed(다시 보내 성공) · failed(다시 보냈으나 실패) · verified(확인되었으나 다시 보낼 요청이 없음) · none(해당 없음·취소)
 */
export async function resumePendingStepUp(
  send: (p: PendingStepUp) => Promise<unknown> = p => $fetch(p.url, { method: p.method, body: p.body as Record<string, unknown> | undefined }),
): Promise<ResumeResult> {
  const failure = readStepUpReturn()
  const pending = takePendingStepUp()
  if (!failure && !pending) return 'none'
  if (failure && !await requestStepUp(pending?.url ? { ...(pending as PendingStepUp), resumable: true } : null, failure)) return 'none'
  if (!pending) return 'none'
  // 그 화면에서 뒤로 돌아온 경우에는 확인되지 않은 상태이다
  if (!(await $fetch<StepUpStatus>('/api/auth/stepup/status').catch(() => null))?.fresh) return 'none'
  if (!pending.url) return 'verified'
  try { await send(pending as PendingStepUp); return 'resumed' } catch { return 'failed' }
}
