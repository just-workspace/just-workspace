/**
 * 퀵런처 창 — 어느 앱 위에서나 뜨는 작은 프레임리스 창.
 *
 * ★ 화면은 웹이 그린다(`/desktop/quick`, frontend-react pages/desktop/quick.tsx). 0.5.0 원칙대로 셸은 창만 표시하고,
 * 입력·답 스트림·첨부는 브라우저의 AI 화면과 같은 API·같은 저장소를 사용한다. 창은 숨기기만 하고 닫지 않는다 —
 * 매번 새로 로드하면 열리는 데 1초 넘게 걸리고, 받던 답이 끊긴다.
 *
 * 서버에 연결하지 못하면(첫 로드 실패) 로컬 안내 화면(renderer/quick-offline.html)을 표시한다 — 서버 화면을 받을 수 없으므로
 * 이것만은 셸이 그릴 수밖에 없다. [다시 연결]을 누르면 서버 화면을 다시 로드한다.
 *
 * 웹 쪽 계약(window.jwDesktop)은 preload/webview.ts, 메인 핸들러는 quick/service.ts.
 */
import { app, BrowserWindow, screen, shell } from 'electron';
import path from 'node:path';
import { pathToFileURL } from 'node:url';
import { isServerUrl } from '../config';
import { sessionTarget } from '../session';

/** 카드 폭 680 + 좌우 그림자 여백 */
export const LAUNCHER_WIDTH = 680 + 48;
const MIN_H = 96;
const MAX_H = 720;
/** 작업 영역 위에서 카드까지 */
const TOP_OFFSET = 116;

export const QUICK_PATH = '/desktop/quick';
export const OFFLINE_FILE = path.join(__dirname, '../../renderer/quick-offline.html');
export const OFFLINE_URL = pathToFileURL(OFFLINE_FILE).toString();

export interface LauncherShow {
  reason: 'shortcut' | 'capture' | 'resume';
  /** 캡처해서 물어보기 — 먼저 캡처한 이미지(보내기 전까지 이 컴퓨터에만 있다) */
  capture?: unknown;
}

export class QuickLauncher {
  private win: BrowserWindow | null = null;
  private height = 200;
  /** 웹이 show 이벤트를 구독했나. 전이면 전송할 것을 쥐고 있다가 구독하면 전송한다 */
  private webReady = false;
  private pending: LauncherShow | null = null;
  private offline = false;
  /** 로그인 화면으로 튕기면 한 번만 링크 로그인으로 다시 연다 */
  private relogged = false;
  /** 퀵런처 안 링크가 워크스페이스의 다른 화면을 가리킬 때 — 본문 창에서 연다(service.ts 가 정한다) */
  onOpenInApp: ((path: string) => void) | null = null;

  get webContentsId(): number {
    return this.win && !this.win.isDestroyed() ? this.win.webContents.id : -1;
  }

  isVisible(): boolean {
    return !!this.win && !this.win.isDestroyed() && this.win.isVisible();
  }

