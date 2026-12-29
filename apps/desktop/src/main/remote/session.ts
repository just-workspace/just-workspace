/**
 * 원격 데스크톱 호스트 세션 하나 — 동의를 받은 뒤 LiveKit 방에 화면을 송출하고, 뷰어 입력을 수신하여 주입한다.
 * 내 기기(host.ts)와 1회성 지원(support.ts)이 공용한다. 종료 경로는 하나(stop): 키 해제 → 창 닫기 → 서버에 종료 통지.
 */
import { BrowserWindow, clipboard, desktopCapturer, ipcMain, screen } from 'electron';
import type { EndWhy, LivekitInfo } from './api';
import { Injector, type InputAddon } from './inject';
import { encodeHost, MAX_CLIP, parseInput, type Rect } from './protocol';
import { qualityParams, type QualityMode } from './quality';
import { createRunner, remoteLog, showBar } from './windows';

export interface HostSessionOptions {
  sessionId: string;
  /** 1회성 지원에만 적용하는 종료·입력 정책 */
  support?: boolean;
  onConnected?: () => void;
  requester: string;
  livekit: LivekitInfo;
  addon: InputAddon | null;
  /** 서버에 종료를 통지한다(연결 끊기·창 닫힘·오류 모두). why 는 진단용 사유 */
  notifyEnd: (why: EndWhy) => Promise<void>;
  onClosed?: (reason: string) => void;
  /** 조작 가능 상태가 변경될 때(보안 화면·관리자 권한 창) — 지원 창 안내용 */
  onHostState?: (s: HostState) => void;
}

/** ok | secure_desktop(UAC·잠금 화면) | elevated_window(맨 앞 창이 관리자 권한이라 입력이 막힘, UIPI) */
export type HostState = 'ok' | 'secure_desktop' | 'elevated_window';

const MAX_W = 2560;
const MAX_H = 1600;
const FPS = 30;

export class HostSession {
  private runner: BrowserWindow | null = null;
  private closeBar: (() => void) | null = null;
  private injector: Injector;
  private displayIndex = 0;
  private switchSeq = 0;
  private switching: { seq: number; previous: number; target: number; timer: NodeJS.Timeout } | null = null;
  private sourceDisplays = new Map<string, string>();
  private pickedId: string | null = null;
  private noAddonSent = false;
  /** 지원자가 현재 방에 있으면 0, 없으면 입장·재입장 마감 시각 */
  private peerDeadline = 0;
  private timers: NodeJS.Timeout[] = [];
  private secure = false;
  private hostState: HostState = 'ok';
  /** 화면 캡처 방식 — normal(영상) | fallback(정지 화면 반복, 영상 캡처가 전부 실패한 PC) */
  private captureMode: 'normal' | 'fallback' = 'normal';
  private stopped = false;
  /** 뷰어가 선택한 화질(quality.ts) — 모니터를 변경해도 유지된다 */
  private quality: { m: QualityMode; vw: number; vh: number } = { m: 'auto', vw: 0, vh: 0 };
  private readonly onInput = (e: Electron.IpcMainEvent, payload: Uint8Array, from: string) => {
    if (e.sender !== this.runner?.webContents) return;
    if (from !== this.opts.livekit.peer_identity) return; // 상대 식별자(peer identity)에서 온 것만 허용
    this.handle(payload);
  };
  /** 러너가 보고한 마지막 오류(실패 사유로 서버에 송신한다) */
  private lastError = '';
  private readonly onRunnerState = (e: Electron.IpcMainEvent, s: string, detail?: unknown) => {
    if (e.sender !== this.runner?.webContents) return;
    // 러너가 재시작돼도 기존 입장·재입장 기한은 유지한다. 입장 중이었다면 재연결을 기다린다.
    if (this.opts.support && s === 'peer_present') { this.peerDeadline = 0; return; }
    if (this.opts.support && s === 'peer_absent') { this.peerDeadline = Date.now() + 60_000; return; }
    if (s === 'closed' && detail === 'peer_left' && this.opts.support) { void this.stop('peer_left'); return; }
    if (typeof detail === 'string' && detail) this.lastError = detail.slice(0, 300);
    if (s === 'connected') { this.applyQuality(); this.opts.onConnected?.(); return; }
    if (s === 'failed') {
      // 실패 사유 앞에 이 PC 의 화면 구성 진단을 덧붙인다(서버 감사 기록 client_detail, 300자)
      // 캡처가 중단된 경우 동일한 소스 조회로 종료까지 지연되지 않게 한다.
      if (detail === 'capture timeout') { void this.stop('runner_failed'); return; }
      void this.diagnose().then((d) => { this.lastError = `${d} | ${this.lastError}`.slice(0, 300); void this.stop('runner_failed'); });
      return;
    }
    if (s === 'closed') void this.stop('room_closed');
  };

