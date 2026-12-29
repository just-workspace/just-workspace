/**
 * 전역 단축키 문자열(Electron accelerator) 검사·정규화 — 순수 함수(전자 모듈을 호출하지 않는다, 테스트가 dist 를 직접 읽는다).
 *
 * 웹 설정 화면(frontend-react utils/accelerator.ts)이 키 입력을 이 형식으로 변환하여 전송한다. 서버가 내려준 코드가 전송하는 값이라
 * 메인에서 다시 검사한다 — 여기서 통과한 것만 globalShortcut.register 에 전달한다.
 *
 * 규칙: 수식 키(Ctrl·Alt·Command·Super) 하나 이상 + 일반 키 정확히 하나. Shift 만으로는 안 된다(전역으로 가로채면 대문자 입력이 막힌다).
 * Esc 는 받지 않는다 — 단축키 바꾸기의 "취소" 키다.
 */

export type ShortcutAction = 'launcher' | 'capture' | 'recent';
export const SHORTCUT_ACTIONS: readonly ShortcutAction[] = ['launcher', 'capture', 'recent'];

const MOD_ALIASES: Record<string, string> = {
  commandorcontrol: 'CommandOrControl',
  cmdorctrl: 'CommandOrControl',
  control: 'Ctrl',
  ctrl: 'Ctrl',
  command: 'Command',
  cmd: 'Command',
  alt: 'Alt',
  option: 'Alt',
  altgr: 'AltGr',
  shift: 'Shift',
  super: 'Super',
  meta: 'Super',
};

/** 정렬 순서 — 같은 조합이 늘 같은 문자열이 되게(중복 판정) */
const MOD_ORDER = ['CommandOrControl', 'Ctrl', 'Command', 'Alt', 'AltGr', 'Shift', 'Super'];
/** 이것 중 하나는 있어야 한다 */
const STRONG_MODS = new Set(['CommandOrControl', 'Ctrl', 'Command', 'Alt', 'AltGr', 'Super']);

const NAMED_KEYS: Record<string, string> = {
  space: 'Space',
  tab: 'Tab',
  backspace: 'Backspace',
  delete: 'Delete',
  insert: 'Insert',
  enter: 'Enter',
  return: 'Enter',
  up: 'Up',
  down: 'Down',
  left: 'Left',
  right: 'Right',
  home: 'Home',
  end: 'End',
  pageup: 'PageUp',
  pagedown: 'PageDown',
  plus: 'Plus',
};
const PUNCT = new Set([',', '.', '/', ';', "'", '[', ']', '\\', '-', '=', '`']);

function normKey(k: string): string | null {
  const low = k.toLowerCase();
  if (/^[a-z0-9]$/.test(low)) return low.toUpperCase();
  const f = /^f([1-9]|1\d|2[0-4])$/.exec(low);
  if (f) return `F${f[1]}`;
  if (NAMED_KEYS[low]) return NAMED_KEYS[low];
  if (PUNCT.has(k)) return k;
  return null;
}

/**
 * 정규화한 accelerator. 형식이 틀리면 null.
 * 'ctrl+shift+space' → 'Ctrl+Shift+Space'
 */
export function normalizeAccelerator(raw: unknown): string | null {
  if (typeof raw !== 'string') return null;
  const s = raw.trim();
  if (!s || s.length > 64) return null;
  // '+' 키 자체는 'Plus' 로 사용한다 — 'Ctrl++' 는 받지 않는다
  const parts = s.split('+').map((p) => p.trim());
  if (parts.some((p) => !p)) return null;
  const mods = new Set<string>();
  let key: string | null = null;
  for (const p of parts) {
    const m = MOD_ALIASES[p.toLowerCase()];
    if (m) {
      if (mods.has(m)) return null;
      mods.add(m);
      continue;
    }
    if (key !== null) return null; // 일반 키는 하나만
    const k = normKey(p);
    if (!k) return null;
    key = k;
  }
  if (!key) return null;
  if (![...mods].some((m) => STRONG_MODS.has(m))) return null;
  // CommandOrControl 과 Ctrl/Command 를 같이 쓰면 플랫폼마다 뜻이 겹친다
  if (mods.has('CommandOrControl') && (mods.has('Ctrl') || mods.has('Command'))) return null;
  const ordered = MOD_ORDER.filter((m) => mods.has(m));
  return [...ordered, key].join('+');
}

/** 두 단축키가 이 플랫폼에서 같은 조합인가(CommandOrControl = Windows·Linux 의 Ctrl, macOS 의 Command) */
export function sameCombo(a: string, b: string, platform: string): boolean {
  const resolve = (x: string) =>
    x.split('+').map((p) => (p === 'CommandOrControl' ? (platform === 'darwin' ? 'Command' : 'Ctrl') : p)).sort().join('+');
  return resolve(a) === resolve(b);
}