  private ensure(): BrowserWindow {
    if (this.win && !this.win.isDestroyed()) return this.win;
    const win = new BrowserWindow({
      width: LAUNCHER_WIDTH,
      height: this.height,
      show: false,
      frame: false,
      transparent: true,
      resizable: false,
      movable: true,
      minimizable: false,
      maximizable: false,
      fullscreenable: false,
      skipTaskbar: true,
      alwaysOnTop: true,
      hasShadow: false,
      backgroundColor: '#00000000',
      webPreferences: {
        // 본문 웹뷰와 같은 좁은 프리로드(jwNativeAudio·jwShell·jwDesktop) — 셸의 `jw` 는 넣지 않는다
        preload: path.join(__dirname, '../../preload/webview.js'),
        contextIsolation: true,
        nodeIntegration: false,
        sandbox: true,
      },
    });
    // 전체 화면 앱 위에도 뜨게
    win.setAlwaysOnTop(true, 'pop-up-menu');
    if (process.platform === 'darwin') win.setVisibleOnAllWorkspaces(true, { visibleOnFullScreen: true });
    win.webContents.setUserAgent(`${win.webContents.getUserAgent()} JustWorkspaceDesktop/${app.getVersion()} JustWorkspaceQuick`);

    win.webContents.on('did-fail-load', (_e, code, _desc, url, isMainFrame) => {
      if (!isMainFrame || code === -3 || !isServerUrl(url)) return;
      this.showOffline();
    });
    win.webContents.on('did-navigate', (_e, url) => {
      if (!isServerUrl(url)) return;
      this.offline = false;
      // 세션이 끊겨 웹 로그인 화면이 떴다 — 앱 토큰으로 한 번 다시 연결한다
      if (new URL(url).pathname === '/login' && !this.relogged) {
        this.relogged = true;
        void this.load();
      }
    });
    win.webContents.on('did-start-navigation', (d) => {
      if (d.isMainFrame && !d.isSameDocument) this.webReady = false;
    });
    // 퀵런처 안에서 다른 곳으로 옮겨 가지 않는다 — 답 속 링크는 본문 창(워크스페이스 주소)이나 시스템 브라우저(https)로
    win.webContents.on('will-navigate', (e, url) => {
      if (isServerUrl(url) && new URL(url).pathname.startsWith(QUICK_PATH)) return;
      if (url === OFFLINE_URL) return;
      e.preventDefault();
      if (isServerUrl(url)) {
        const u = new URL(url);
        this.onOpenInApp?.(`${u.pathname}${u.search}${u.hash}`);
      } else if (url.startsWith('https://')) {
        void shell.openExternal(url);
      }
    });
    win.on('closed', () => {
      this.win = null;
      this.webReady = false;
    });
    this.win = win;
    void this.load();
    return win;
  }

  /** 서버 화면을 (다시) 로드한다 */
  async load(): Promise<void> {
    const win = this.win;
    if (!win || win.isDestroyed()) return;
    this.webReady = false;
    const t = await sessionTarget(QUICK_PATH);
    await win.webContents.loadURL(t.url, t.options).catch(() => this.showOffline());
  }

  private showOffline(): void {
    const win = this.win;
    if (!win || win.isDestroyed() || this.offline) return;
    this.offline = true;
    this.webReady = false;
    void win.loadFile(OFFLINE_FILE).catch(() => {});
  }

  /** 다시 연결 — 로컬 안내 화면의 버튼 */
  retry(): void {
    this.offline = false;
    this.relogged = false;
    void this.load();
  }

  /** 커서가 있는 화면 가운데 위쪽 */
  private place(): void {
    const win = this.win;
    if (!win || win.isDestroyed()) return;
    const d = screen.getDisplayNearestPoint(screen.getCursorScreenPoint());
    const { x, y, width } = d.workArea;
    win.setBounds({
      x: Math.round(x + (width - LAUNCHER_WIDTH) / 2),
      y: y + TOP_OFFSET,
      width: LAUNCHER_WIDTH,
      height: this.height,
    });
  }

  show(p: LauncherShow): void {
    const win = this.ensure();
    this.place();
    win.show();
    win.focus();
    if (this.webReady) win.webContents.send('jw-desktop:launcher-show', p);
    else this.pending = p;
  }

  hide(): void {
    if (this.win && !this.win.isDestroyed()) this.win.hide();
  }

  /** 단축키를 또 누르면 닫는다(표시되어 있고 포커스가 있을 때) */
  toggle(p: LauncherShow): void {
    if (this.win && !this.win.isDestroyed() && this.win.isVisible() && this.win.isFocused()) this.hide();
    else this.show(p);
  }

  /** 웹이 show 이벤트를 구독했다 — 쥐고 있던 것을 전송한다 */
  markReady(): void {
    this.webReady = true;
    const p = this.pending;
    this.pending = null;
    if (p && this.win && !this.win.isDestroyed()) this.win.webContents.send('jw-desktop:launcher-show', p);
  }

  /** 웹이 잰 카드 높이(+그림자 여백). 위치는 그대로 두고 아래로만 늘린다 */
  resize(h: number): void {
    if (!Number.isFinite(h)) return;
    this.height = Math.round(Math.min(MAX_H, Math.max(MIN_H, h)));
    const win = this.win;
    if (!win || win.isDestroyed()) return;
    const b = win.getBounds();
    win.setBounds({ ...b, width: LAUNCHER_WIDTH, height: this.height });
  }

  destroy(): void {
    const w = this.win;
    this.win = null;
    this.webReady = false;
    this.pending = null;
    if (w && !w.isDestroyed()) w.destroy();
  }
}
