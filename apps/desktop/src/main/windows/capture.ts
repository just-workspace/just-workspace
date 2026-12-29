/**
 * 화면 캡처 — 화면 전체 / 창 / 영역.
 *
 * 순서: 커서가 있는 디스플레이를 물리 픽셀로 한 장 캡처한다 → 그 사진을 깐 전체 화면 창(renderer/capture.html)을 띄워
 * 방식·영역·창을 선택하게 한다 → 선택한 대로 잘라 PNG 로 반환한다. 사진을 먼저 찍는 이유: 고르는 창 자체가 캡처되지 않고,
 * 고르는 동안 화면이 바뀌어도 사용자가 본 그대로가 첨부된다.
 *
 * 이미지는 이 컴퓨터 메모리에만 있다. 퀵런처 웹이 받아 칩으로 보여 주다가 [보내기] 때 처음 서버(/api/ai/attachments)로 올린다.
 *
 * desktopCapturer 는 메인 프로세스 전용이다(Electron 17+). macOS 는 "화면 기록" 권한이 없으면 배경 화면만 찍히므로
 * 먼저 권한 상태를 판정하고 거부면 'denied' 로 반환한다(웹이 시스템 설정 여는 버튼을 보인다).
 */
import { BrowserWindow, desktopCapturer, ipcMain, screen, systemPreferences, type NativeImage } from 'electron';
import path from 'node:path';
import type { CaptureMode } from '../quick/prefs';
import { CAPTURE_MODES } from '../quick/prefs';
import { physicalSize, pickScreenSource, regionToImageRect, type Rect } from '../quick/captureGeom';

export type CaptureResult =
  | { ok: true; mode: CaptureMode; width: number; height: number; png: Uint8Array; name: string }
  | { ok: false; reason: 'cancelled' | 'denied' | 'failed' | 'busy' };

/** 전송할 이미지의 긴 변 상한 — 모델은 어차피 줄여 읽고, 4K PNG 는 10MB 를 넘는다 */
const MAX_EDGE = 2560;

interface Choice { mode: CaptureMode; rect?: Rect; windowId?: string }

let win: BrowserWindow | null = null;
let settle: ((c: Choice | null) => void) | null = null;
let loadData: { mode: CaptureMode; image: string; width: number; height: number } | null = null;
/** 창 목록에서 뺄 우리 창들(퀵런처·고르는 창) */
let excludeIds: string[] = [];

export function screenPermission(): 'granted' | 'denied' | 'unknown' {
  if (process.platform !== 'darwin') return 'granted';
  try {
    const s = systemPreferences.getMediaAccessStatus('screen');
    if (s === 'granted') return 'granted';
    if (s === 'denied' || s === 'restricted') return 'denied';
    return 'unknown'; // not-determined — 첫 캡처 때 OS 가 묻는다
  } catch {
    return 'unknown';
  }
}

function limit(img: NativeImage): NativeImage {
  const { width, height } = img.getSize();
  const edge = Math.max(width, height);
  if (edge <= MAX_EDGE) return img;
  const k = MAX_EDGE / edge;
  return img.resize({ width: Math.round(width * k), height: Math.round(height * k), quality: 'best' });
}

function done(img: NativeImage, mode: CaptureMode): CaptureResult {
  if (img.isEmpty()) return { ok: false, reason: 'failed' };
  const out = limit(img);
  const { width, height } = out.getSize();
  const stamp = new Date().toISOString().replace(/[-:]/g, '').replace('T', '-').slice(0, 15);
  return { ok: true, mode, width, height, png: new Uint8Array(out.toPNG()), name: `capture-${stamp}.png` };
}

/**
 * 캡처를 진행하고 결과를 반환한다. 이미 고르는 중이면 'busy'.
 * exclude — 창 목록에서 뺄 창의 mediaSourceId(퀵런처 등).
 */
