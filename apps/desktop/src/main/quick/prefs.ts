/**
 * 데스크톱 앱 설정(이 기기에만) — 전역 단축키·캡처 기본 방식·긴 작업 알림.
 *
 * 단축키는 기기마다 다르다(키보드·다른 앱). 서버에 올리지 않고 사용자 데이터 폴더의 JSON 하나에 유지한다.
 * 읽기·검사는 순수 함수, 파일 입출력은 dir 를 받아서 한다(테스트가 임시 폴더로 호출한다).
 */
import fs from 'node:fs/promises';
import path from 'node:path';
import { normalizeAccelerator, SHORTCUT_ACTIONS, type ShortcutAction } from './accelerator';

export type CaptureMode = 'screen' | 'window' | 'region';
export const CAPTURE_MODES: readonly CaptureMode[] = ['screen', 'window', 'region'];

export interface DesktopPrefs {
  /** 동작별 단축키. null = 사용 안 함 */
  shortcuts: Record<ShortcutAction, string | null>;
  captureMode: CaptureMode;
  /** 30초 넘게 걸린 서버 작업(문서 만들기·압축·예약 작업)이 종료되면 데스크톱 알림 */
  longTaskNotify: boolean;
}

/**
 * 기본값. 퀵런처만 활성화한다 — 나머지는 전역으로 가로채면 다른 앱의 같은 키를 선점하므로 사용자가 선택하게 유지한다.
 */
export const DEFAULT_PREFS: DesktopPrefs = {
  shortcuts: { launcher: 'CommandOrControl+Shift+Space', capture: null, recent: null },
  captureMode: 'region',
  longTaskNotify: true,
};

export const PREFS_FILE = 'desktop-prefs.json';

/** 저장된 값(또는 웹이 전송한 값)을 믿지 않고 하나씩 검사해 채운다 */
export function normalizePrefs(raw: unknown): DesktopPrefs {
  const r = (raw && typeof raw === 'object' ? raw : {}) as Record<string, unknown>;
  const sc = (r.shortcuts && typeof r.shortcuts === 'object' ? r.shortcuts : {}) as Record<string, unknown>;
  const shortcuts = { ...DEFAULT_PREFS.shortcuts };
  for (const a of SHORTCUT_ACTIONS) {
    if (!(a in sc)) continue;
    shortcuts[a] = sc[a] === null ? null : normalizeAccelerator(sc[a]) ?? DEFAULT_PREFS.shortcuts[a];
  }
  // 같은 조합이 두 동작에 걸려 있으면 뒤의 것을 비활성화한다
  const seen = new Set<string>();
  for (const a of SHORTCUT_ACTIONS) {
    const v = shortcuts[a];
    if (!v) continue;
    if (seen.has(v)) shortcuts[a] = null;
    else seen.add(v);
  }
  return {
    shortcuts,
    captureMode: CAPTURE_MODES.includes(r.captureMode as CaptureMode) ? (r.captureMode as CaptureMode) : DEFAULT_PREFS.captureMode,
    longTaskNotify: typeof r.longTaskNotify === 'boolean' ? r.longTaskNotify : DEFAULT_PREFS.longTaskNotify,
  };
}

export async function loadPrefs(dir: string): Promise<DesktopPrefs> {
  try {
    return normalizePrefs(JSON.parse(await fs.readFile(path.join(dir, PREFS_FILE), 'utf8')));
  } catch {
    return normalizePrefs({});
  }
}

export async function savePrefs(dir: string, p: DesktopPrefs): Promise<void> {
  await fs.mkdir(dir, { recursive: true });
  const file = path.join(dir, PREFS_FILE);
  // 쓰다가 죽어도 반쪽 파일이 남지 않게 임시 파일 → 이름 바꾸기
  await fs.writeFile(`${file}.tmp`, JSON.stringify(p, null, 2), 'utf8');
  await fs.rename(`${file}.tmp`, file);
}
