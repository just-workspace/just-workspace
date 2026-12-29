/**
 * 퀵런처·전역 단축키·화면 캡처·데스크톱 설정 — 메인 쪽 조립.
 *
 * 웹(`window.jwDesktop`, preload/webview.ts)이 호출하는 IPC 를 받는다. 전송한 쪽은 senders.ts 로 식별한다 —
 * 본문 웹뷰(설정 › 데스크톱 앱)와 퀵런처 창에서 서버 출처로 온 것만.
 */
import { ipcMain, shell as electronShell, globalShortcut } from 'electron';
import { isServerUrl } from '../config';
import { isAppPathString } from './paths';
import { loadPrefs, savePrefs, CAPTURE_MODES, type CaptureMode, type DesktopPrefs } from './prefs';
import { ShortcutManager, type ShortcutView } from './shortcuts';
import { allowed, senderRole, type QuickMethod } from './senders';
import type { ShortcutAction } from './accelerator';
import { QuickLauncher, OFFLINE_URL } from '../windows/launcher';
import { registerCaptureIpc, runCapture, screenPermission, type CaptureResult } from '../windows/capture';

export interface PrefsView {
  platform: string;
  shortcuts: ShortcutView[];
  captureMode: CaptureMode;
  longTaskNotify: boolean;
  /** macOS 화면 기록 권한 — 그 밖은 늘 granted */
  screenPermission: 'granted' | 'denied' | 'unknown';
  /** 이 서버에서 이 사용자가 퀵런처를 사용할 수 있는지 여부. false 이면 단축키를 등록하지 않는다 */
  available: boolean;
}

export interface QuickDeps {
  userDataDir: string;
  /** 본문 웹뷰 webContents id(없으면 -1) */
  shellViewId: () => number;
  /** 본문 창을 앞으로 가져와 그 경로를 연다 */
  openInApp: (path: string) => void;
  /** 최근 대화 열기 단축키 */
  openRecent: () => void;
  /** 로그인되어 있나 — 아니면 퀵런처 대신 앱 창(로그인)을 표시한다 */
  signedIn: () => boolean;
  showApp: () => void;
}

/** 단축키를 받는 동안 해제해 둔 것을 이 시간이 지나면 다시 등록한다(설정 화면이 죽었을 때 대비) */
const SUSPEND_MAX_MS = 60_000;
/** 퀵런처를 숨긴 뒤 화면을 캡처하기까지 — 창이 사라지는 애니메이션이 캡처되지 않게 */
const HIDE_SETTLE_MS = 220;

const sleep = (ms: number) => new Promise<void>((r) => setTimeout(r, ms));

export class QuickService {
  readonly launcher = new QuickLauncher();
  private prefs: DesktopPrefs | null = null;
  private manager: ShortcutManager;
  private suspendTimer: NodeJS.Timeout | null = null;
  private capturing = false;
  /** 서버가 퀵런처 화면을 제공하고 사용자가 AI 를 사용할 수 있음을 확인한 상태 */
  private available = false;

  constructor(private readonly deps: QuickDeps) {
    this.launcher.onOpenInApp = (p) => {
      if (!isAppPathString(p)) return;
      this.launcher.hide();
      this.deps.openInApp(p);
    };
    this.manager = new ShortcutManager(globalShortcut, {
      launcher: () => this.onLauncherKey(),
      capture: () => void this.onCaptureKey(),
      recent: () => (this.deps.signedIn() ? this.deps.openRecent() : this.deps.showApp()),
    });
  }

  /** 지금 설정(읽은 적 없으면 기본값) — 알림 판정이 동기적으로 읽는다 */
  current(): DesktopPrefs | null {
    return this.prefs;
  }

  async start(): Promise<void> {
    this.prefs = await loadPrefs(this.deps.userDataDir);
    if (this.available) this.manager.apply(this.prefs);
  }

  /** 사용 가능 여부의 변경 — 단축키를 등록하거나 해제한다 */
  setAvailable(on: boolean): void {
    if (this.available === on) return;
    this.available = on;
    if (on) {
      if (this.prefs) this.manager.apply(this.prefs);
    } else {
      this.manager.releaseAll();
      this.launcher.destroy();
    }
  }

  stop(): void {
    this.manager.releaseAll();
    this.launcher.destroy();
  }

  /** 로그아웃 — 퀵런처 창과 단축키를 해제한다. 다음 로그인에서 사용 가능 여부를 다시 확인한다 */
  signedOut(): void {
    this.setAvailable(false);
    this.launcher.destroy();
  }

  private view(): PrefsView {
    const p = this.prefs!;
    return {
      platform: process.platform,
      shortcuts: this.manager.view(p),
      captureMode: p.captureMode,
      longTaskNotify: p.longTaskNotify,
      screenPermission: screenPermission(),
      available: this.available,
    };
  }

  private onLauncherKey(): void {
    if (!this.deps.signedIn()) return this.deps.showApp();
    this.launcher.toggle({ reason: 'shortcut' });
  }

