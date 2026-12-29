/**
 * 데스크톱 앱(Electron 0.5.0+) 임베드 웹뷰 프리로드가 노출하는 `window.jwShell` — 셸 → 웹 이동 명령 하나.
 *
 * 트레이 "회의"·알림 토스트 클릭처럼 셸이 화면을 이동해야 하는 경우, 페이지를 재로드하지 않고 SPA 라우터로 이동한다
 * (재로드 시 음성채널·통화가 단절된다). 브라우저에는 존재하지 않는다 → no-op.
 * 타입 정본은 apps/desktop/src/preload/webview.ts(JwShellBridge).
 */
export interface JwShellBridge {
  apiVersion: number
  /** 셸이 앱 내부 경로로의 이동을 요청할 때 호출된다. 해제 함수를 반환한다 */
  onNavigate: (fn: (path: string) => void) => () => void
}

declare global {
  interface Window { jwShell?: JwShellBridge }
}

/** 앱 내부 경로만 허용한다('/x'). 외부 주소·'//host' 는 거부한다 */
export function isAppPath(p: unknown): p is string {
  return typeof p === 'string' && p.startsWith('/') && !p.startsWith('//') && !p.includes('\\')
}

/** 셸의 이동 명령을 라우터에 연결한다. 셸이 아니면 null */
export function connectDesktopBridge(navigate: (path: string) => void, w: { jwShell?: JwShellBridge } = typeof window !== 'undefined' ? window : {}): (() => void) | null {
  const b = w.jwShell
  if (!b || typeof b.onNavigate !== 'function') return null
  return b.onNavigate((p) => { if (isAppPath(p)) navigate(p) })
}

/* ── 데스크톱 앱 기능 — `window.jwDesktop`(정본 apps/desktop/src/preload/webview.ts JwDesktopBridge) ──
 * 설정 › 데스크톱 앱과 퀵런처 창(/desktop/quick)이 사용한다. 브라우저에는 없다 → 그 화면들은 숨는다/안내만 보인다. */

export type DesktopShortcutAction = 'launcher' | 'capture' | 'recent'
export type DesktopCaptureMode = 'screen' | 'window' | 'region'
export type DesktopShortcutStatus = 'ok' | 'conflict' | 'off' | 'suspended'

export interface DesktopPrefsView {
  platform: string
  shortcuts: Array<{ action: DesktopShortcutAction; accelerator: string | null; status: DesktopShortcutStatus }>
  captureMode: DesktopCaptureMode
  longTaskNotify: boolean
  screenPermission: 'granted' | 'denied' | 'unknown'
  /** 이 서버에서 AI 를 사용할 수 있는지 여부. false 이면 앱이 단축키를 등록하지 않는다 */
  available?: boolean
}

export type DesktopCaptureResult =
  | { ok: true; mode: DesktopCaptureMode; width: number; height: number; png: Uint8Array; name: string }
  | { ok: false; reason: 'cancelled' | 'denied' | 'failed' | 'busy' }

export interface DesktopLauncherShow { reason: 'shortcut' | 'capture' | 'resume'; capture?: DesktopCaptureResult }

export interface JwDesktopBridge {
  apiVersion: number
  platform: string
  isLauncher: boolean
  getPrefs: () => Promise<DesktopPrefsView | null>
  setShortcut: (action: DesktopShortcutAction, accelerator: string | null) => Promise<{ ok: boolean; error?: 'invalid' | 'duplicate'; prefs: DesktopPrefsView } | null>
  setPrefs: (p: { captureMode?: DesktopCaptureMode; longTaskNotify?: boolean }) => Promise<DesktopPrefsView | null>
  suspendShortcuts: (on: boolean) => Promise<DesktopPrefsView | null>
  capture: (mode?: DesktopCaptureMode) => Promise<DesktopCaptureResult>
  openScreenPermission: () => Promise<void>
  closeLauncher: () => void
  retry: () => void
  resizeLauncher: (height: number) => void
  openInApp: (path: string) => void
  onLauncherShow: (fn: (p: DesktopLauncherShow) => void) => () => void
}

declare global {
  interface Window { jwDesktop?: JwDesktopBridge }
}

/** 데스크톱 앱 기능 다리. 브라우저·구버전 앱(0.5.6 이하)이면 null */
export function getDesktopBridge(w: { jwDesktop?: JwDesktopBridge } = typeof window !== 'undefined' ? window : {}): JwDesktopBridge | null {
  const b = w.jwDesktop
  return b && typeof b.getPrefs === 'function' ? b : null
}

/** `/ai?c=<id>` 에서 대화 id. 아니면 null — 셸이 대화를 열라고 할 때(퀵런처 "앱에서 이어 보기") */
export function aiConversationFromPath(p: string): string | null {
  const m = /^\/ai\/?\?(?:[^#]*&)?c=([^&#]+)/.exec(p)
  if (!m) return null
  try { return decodeURIComponent(m[1]) } catch { return null }
}

/**
 * 셸 이동 명령 하나를 처리한다. AI 화면이 이미 표시된 상태에서 `/ai?c=` 로 이동하면 주소만 바뀌고 화면은 그대로라(AI 화면은 들어올 때 한 번만
 * ?c= 를 읽는다) 그 대화를 여는 이벤트로 대신한다. 나머지는 라우터 이동.
 */
export function routeShellPath(p: string, deps: { aiMounted: () => boolean; openConversation: (id: string) => void; navigate: (p: string) => void }) {
  const c = aiConversationFromPath(p)
  if (c && deps.aiMounted()) deps.openConversation(c)
  else deps.navigate(p)
}