  /**
   * 저화질 대체 캡처의 한 프레임 — 현재 송출 대상 모니터를 desktopCapturer 미리보기로 캡처한다.
   * 전원이 꺼진 외부 모니터가 연결되어 있으면 영상 캡처(DXGI 복제)는 모든 모니터에서 NotReadable 로 실패하지만,
   * 미리보기 경로는 정상적으로 캡처된다.
   */
  private readonly onFrame = async (e: Electron.IpcMainInvokeEvent) => {
    if (e.sender !== this.runner?.webContents || this.stopped) return null;
    try {
      const { w, h } = this.captureSize();
      const ds = this.displays();
      const d = ds[Math.min(this.switching?.target ?? this.displayIndex, ds.length - 1)];
      const src = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: w, height: h } });
      this.sourceDisplays = new Map(src.map(x => [x.id, x.display_id]));
      const s = src.find(x => d && x.display_id === String(d.id)) ?? src[0];
      if (!s || s.thumbnail.isEmpty()) return null;
      return { id: s.id, jpeg: new Uint8Array(s.thumbnail.toJPEG(80)) };
    } catch {
      return null;
    }
  };

  private readonly onMode = (e: Electron.IpcMainEvent, m: unknown, detail?: unknown) => {
    if (e.sender !== this.runner?.webContents) return;
    const mode = m === 'fallback' ? 'fallback' : 'normal';
    if (mode === this.captureMode) return;
    this.captureMode = mode;
    if (mode === 'fallback') {
      void this.diagnose().then((d) => remoteLog(`[session] 저화질 대체 캡처로 전환 — ${d} | ${String(detail ?? '').slice(0, 300)}`));
    } else {
      void remoteLog('[session] 영상 캡처 복구 — 원래 화질로 전환');
    }
    this.sendInfo();
    this.applyQuality();
  };

  /**
   * 캡처 실패 진단 — 모니터 수·크기·배율·주 모니터, 화면 소스 수, 작은 미리보기가 실제로 렌더링되는 소스 수.
   * 미리보기가 전부 비어 있으면 OS·보안 프로그램(화면 캡처 방지·DRM)이 캡처를 차단하는 경우, 일부만 비어 있으면 해당 모니터만의 문제.
   * 예: "displays 2 (2560x1440@1.5*, 1920x1080@1) sources 2 thumbs 1/2"
   */
  private async diagnose(): Promise<string> {
    try {
      const prim = screen.getPrimaryDisplay().id;
      const ds = this.displays().map(d => `${Math.round(d.size.width * d.scaleFactor)}x${Math.round(d.size.height * d.scaleFactor)}@${d.scaleFactor}${d.id === prim ? '*' : ''}`);
      const src = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 64, height: 36 } });
      const ok = src.filter(x => !x.thumbnail.isEmpty() && x.thumbnail.toBitmap().some(b => b !== 0)).length;
      // "키=값" 다수는 프런트 웹 방화벽(WAF)이 공격으로 판정하여 종료 보고 자체를 403 으로 차단할 수 있다 — 단어와 숫자로 기록한다
      return `displays ${ds.length} (${ds.join(', ')}) sources ${src.length} thumbs ${ok}/${src.length}`;
    } catch (e) {
      return `diag-fail ${e instanceof Error ? e.message : String(e)}`.slice(0, 80);
    }
  }

  constructor(private readonly opts: HostSessionOptions) {
    this.injector = new Injector(opts.addon, () => this.currentRect(), undefined, !!opts.support);
  }

  private displays(): Electron.Display[] {
    return screen.getAllDisplays();
  }

  /** 현재 송출 중인 모니터의 물리 픽셀 영역(SendInput 좌표계). Windows 는 DIP → 물리 변환 */
  private currentRect(): Rect {
    const ds = this.displays();
    const d = ds[Math.min(this.displayIndex, ds.length - 1)] ?? screen.getPrimaryDisplay();
    const b = process.platform === 'win32' ? screen.dipToScreenRect(null, d.bounds) : d.bounds;
    return { x: b.x, y: b.y, width: b.width, height: b.height };
  }

  /** 실제 캡처되는 화면 크기 — 모니터 물리 해상도를 MAX_W×MAX_H 이내로 비율을 유지하여 축소한 값 */
  private captureSize(): { w: number; h: number } {
    const r = this.currentRect();
    const k = Math.min(1, MAX_W / r.width, MAX_H / r.height);
    return { w: Math.round(r.width * k), h: Math.round(r.height * k) };
  }

  private applyQuality(): void {
    const view = this.quality.vw && this.quality.vh ? { w: this.quality.vw, h: this.quality.vh } : null;
    const q = qualityParams(this.quality.m, this.captureSize(), view);
    if (this.runner && !this.runner.isDestroyed()) this.runner.webContents.send('rd:runner:quality', q);
    void remoteLog(`[session] 화질 ${q.mode} ${q.maxBitrate / 1e6}Mbps ${q.fps}fps ÷${q.scale}`);
  }

  private finishSwitch(seq: number, index = -1): boolean {
    const pending = this.switching;
    if (!pending || pending.seq !== seq) return false;
    clearTimeout(pending.timer);
    this.switching = null;
    this.displayIndex = index < 0 ? pending.previous : index;
    this.sendInfo();
    this.applyQuality();
    return index >= 0;
  }

  private readonly onUsedSource = async (e: Electron.IpcMainInvokeEvent, id: unknown, seq: number) => {
    if (e.sender !== this.runner?.webContents) return false;
    // getDisplayMedia 경로로 잡힌 소스는 목록을 아직 안 받았을 수 있다 — 모르는 id 면 한 번 새로 받는다
    if (typeof id === 'string' && !this.sourceDisplays.has(id)) await this.sources().catch(() => []);
    // 설치판·지원판 공통(0.5.12): 러너가 실제로 잡은 소스의 디스플레이 id 로 입력 대상을 정한다.
    // 전환 요청(seq)은 확인될 때만 확정하고, 실패·만료면 원래 모니터로 되돌린다.
    const display = typeof id === 'string' ? this.sourceDisplays.get(id) : undefined;
    const i = this.displays().findIndex(d => String(d.id) === display);
    if (seq) return this.finishSwitch(seq, i);
    if (!this.switching && i >= 0 && i !== this.displayIndex) {
      // 선택한 모니터가 안 잡혀 러너가 다른 모니터로 대체 캡처했다 — 입력도 그 모니터로 맞춘다
      this.injector.releaseAll();
      this.displayIndex = i;
      void remoteLog(`[session] 다른 모니터로 대체 캡처 — ${i + 1}번`);
      this.sendInfo();
      this.applyQuality();
    }
    return i >= 0;
  };

  private async sources(): Promise<Electron.DesktopCapturerSource[]> {
    const src = await desktopCapturer.getSources({ types: ['screen'], thumbnailSize: { width: 0, height: 0 } });
    this.sourceDisplays = new Map(src.map(s => [s.id, s.display_id]));
    return src;
  }

  private async pickSource(): Promise<Electron.DesktopCapturerSource | null> {
    const ds = this.displays();
    const d = ds[Math.min(this.switching?.target ?? this.displayIndex, ds.length - 1)];
    const sources = await this.sources();
    return sources.find(s => d && s.display_id === String(d.id)) ?? sources[0] ?? null;
  }

  start(): void {
    ipcMain.on('rd:runner:input', this.onInput);
    ipcMain.on('rd:runner:state', this.onRunnerState);
    // 구 방식 캡처 폴백용 소스 id(러너 capture() 2·3단계)
    ipcMain.handle('rd:runner:source', async (e, picked: boolean) => {
      if (e.sender !== this.runner?.webContents) return null;
      return picked ? this.pickedId : (await this.pickSource())?.id ?? null;
    });
    // 선택한 모니터가 끝내 캡처되지 않으면 러너가 다른 모니터를 순차 시도한다(4단계) — 화면 소스 id 전체
    ipcMain.handle('rd:runner:sources', async (e) => {
      if (e.sender !== this.runner?.webContents) return [];
      return (await this.sources()).map(s => s.id);
    });
    // 러너가 실제로 캡처한 소스 — 다른 모니터로 대체된 경우 입력 좌표·모니터 표시를 해당 모니터에 맞춘다
    ipcMain.handle('rd:runner:used', this.onUsedSource);
    ipcMain.handle('rd:runner:frame', this.onFrame);
    ipcMain.on('rd:runner:mode', this.onMode);
    this.peerDeadline = this.opts.support ? Date.now() + 60_000 : 0;
    ipcMain.handle('rd:runner:init', (e) => (e.sender === this.runner?.webContents ? {
      ws_url: this.opts.livekit.ws_url, token: this.opts.livekit.token, peer: this.opts.livekit.peer_identity,
      maxWidth: MAX_W, maxHeight: MAX_H, fps: FPS,
      // 시험용: 영상 캡처를 건너뛰고 저화질 대체 캡처로 바로 연결(JW_RD_FORCE_FALLBACK=1)
      forceFallback: process.env.JW_RD_FORCE_FALLBACK === '1',
      peerDeadline: this.opts.support ? this.peerDeadline || Date.now() + 60_000 : 0,
    } : null));
    this.runner = createRunner(async () => {
      const source = await this.pickSource();
      this.pickedId = source?.id ?? null;
      return source;
    });
    this.runner.on('closed', () => { this.runner = null; void this.stop('runner_closed'); });
    /*
     * 러너 렌더러가 비정상 종료되면(시작 직후 CHECK 실패 0x80000003 사례) 세션이 "접속 중"에서 진행되지 않는다.
     * 두 번까지 러너 페이지를 다시 로드하고, 그 이후에도 종료되면 세션을 종료한다.
     */
    let crashes = 0;
    this.runner.webContents.on('render-process-gone', (_e, d) => {
      if (this.stopped || d.reason === 'clean-exit') return;
      if (this.opts.support && !this.peerDeadline) this.peerDeadline = Date.now() + 60_000;
      crashes += 1;
      if (crashes > 2) { this.lastError = `runner ${d.reason} ${d.exitCode}`; void this.stop('runner_crashed'); return; }
      void remoteLog(`[session] 러너 다시 띄움 ${crashes}/2`);
      setTimeout(() => { if (!this.stopped && this.runner && !this.runner.isDestroyed()) this.runner.webContents.reload(); }, 1000 * crashes);
    });
    this.closeBar = showBar(this.opts.requester, () => void this.stop('host_stop'));

    // 조작 가능 상태 감지 — 변경 시에만 뷰어·지원 창에 통지한다.
    //  · 보안 화면(UAC 동의 창·잠금): 캡처·주입 모두 불가
    //  · 관리자 권한 창이 최상위: 화면은 표시되지만 Windows(UIPI)가 입력을 알림 없이 폐기한다.
    //    이 프로그램을 관리자 권한으로 다시 실행해야 조작할 수 있다(지원 창의 [관리자 권한으로 다시 시작]).
    this.timers.push(setInterval(() => {
      const addon = this.opts.addon;
      this.secure = !!addon?.secureDesktop();
      const st: HostState = this.secure ? 'secure_desktop' : addon?.foregroundBlocked?.() ? 'elevated_window' : 'ok';
      if (st !== this.hostState) {
        this.hostState = st;
        void remoteLog(`[session] 조작 상태 ${st}`);
        // 차단된 채 눌려 있던 키·버튼이 풀리지 않고 남지 않게 정리
        if (st !== 'ok') this.injector.releaseAll(this.opts.support);
        else if (this.opts.support) this.injector.releaseAfterBlock();
        this.send({ t: 'state', s: st });
        this.opts.onHostState?.(st);
      }
    }, 1000));
    // 호스트 클립보드는 자동으로 송신하지 않는다 — 뷰어가 [클립보드 받기](clipreq)를 선택할 때만 송신한다(텍스트만, 길이 제한)
    // 연결 직후 및 주기적으로 화면 정보 송신
    this.timers.push(setInterval(() => this.sendInfo(), 10_000));
    setTimeout(() => this.sendInfo(), 1500);
  }

  private sendInfo(): void {
    const ds = this.displays();
    const r = this.currentRect();
    this.send({
      t: 'info', w: r.width, h: r.height, cur: this.displayIndex, q: this.quality.m,
      // 저화질 대체 캡처 중이면 뷰어가 안내를 표시한다(구버전 뷰어는 모르는 필드라 무시)
      ...(this.captureMode === 'fallback' ? { cap: 'low' } : {}),
      mons: ds.map((d, i) => ({ i, name: d.label || `${i + 1}`, w: Math.round(d.size.width * d.scaleFactor), h: Math.round(d.size.height * d.scaleFactor) })),
    });
  }

  private send(msg: unknown): void {
    if (this.runner && !this.runner.isDestroyed()) this.runner.webContents.send('rd:runner:send', encodeHost(msg));
  }

  private handle(payload: Uint8Array): void {
    const m = parseInput(payload instanceof Uint8Array ? payload : new Uint8Array(payload as ArrayBuffer));
    if (!m) { this.send({ t: 'err', code: 'bad' }); return; }
    if (this.switching && m.t !== 'q') return;
    if ((m.t === 'clip' || m.t === 'clipreq') && !this.injector.allow(m.t)) return;
    if (m.t === 'clip') {
      void clipboard.writeText(m.text).catch(() => {});
      return;
    }
    if (m.t === 'clipreq') {
      const requested = Date.now();
      void clipboard.readText().then((c) => {
        if (this.opts.support && Date.now() - requested > 10_000) return;
        if (c && c.length <= MAX_CLIP) this.send({ t: 'clip', text: c });
        else this.send({ t: 'err', code: c ? 'clip_too_long' : 'clip_empty' });
      }).catch(() => this.send({ t: 'err', code: 'clip_empty' }));
      return;
    }
    if (m.t === 'q') {
      if (!this.injector.allow('q')) return;
      this.quality = { m: m.m, vw: m.vw, vh: m.vh };
      this.applyQuality();
      this.send({ t: 'q', m: m.m });
      return;
    }
    if (m.t === 'mon') {
      if (m.i < this.displays().length && m.i !== this.displayIndex) {
        // 키·버튼을 해제하고, 러너가 새 모니터를 실제로 잡았다고 확인할 때까지 입력을 보류한다(설치판·지원판 공통).
        // 2초 안에 확인되지 않으면 원래 모니터·트랙으로 되돌린다.
        this.injector.releaseAll();
        const seq = ++this.switchSeq;
        const timer = setTimeout(() => this.finishSwitch(seq), 2000);
        this.switching = { seq, previous: this.displayIndex, target: m.i, timer };
        this.runner?.webContents.send('rd:runner:switch', { seq, deadline: Date.now() + 2000 });
      }
      return;
    }
    const r = this.injector.apply(m, this.secure);
    if (r === 'noaddon' && this.opts.support && !this.noAddonSent) {
      this.noAddonSent = true;
      this.send({ t: 'err', code: 'noaddon' });
    } else if (r === 'cad_unsupported') this.send({ t: 'err', code: 'cad_unsupported' });
    else if (r === 'secure') this.send({ t: 'state', s: 'secure_desktop' });
  }

  async stop(reason: string): Promise<void> {
    if (this.stopped) return;
    this.stopped = true;
    void remoteLog(`[session] 종료 ${reason}${this.lastError ? ` — ${this.lastError}` : ''}`);
    for (const t of this.timers) clearInterval(t);
    this.timers = [];
    if (this.switching) clearTimeout(this.switching.timer);
    this.switching = null;
    this.injector.releaseAll();
    ipcMain.removeListener('rd:runner:input', this.onInput);
    ipcMain.removeListener('rd:runner:state', this.onRunnerState);
    ipcMain.removeHandler('rd:runner:init');
    ipcMain.removeHandler('rd:runner:source');
    ipcMain.removeHandler('rd:runner:sources');
    ipcMain.removeHandler('rd:runner:used');
    ipcMain.removeHandler('rd:runner:frame');
    ipcMain.removeListener('rd:runner:mode', this.onMode);
    this.closeBar?.();
    this.closeBar = null;
    const r = this.runner;
    this.runner = null;
    if (r && !r.isDestroyed()) { r.webContents.send('rd:runner:stop'); setTimeout(() => { if (!r.isDestroyed()) r.destroy(); }, 500); }
    const why: EndWhy = { reason: reason.replace(/[^a-z_]/g, '_').slice(0, 40), ...(this.lastError ? { detail: this.lastError } : {}) };
    if (this.opts.support) this.opts.onClosed?.(reason);
    const report = this.opts.notifyEnd(why).catch((e) => console.warn('[remote] 종료 알림 실패', e));
    if (!this.opts.support) {
      await report;
      this.opts.onClosed?.(reason);
    }
  }

  get active(): boolean {
    return !this.stopped;
  }
}