  private async onCaptureKey(): Promise<void> {
    if (!this.deps.signedIn()) return this.deps.showApp();
    const r = await this.capture(this.prefs?.captureMode ?? 'region');
    if (r.ok || r.reason === 'denied' || r.reason === 'failed') this.launcher.show({ reason: 'capture', capture: r });
  }

  /** 퀵런처를 숨기고 캡처한 뒤 다시 보인다 */
  private async capture(mode: CaptureMode): Promise<CaptureResult> {
    if (this.capturing) return { ok: false, reason: 'busy' };
    this.capturing = true;
    const wasVisible = this.launcher.isVisible();
    try {
      if (wasVisible) {
        this.launcher.hide();
        await sleep(HIDE_SETTLE_MS);
      }
      return await runCapture(mode);
    } finally {
      this.capturing = false;
      if (wasVisible) this.launcher.show({ reason: 'resume' });
    }
  }

  private async update(next: DesktopPrefs): Promise<PrefsView> {
    this.prefs = next;
    await savePrefs(this.deps.userDataDir, next);
    if (this.available) this.manager.apply(next);
    return this.view();
  }

  registerIpc(): void {
    registerCaptureIpc();
    const role = (e: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent) =>
      senderRole(
        { id: e.sender.id, url: e.senderFrame?.url ?? '', isMainFrame: e.senderFrame === e.sender.mainFrame },
        { shell: this.deps.shellViewId(), launcher: this.launcher.webContentsId },
        isServerUrl,
        OFFLINE_URL,
      );
    const ok = (e: Electron.IpcMainEvent | Electron.IpcMainInvokeEvent, m: QuickMethod) => allowed(role(e), m);

    ipcMain.handle('jw-desktop:prefs', async (e) => {
      if (!ok(e, 'prefs')) return null;
      if (!this.prefs) await this.start();
      return this.view();
    });

    ipcMain.handle('jw-desktop:set-shortcut', async (e, action: unknown, acc: unknown) => {
      if (!ok(e, 'prefs') || !this.prefs) return null;
      const r = ShortcutManager.withShortcut(this.prefs, action as ShortcutAction, acc, process.platform);
      if ('error' in r) return { ok: false, error: r.error, prefs: this.view() };
      // 받는 동안 해제해 둔 상태였으면 여기서 다시 등록한다
      this.endSuspend();
      return { ok: true, prefs: await this.update(r.prefs) };
    });

    ipcMain.handle('jw-desktop:set-prefs', async (e, patch: unknown) => {
      if (!ok(e, 'prefs') || !this.prefs) return null;
      const p = (patch && typeof patch === 'object' ? patch : {}) as Partial<DesktopPrefs>;
      const next: DesktopPrefs = { ...this.prefs };
      if (CAPTURE_MODES.includes(p.captureMode as CaptureMode)) next.captureMode = p.captureMode as CaptureMode;
      if (typeof p.longTaskNotify === 'boolean') next.longTaskNotify = p.longTaskNotify;
      return this.update(next);
    });

    ipcMain.handle('jw-desktop:suspend', (e, on: unknown) => {
      if (!ok(e, 'prefs') || !this.prefs) return null;
      if (!this.available) return this.view();
      if (on === true) {
        this.manager.suspend(true, this.prefs);
        if (this.suspendTimer) clearTimeout(this.suspendTimer);
        this.suspendTimer = setTimeout(() => this.endSuspend(), SUSPEND_MAX_MS);
      } else {
        this.endSuspend();
      }
      return this.view();
    });

    ipcMain.handle('jw-desktop:capture', async (e, mode: unknown) => {
      if (!ok(e, 'launcher')) return { ok: false, reason: 'failed' };
      const m = CAPTURE_MODES.includes(mode as CaptureMode) ? (mode as CaptureMode) : this.prefs?.captureMode ?? 'region';
      return this.capture(m);
    });

    ipcMain.handle('jw-desktop:open-permission', (e) => {
      if (!ok(e, 'launcher') && !ok(e, 'prefs')) return;
      if (process.platform === 'darwin') {
        void electronShell.openExternal('x-apple.systempreferences:com.apple.preference.security?Privacy_ScreenCapture');
      }
    });

    ipcMain.on('jw-desktop:launcher-ready', (e) => { if (ok(e, 'launcher')) this.launcher.markReady(); });
    ipcMain.on('jw-desktop:close', (e) => { if (ok(e, 'offline')) this.launcher.hide(); });
    ipcMain.on('jw-desktop:resize', (e, h: unknown) => { if (ok(e, 'offline')) this.launcher.resize(Number(h)); });
    ipcMain.on('jw-desktop:retry', (e) => { if (ok(e, 'offline')) this.launcher.retry(); });
    ipcMain.on('jw-desktop:open-in-app', (e, p: unknown) => {
      if (!ok(e, 'launcher') || !isAppPathString(p)) return;
      this.launcher.hide();
      this.deps.openInApp(p);
    });
  }

  private endSuspend(): void {
    if (this.suspendTimer) clearTimeout(this.suspendTimer);
    this.suspendTimer = null;
    if (this.prefs && this.manager.isSuspended) this.manager.suspend(false, this.prefs);
    if (!this.available) this.manager.releaseAll();
  }
}
