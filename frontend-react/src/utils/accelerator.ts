/**
 * 키 입력 → 데스크톱 앱 전역 단축키 문자열(Electron accelerator), 그리고 표시용 키 이름.
 * 규칙은 앱 쪽 검사(apps/desktop/src/main/quick/accelerator.ts)와 같다 — 앱이 다시 검사하므로 여기는 입력 화면용이다.
 * 수식 키(Ctrl·Alt·Cmd·Win) 하나 이상 + 일반 키 하나. Shift 만으로는 안 된다. Esc 는 취소, 수식 키 없는 Backspace·Delete 는 지우기.
 */

export type AccelCapture =
  | { state: 'partial'; mods: string[] }
  | { state: 'done'; accelerator: string }
  | { state: 'invalid'; reason: 'needs-modifier' | 'unsupported-key' }
  | { state: 'cancel' }
  | { state: 'clear' }

export interface KeyLike {
  key: string
  code: string
  ctrlKey: boolean
  altKey: boolean
  shiftKey: boolean
  metaKey: boolean
}

const MODIFIER_KEYS = new Set(['Control', 'Alt', 'AltGraph', 'Shift', 'Meta', 'OS', 'Super', 'Hyper'])

const CODE_KEYS: Record<string, string> = {
  Space: 'Space', Tab: 'Tab', Backspace: 'Backspace', Delete: 'Delete', Insert: 'Insert', Enter: 'Enter', NumpadEnter: 'Enter',
  ArrowUp: 'Up', ArrowDown: 'Down', ArrowLeft: 'Left', ArrowRight: 'Right', Home: 'Home', End: 'End', PageUp: 'PageUp', PageDown: 'PageDown',
  Minus: '-', Equal: '=', BracketLeft: '[', BracketRight: ']', Backslash: '\\', Semicolon: ';', Quote: "'", Comma: ',', Period: '.',
  Slash: '/', Backquote: '`',
}

/** 물리 키(e.code) → accelerator 키. 자판 배열(한글 입력 중 등)과 무관하게 같은 이름이 나온다 */
export function codeToKey(code: string): string | null {
  let m = /^Key([A-Z])$/.exec(code)
  if (m) return m[1]
  m = /^(?:Digit|Numpad)([0-9])$/.exec(code)
  if (m) return m[1]
  m = /^F([1-9]|1\d|2[0-4])$/.exec(code)
  if (m) return `F${m[1]}`
  return CODE_KEYS[code] ?? null
}

function modsOf(e: KeyLike, platform: string): string[] {
  const out: string[] = []
  if (platform === 'darwin') {
    if (e.ctrlKey) out.push('Ctrl')
    if (e.metaKey) out.push('Command')
  } else {
    if (e.ctrlKey) out.push('Ctrl')
  }
  if (e.altKey) out.push('Alt')
  if (e.shiftKey) out.push('Shift')
  if (platform !== 'darwin' && e.metaKey) out.push('Super')
  return out
}

export function captureAccelerator(e: KeyLike, platform: string): AccelCapture {
  const mods = modsOf(e, platform)
  if (MODIFIER_KEYS.has(e.key)) return { state: 'partial', mods }
  if (e.key === 'Escape' || e.code === 'Escape') return { state: 'cancel' }
  if (!mods.length && (e.code === 'Backspace' || e.code === 'Delete')) return { state: 'clear' }
  const key = codeToKey(e.code)
  if (!key) return { state: 'invalid', reason: 'unsupported-key' }
  if (!mods.some(m => m !== 'Shift')) return { state: 'invalid', reason: 'needs-modifier' }
  return { state: 'done', accelerator: [...mods, key].join('+') }
}

/** 표시용 키 이름(키캡 하나씩) — 'CommandOrControl+Shift+Space' → ['Ctrl','Shift','Space'](macOS 는 Cmd) */
export function acceleratorKeys(acc: string | null | undefined, platform: string): string[] {
  if (!acc) return []
  const mac = platform === 'darwin'
  const NAME: Record<string, string> = {
    CommandOrControl: mac ? 'Cmd' : 'Ctrl', Command: 'Cmd', Ctrl: 'Ctrl', Alt: mac ? 'Option' : 'Alt', AltGr: 'AltGr',
    Shift: 'Shift', Super: mac ? 'Cmd' : 'Win', Plus: '+', Up: '↑', Down: '↓', Left: '←', Right: '→',
  }
  return acc.split('+').map(p => NAME[p] ?? p)
}
