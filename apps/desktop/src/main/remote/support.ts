/**
 * 1회성 원격 지원(포터블 지원 프로그램) — 계정 없이 접속 코드를 발급받아 표시하고, 지원자(회원)가 코드를 입력하면 동의를 받아 연다.
 * 화면 순서: ① 코드 대기 → ② 요청 도착(동의 창은 별도로 최상위) → ③ 연결됨 → ④ 종료.
 *  - 코드는 5분·1회. 만료되면 [새 코드 받기]. 창을 닫으면 코드·세션 모두 무효(서버에 종료 통지).
 *  - 세션이 한 번 종료되면(거부 포함) 새 코드를 발급하지 않는다 — 재발급하려면 프로그램을 다시 실행한다.
 *  - 무인 재접속 없음: 본 프로그램이 실행 중이고 사용자가 [허용]한 경우에만 열린다.
 *  - 관리자 권한 창(관리자 명령 프롬프트 등)은 Windows UIPI 로 인해 일반 권한으로는 조작할 수 없다.
 *    [관리자 권한으로 다시 시작]은 UAC 승인을 받아 본 프로그램을 관리자 권한으로 새로 실행하고, 현재 코드·세션은 종료한다
 *    (새 프로그램이 새 코드를 발급받는다 — 지원자는 새 코드로 다시 접속한다).
 */
import { app, BrowserWindow, clipboard, ipcMain } from 'electron';
import { spawn } from 'node:child_process';
import path from 'node:path';
import { HttpError, RemoteApi, type Cred } from './api';
import type { InputAddon } from './inject';
import { type HostState, HostSession } from './session';
import { answerConsent, askConsent } from './windows';

/** 서버 지원 코드 유효 기간(plugins/remote-desktop service.CODE_TTL 과 같게) */
const CODE_TTL_MS = 5 * 60 * 1000;

export type SupportView =
  | { phase: 'server'; server: string; error?: string }
  | { phase: 'code'; code: string; expiresAt: string; org: string }
  | { phase: 'expired'; code: string }
  | { phase: 'pending'; code: string; requester: string; email: string; org: string; domain: string; timeoutS: number }
  | { phase: 'connecting'; requester: string }
  | { phase: 'active'; requester: string; email: string; startedAt: number }
  | { phase: 'ended'; reason: string; requester: string; durationS: number | null }
  | { phase: 'error'; message: string };

/** 화면 공통 부가 정보 — 관리자 권한 실행 여부, 조작 상태(연결 중), 재시작 승인 대기 */
export interface SupportExtra { canChangeServer: boolean; viewOnly: boolean; elevated: boolean; hostState: HostState; elevating: boolean; elevateError: string }

/**
 * 이 프로그램을 관리자 권한으로 새로 실행한다(UAC 승인 창은 Windows 가 표시한다).
 * 포터블 빌드는 임시 폴더에 압축을 풀어 실행하므로, 사용자가 실행한 원래 파일(PORTABLE_EXECUTABLE_FILE)을 실행한다.
 * 승인되면 true, 거부·실패면 false. PowerShell Start-Process -Verb RunAs 는 승인 후 즉시 반환한다.
 */
function launchElevated(): Promise<boolean> {
  if (process.platform !== 'win32') return Promise.resolve(false);
  const exe = process.env.PORTABLE_EXECUTABLE_FILE || process.execPath;
  return new Promise((resolve) => {
    const ps = spawn('powershell.exe', [
      '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass', '-Command',
      "try { Start-Process -FilePath $env:JW_SUPPORT_EXE -ArgumentList '--jw-elevated' -Verb RunAs -ErrorAction Stop; exit 0 } catch { exit 1 }",
    ], { windowsHide: true, env: { ...process.env, JW_SUPPORT_EXE: exe } });
    ps.on('error', () => resolve(false));
    ps.on('exit', (code) => resolve(code === 0));
  });
}