export async function runCapture(defaultMode: CaptureMode, exclude: string[] = []): Promise<CaptureResult> {
  if (win) { win.focus(); return { ok: false, reason: 'busy' }; }
  if (screenPermission() === 'denied') return { ok: false, reason: 'denied' };

  const cursor = screen.getCursorScreenPoint();
  const display = screen.getDisplayNearestPoint(cursor);
  const all = screen.getAllDisplays();
  const index = Math.max(0, all.findIndex((d) => d.id === display.id));
  let shot: NativeImage;
  try {
    const sources = await desktopCapturer.getSources({
      types: ['screen'],
      thumbnailSize: physicalSize(display.size, display.scaleFactor),
    });
    const src = pickScreenSource(sources, display.id, index);
    if (!src || src.thumbnail.isEmpty()) return { ok: false, reason: screenPermission() === 'granted' ? 'failed' : 'denied' };
    shot = src.thumbnail;
  } catch {
    return { ok: false, reason: 'failed' };
  }

  // 고르는 창에 깔 배경 — 원본(물리 픽셀 PNG)은 무거우니 화면 크기 JPEG 로
  const bg = shot.resize({ width: display.size.width, height: display.size.height, quality: 'good' });
  loadData = {
    mode: CAPTURE_MODES.includes(defaultMode) ? defaultMode : 'region',
    image: `data:image/jpeg;base64,${bg.toJPEG(88).toString('base64')}`,
    width: display.size.width,
    height: display.size.height,
  };
  excludeIds = exclude;

  const choice = await new Promise<Choice | null>((resolve) => {
    settle = resolve;
    const w = new BrowserWindow({
      ...display.bounds,
      show: false,
      frame: false,
      transparent: false,
      resizable: false,
      movable: false,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      hasShadow: false,
      enableLargerThanScreen: true,
      backgroundColor: '#000000',
      webPreferences: {
        preload: path.join(__dirname, '../../preload/index.js'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    win = w;
    w.setAlwaysOnTop(true, 'screen-saver');
    w.setBounds(display.bounds);
    void w.loadFile(path.join(__dirname, '../../renderer/capture.html'));
    w.once('ready-to-show', () => { w.show(); w.focus(); });
    w.on('closed', () => {
      if (win === w) win = null;
      settle?.(null);
      settle = null;
    });
  });
  loadData = null;

  if (!choice) return { ok: false, reason: 'cancelled' };
  if (choice.mode === 'screen') return done(shot, 'screen');
  if (choice.mode === 'region') {
    const r = choice.rect ? regionToImageRect(choice.rect, display.size, shot.getSize()) : null;
    if (!r) return { ok: false, reason: 'cancelled' };
    return done(shot.crop(r), 'region');
  }
  // 창 — 그 창만 물리 픽셀로 다시 받는다(가려진 부분까지 OS 가 그려 준다. 최소화된 창은 빈 이미지)
  try {
    const wins = await desktopCapturer.getSources({
      types: ['window'],
      thumbnailSize: physicalSize(display.size, display.scaleFactor),
    });
    const s = wins.find((x) => x.id === choice.windowId);
    if (!s) return { ok: false, reason: 'failed' };
    return done(s.thumbnail, 'window');
  } catch {
    return { ok: false, reason: 'failed' };
  }
}

function close(c: Choice | null): void {
  const fn = settle;
  settle = null;
  const w = win;
  win = null;
  fn?.(c);
  if (w && !w.isDestroyed()) w.destroy();
}

function fromOverlay(e: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent): boolean {
  return !!win && !win.isDestroyed() && e.sender === win.webContents;
}

/** 앱 시작 시 한 번 */
export function registerCaptureIpc(): void {
  ipcMain.handle('capture:load', (e) => (fromOverlay(e) ? loadData : null));
  ipcMain.handle('capture:windows', async (e) => {
    if (!fromOverlay(e)) return [];
    const own = [...excludeIds, win?.getMediaSourceId()].filter(Boolean);
    try {
      const list = await desktopCapturer.getSources({ types: ['window'], thumbnailSize: { width: 320, height: 200 } });
      return list
        .filter((s) => !own.includes(s.id) && !s.thumbnail.isEmpty())
        .map((s) => ({ id: s.id, name: s.name, thumbnail: s.thumbnail.toDataURL() }));
    } catch {
      return [];
    }
  });
  ipcMain.on('capture:choose', (e, c: unknown) => {
    if (!fromOverlay(e)) return;
    const x = (c && typeof c === 'object' ? c : {}) as Partial<Choice>;
    if (!CAPTURE_MODES.includes(x.mode as CaptureMode)) return close(null);
    close({
      mode: x.mode as CaptureMode,
      rect: x.rect && typeof x.rect === 'object' ? {
        x: Number(x.rect.x), y: Number(x.rect.y), width: Number(x.rect.width), height: Number(x.rect.height),
      } : undefined,
      windowId: typeof x.windowId === 'string' ? x.windowId : undefined,
    });
  });
  ipcMain.on('capture:cancel', (e) => { if (fromOverlay(e)) close(null); });
}

export function cancelCapture(): void {
  close(null);
}