export class SupportController {
  private win: BrowserWindow | null = null;
  private api: RemoteApi | null = null;
  private cred: Cred | null = null;
  private org = '';
  private domain = '';
  private code = '';
  private finished = false;
  private session: HostSession | null = null;
  private polling = false;
  // 발급·종료가 겹치면 진행 중인 요청을 공유해 코드와 종료 보고를 잃지 않는다.
  private issuing: Promise<void> | null = null;
  private closing: Promise<void> | null = null;
  private ending: Promise<void> | null = null;
  private saveOnIssue = false;
  private view: SupportView;
  private hostState: HostState = 'ok';
  private elevating = false;
  private elevateError = '';

  constructor(
    private server: string,
    private readonly addon: InputAddon | null,
    private readonly saveServer: (s: string) => Promise<void>,
    private readonly baked = false,
  ) {
    this.view = server ? { phase: 'code', code: '', expiresAt: '', org: '' } : { phase: 'server', server: '' };
  }

  open(): BrowserWindow {
    this.win = new BrowserWindow({
      width: 420, height: 560, useContentSize: true, frame: false, resizable: false, maximizable: false, fullscreenable: false, show: false,
      title: '원격 지원', backgroundColor: '#1a1f27', autoHideMenuBar: true,
      webPreferences: { preload: path.join(__dirname, '../../preload/remote.js'), contextIsolation: true, nodeIntegration: false, sandbox: true },
    });
    ipcMain.handle('rd:support:view', (e) => (e.sender === this.win?.webContents ? this.payload() : null));
    ipcMain.on('rd:support:new-code', (e) => { if (e.sender === this.win?.webContents) void this.newCode(); });
    ipcMain.on('rd:support:answer', (e, allow: unknown) => {
      if (e.sender === this.win?.webContents && this.view.phase === 'pending') answerConsent(allow === true);
    });
    ipcMain.on('rd:support:stop', (e) => {
      if (e.sender !== this.win?.webContents) return;
      if (this.session) void this.session.stop('host_stop');
      else if (this.view.phase === 'connecting') {
        // 허용 응답이 오기 전에 끊어도 뒤늦은 응답으로 러너를 열지 않는다.
        this.ending = this.release();
        this.setView({ phase: 'ended', reason: 'host_stop', requester: this.view.requester, durationS: null });
      }
    });
    ipcMain.on('rd:support:set-server', (e, s: string) => { if (e.sender === this.win?.webContents) void this.setServer(s); });
    ipcMain.on('rd:support:change-server', (e) => {
      if (e.sender === this.win?.webContents && !this.baked && !this.issuing && this.view.phase === 'error') {
        this.setView({ phase: 'server', server: this.server });
      }
    });
    ipcMain.handle('rd:support:copy', async (e, s: unknown) => {
      if (e.sender !== this.win?.webContents || typeof s !== 'string' || !/^\d{9}$/.test(s)) return false;
      try { await clipboard.writeText(s); return true; } catch { return false; }
    });
    ipcMain.on('rd:support:close', (e) => { if (e.sender === this.win?.webContents) this.win?.close(); });
    ipcMain.on('rd:support:elevate', (e) => { if (e.sender === this.win?.webContents) void this.elevateRestart(); });
    this.win.on('close', () => { void this.shutdown(); });
    void this.win.loadFile(path.join(__dirname, '../../renderer/remote-support.html'));
    this.win.once('ready-to-show', () => this.win?.show());
    if (this.server) void this.newCode();
    return this.win;
  }

  private get elevated(): boolean {
    return !!this.addon?.elevated?.();
  }

  private payload(extraOnly = false): SupportView & SupportExtra & { extraOnly: boolean } {
    return {
      ...this.view, canChangeServer: !this.baked, viewOnly: !this.addon, elevated: this.elevated,
      hostState: this.hostState, elevating: this.elevating, elevateError: this.elevateError, extraOnly,
    };
  }

  /** 화면은 그대로 두고 부가 정보(SupportExtra)만 다시 전송한다 */
  private pushExtra(): void {
    if (this.win && !this.win.isDestroyed()) this.win.webContents.send('rd:support:view', this.payload(true));
  }

  private setView(v: SupportView): void {
    this.view = v;
    if (v.phase !== 'active' && v.phase !== 'connecting') this.hostState = 'ok';
    if (this.win && !this.win.isDestroyed()) this.win.webContents.send('rd:support:view', this.payload());
  }

  /** [관리자 권한으로 다시 시작] — 승인되면 지금 세션·코드를 종료하고 이 프로그램을 닫는다. 거부되면 그대로 유지한다 */
  private async elevateRestart(): Promise<void> {
    if (this.elevating || this.elevated || process.platform !== 'win32') return;
    this.elevating = true;
    this.elevateError = '';
    this.pushExtra();
    // 새로 뜰 관리자 권한 프로그램이 단일 실행 잠금에 막히지 않게 먼저 내려놓는다
    app.releaseSingleInstanceLock();
    const ok = await launchElevated();
    if (!ok) {
      if (!app.requestSingleInstanceLock()) {
        await this.shutdown();
        app.quit();
        return;
      }
      this.elevating = false;
      this.elevateError = '관리자 권한 실행이 취소되었습니다';
      this.pushExtra();
      return;
    }
    await this.session?.stop('elevate_restart');
    await this.shutdown();
    app.quit();
  }

  private async setServer(raw: string): Promise<void> {
    if (this.baked || this.issuing || this.view.phase !== 'server' || this.finished) return;
    let url: URL;
    try {
      url = new URL(raw.trim());
      if (url.protocol !== 'https:' && !(url.protocol === 'http:' && /^(localhost|127\.0\.0\.1)$/.test(url.hostname))) throw new Error('https');
    } catch {
      this.setView({ phase: 'server', server: raw, error: 'https:// 로 시작하는 워크스페이스 주소를 입력하십시오' });
      return;
    }
    this.server = url.origin;
    this.saveOnIssue = true;
    await this.newCode();
  }

  private async newCode(): Promise<void> {
    if (this.issuing || this.session?.active || this.finished || !this.server) return;
    this.issuing = this.issueCode();
    try { await this.issuing; } finally { this.issuing = null; }
  }

  private async issueCode(): Promise<void> {
    await this.release();
    if (this.finished) return;
    this.api = new RemoteApi(this.server);
    try {
      const r = await this.api.supportCode();
      this.cred = { kind: 'support', sessionId: r.session_id, secret: r.host_secret };
      if (this.finished) return; // 종료 중 도착한 코드는 shutdown 에서 폐기한다.
      if (this.saveOnIssue) {
        this.saveOnIssue = false;
        try { await this.saveServer(this.server); } catch { /* 저장할 수 없어도 발급한 코드는 유효하다. */ }
        if (this.finished) return;
      }
      this.org = r.org_name;
      this.domain = r.org_domain ?? '';
      this.code = r.code;
      // 남은 시간은 이 PC 시계 기준으로 다시 설정한다 — 서버 절대 시각을 그대로 쓰면 시계가 틀린 PC 에서 발급 즉시 '만료'로 보인다.
      // 서버 코드 유효 기간은 5분(CODE_TTL). 실제 만료 판정은 서버 expired 응답이 한다.
      this.setView({ phase: 'code', code: r.code, expiresAt: new Date(Date.now() + CODE_TTL_MS).toISOString(), org: r.org_name });
      void this.poll();
    } catch (e) {
      const msg = e instanceof HttpError
        ? (e.status === 429 ? '코드를 너무 자주 받았습니다. 잠시 후 다시 시도하십시오' : e.status === 404 || e.status === 403 ? '이 서버에서는 원격 지원을 사용할 수 없습니다' : e.message)
        : '서버에 연결하지 못했습니다';
      this.setView({ phase: 'error', message: msg });
    }
  }

  private async poll(): Promise<void> {
    if (this.polling) return;
    const initial = this.cred;
    this.polling = true;
    let since = 'waiting_code';
    try {
      while (this.cred && this.cred === initial && this.api) {
        const cred = this.cred;
        let r;
        try {
          r = await this.api.supportPoll(cred, 25, since);
        } catch (e) {
          if (cred !== this.cred) break;
          if (e instanceof HttpError && [401, 403, 404].includes(e.status)) {
            if (this.session) await this.session.stop('server_ended');
            else {
              this.cred = null;
              this.setView({ phase: 'error', message: '이 서버에서는 원격 지원을 쓸 수 없습니다' });
            }
            break;
          }
          await new Promise(res => setTimeout(res, 3000));
          continue;
        }
        if (cred !== this.cred) break; // 새 코드로 변경됨
        since = r.session.status;
        if (this.session) {
          // 활성 중에도 같은 롱폴링으로 서버 기한을 갱신하고 원격 종료를 받는다.
          if (since === 'active' && this.session.active) continue;
          await this.session.stop('server_ended');
          break;
        }
        if (r.session.status === 'pending') {
          const who = {
            requester: r.session.requester_name, email: r.session.requester_email ?? '',
            org: r.org_name ?? this.org, domain: r.org_domain ?? this.domain,
          };
          // 코드가 사용된 시점에 서버가 폐기했다 — 이후에는 종료 방식과 무관하게 새 코드를 발급하지 않는다
          this.finished = true;
          this.setView({ phase: 'pending', code: this.code, ...who, timeoutS: 30 });
          const allow = await askConsent({ ...who, kind: 'support', timeoutS: 30 });
          if (cred !== this.cred) break;
          if (allow) this.setView({ phase: 'connecting', requester: who.requester });
          let reason = allow ? 'failed' : 'denied';
          const d = await this.api.supportDecision(cred, allow).catch((e) => {
            if (allow && e instanceof HttpError && e.status === 409) reason = 'cancelled';
            return null;
          });
          if (cred !== this.cred) break;
          if (allow && d?.livekit && d.session?.status === 'active') {
            const api = this.api;
            const startedAt = Date.now();
            const peer = { requester: who.requester, email: who.email, startedAt };
            this.session = new HostSession({
              support: true,
              onConnected: () => {
                if (this.view.phase === 'connecting') this.setView({ phase: 'active', ...peer });
              },
              sessionId: cred.kind === 'support' ? cred.sessionId : '', requester: who.requester, livekit: d.livekit, addon: this.addon,
              // 사유를 포함한 보고가 차단되어도(웹 방화벽 등) 세션은 종료되어야 한다 — 실패 시 사유 없이 재시도
              notifyEnd: async (why) => {
                if (why.reason === 'server_ended') return;
                this.ending = api.supportEnd(cred, why).catch(() => api.supportEnd(cred)).then(() => {}, () => {});
                await this.ending;
              },
              onHostState: (s) => { this.hostState = s; this.pushExtra(); },
              onClosed: (reason) => {
                this.session = null;
                this.cred = null;
                this.setView({ phase: 'ended', reason, requester: who.requester, durationS: Math.round((Date.now() - startedAt) / 1000) });
              },
            });
            this.session.start();
            since = 'active';
            continue;
          } else {
            if (allow) this.ending = this.api.supportEnd(cred, { reason }).then(() => {}, () => {});
            this.cred = null;
            this.setView({ phase: 'ended', reason, requester: who.requester, durationS: null });
            await this.ending;
          }
          break;
        }
        if (r.session.status === 'expired' || r.session.status === 'ended' || r.session.status === 'denied') {
          this.cred = null;
          this.setView({ phase: 'expired', code: this.code });
          break;
        }
      }
    } finally {
      this.polling = false;
      if (this.cred && this.cred !== initial) void this.poll();
    }
  }

  /** 현재 코드·세션을 서버에서 무효화 */
  private async release(): Promise<void> {
    const cred = this.cred;
    this.cred = null;
    if (cred && this.api) await this.api.supportEnd(cred).catch(() => {});
  }

  shutdown(): Promise<void> {
    answerConsent(false);
    this.finished = true;
    return this.closing ??= this.finishShutdown();
  }

  private async finishShutdown(): Promise<void> {
    if (this.session) await this.session.stop('host_closed');
    if (this.issuing) await this.issuing;
    await this.release();
    await this.ending;
  }
}
