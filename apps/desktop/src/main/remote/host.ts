/**
 * 내 기기 원격 접속(호스트) — 서버에 원격 데스크톱 플러그인이 활성화된 경우에만 동작한다.
 *
 *  - 설정(이 기기 한정): allowRemote(원격 접속 허용), unattended(무인 접속). userData/remote.json
 *  - 호스트 비밀은 OS 자격 증명 저장소(safeStorage)로 암호화하여 userData/remote-host.bin 에 저장한다.
 *  - allowRemote 가 활성화되면 기기를 등록하고(비밀 발급) 서버 롱폴링을 수행한다. 요청 수신 시:
 *      · 무인 접속: 서버가 auto_allow(소유자 본인 요청 + 서버 설정) 이고 이 기기 설정도 활성화된 경우에만 동의 창 없이 연다
 *      · 그 외: 동의 창(요청자 이름, 30초)
 *  - 동시 세션은 하나만 허용. 진행 중이면 새 요청은 거부한다.
 *  - 설치본 식별자(userData/remote-install-id, 최초 실행 시 생성한 UUID)를 등록 시 전송하여 같은 호스트 이름의 PC 와 구별한다.
 *  - 기기가 해지되면(401 이후 재등록이 409 device_revoked) 자동으로 재등록하지 않고 원격 접속 허용을 비활성화한다.
 *    사용자가 설정에서 다시 활성화할 때만 reenable 로 새로 등록한다.
 */
import { app, safeStorage } from 'electron';
import { randomUUID } from 'node:crypto';
import { promises as fs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';
import { HttpError, pluginEnabled, RemoteApi, type Cred, type SessionOut } from './api';
import type { InputAddon } from './inject';
import { osName } from './os-name';
import { HostSession } from './session';
import { answerConsent, askConsent } from './windows';

export interface RemotePrefs { allowRemote: boolean; unattended: boolean }
export interface RemoteStatus extends RemotePrefs { available: boolean; registered: boolean; inSession: boolean; deviceName: string }
export interface RemoteLogRow { requester: string; email: string; kind: 'device' | 'support'; status: string; when: string | null; durationS: number | null }

const PREFS = () => path.join(app.getPath('userData'), 'remote.json');
const CRED = () => path.join(app.getPath('userData'), 'remote-host.bin');
const INSTALL_ID = () => path.join(app.getPath('userData'), 'remote-install-id');

/** 설치본 식별자 — 없으면 생성하여 저장한다. 파일을 기록할 수 없으면 빈 값(구버전 방식: 이름으로 식별) */
async function installId(): Promise<string> {
  try {
    const v = (await fs.readFile(INSTALL_ID(), 'utf8')).trim();
    if (/^[A-Za-z0-9-]{8,64}$/.test(v)) return v;
  } catch { /* 처음 */ }
  const v = randomUUID();
  try { await fs.writeFile(INSTALL_ID(), v, { mode: 0o600 }); return v; } catch { return ''; }
}

async function loadPrefs(): Promise<RemotePrefs> {
  try {
    const j = JSON.parse(await fs.readFile(PREFS(), 'utf8'));
    return { allowRemote: j.allowRemote === true, unattended: j.unattended === true };
  } catch {
    return { allowRemote: false, unattended: false };
  }
}

async function savePrefs(p: RemotePrefs): Promise<void> {
  await fs.writeFile(PREFS(), JSON.stringify(p), { mode: 0o600 });
}

async function loadCred(): Promise<{ deviceId: string; secret: string } | null> {
  try {
    const buf = await fs.readFile(CRED());
    const { result } = await safeStorage.decryptStringAsync(buf);
    const j = JSON.parse(result);
    return typeof j.deviceId === 'string' && typeof j.secret === 'string' ? j : null;
  } catch {
    return null;
  }
}

async function saveCred(c: { deviceId: string; secret: string }): Promise<void> {
  if (!(await safeStorage.isAsyncEncryptionAvailable())) throw new Error('OS 자격 증명 저장소를 사용할 수 없어 원격 접속을 활성화할 수 없습니다');
  await fs.writeFile(CRED(), await safeStorage.encryptStringAsync(JSON.stringify(c)), { mode: 0o600 });
}

export class RemoteHost {
  private api: RemoteApi;
  private prefs: RemotePrefs = { allowRemote: false, unattended: false };
  private cred: { deviceId: string; secret: string } | null = null;
  private available = false;
  private loop: Promise<void> | null = null;
  private running = false;
  /** 시작·정지 세대. 정지(로그아웃·해지·끔) 때 올려, 그 전에 시작된 롱폴링·동의·승인 응답을 무효로 만든다 */
  private gen = 0;
  private session: HostSession | null = null;
  private deciding = new Set<string>();
  /** 동의 창에 표시 중인 요청 */
  private asking: string | null = null;
  /** 사용자가 원격 허용을 직접 켠 횟수 — 자동 재등록이 받은 409 로 그 결정을 덮어쓰지 않게 비교한다 */
  private enableSeq = 0;
  private org = { name: '', domain: '' };
  private name = '';

  constructor(private readonly serverUrl: string, private readonly token: () => Promise<string>, private readonly addon: InputAddon | null,
              private readonly deviceName: () => string = () => os.hostname()) {
    this.api = new RemoteApi(serverUrl);
  }

  /** 로그인 직후·앱 시작 시 — 플러그인 유무를 확인하고 설정에 따라 활성화한다 */
  async start(): Promise<void> {
    const g = this.gen;
    const [prefs, cred] = [await loadPrefs(), await loadCred()];
    if (g !== this.gen) return;  // 읽는 동안 로그아웃·계정 전환 — 이전 사용자의 자격을 복원하지 않는다
    this.prefs = prefs;
    this.cred = cred;
    const available = await pluginEnabled(this.serverUrl, this.token);
    if (g !== this.gen) return;  // 확인하는 동안 로그아웃하였다
    this.available = available;
    if (this.available && this.prefs.allowRemote) await this.goOnline();
  }

  /** 로그아웃 — 루프를 중지하고 진행 중인 세션을 종료한다(등록·비밀은 유지한다) */
  async stop(): Promise<void> {
    this.halt();
    await this.session?.stop('signed_out');
  }

  /** 루프를 중지하고 세대를 올린다 — 이미 날아간 요청의 늦은 응답은 버려진다 */
  private halt(): void {
    this.gen++;
    this.running = false;
    this.dismissConsent();
  }

  private dismissConsent(): void {
    if (!this.asking) return;
    this.asking = null;
    answerConsent(false);
  }

  /**
   * 이 PC 에 다른 워크스페이스 계정으로 로그인했다 — 이전 사용자의 기기 자격·원격 허용·무인 접속을 이어 사용하지 않는다.
   * 서버의 이전 사용자 기기 행은 그대로 유지한다(해당 사용자의 내 기기 목록에서 해지할 수 있다). 새 사용자가 설정에서
   * 원격 접속 허용을 활성화하면 자기 기기로 새로 등록된다.
   */
  async resetForNewOwner(): Promise<void> {
    this.halt();
    await this.session?.stop('signed_out');
    this.cred = null;
    this.name = '';
    await fs.rm(CRED(), { force: true });
    this.prefs = { allowRemote: false, unattended: false };
    await savePrefs(this.prefs);
  }

  async status(): Promise<RemoteStatus> {
    return { ...this.prefs, available: this.available, registered: !!this.cred, inSession: !!this.session?.active, deviceName: this.name || this.deviceName() };
  }

  /** 기기 이름 변경(내 기기 목록·동의 창에 표시되는 이름) */
  async rename(name: string): Promise<RemoteStatus> {
    const n = name.trim().slice(0, 100);
    if (!n) throw new Error('기기 이름을 입력하십시오');
    if (!this.cred) throw new Error('아직 등록되지 않은 기기입니다. 원격 접속 허용을 먼저 활성화하십시오');
    const r = await this.api.patchDevice(this.token, this.cred.deviceId, { name: n });
    this.name = r.device.name;
    return this.status();
  }

  /** 최근 접속 기록(서버, 소유자만) */
  async recent(limit = 3): Promise<RemoteLogRow[]> {
    if (!this.cred) return [];
    const r = await this.api.deviceSessions(this.token, this.cred.deviceId, limit);
    return r.sessions.map(s => ({
      requester: s.requester_name, email: s.requester_email ?? '', kind: s.kind, status: s.status,
      when: s.created_at ?? s.started_at ?? null, durationS: s.duration_s ?? null,
    }));
  }

  /** 등록 해지 — 서버에서 삭제하고(키 폐기) 이 PC의 비밀·설정도 삭제한다. 재사용하려면 신규 등록 필요 */
  async unregister(): Promise<RemoteStatus> {
    this.halt();
    await this.session?.stop('device_revoked');
    if (this.cred) {
      try { await this.api.deleteDevice(this.token, this.cred.deviceId); } catch (e) {
        if (!(e instanceof HttpError && e.status === 404)) throw e;
      }
    }
    this.cred = null;
    this.name = '';
    await fs.rm(CRED(), { force: true });
    this.prefs = { allowRemote: false, unattended: false };
    await savePrefs(this.prefs);
    return this.status();
  }

  async setPrefs(p: Partial<RemotePrefs>): Promise<RemoteStatus> {
    const g = this.gen;
    if (!this.available) this.available = await pluginEnabled(this.serverUrl, this.token);
    if (!this.available || g !== this.gen) return this.status();
    if (p.allowRemote) this.enableSeq++;  // 사용자가 직접 활성화하였다 — 진행 중인 자동 재등록의 409 가 이 결정을 되돌리지 않게
    this.prefs = { ...this.prefs, ...p };
    if (!this.prefs.allowRemote) this.prefs.unattended = false;
    await savePrefs(this.prefs);
    if (this.prefs.allowRemote) {
      // 가진 자격이 아직 유효한지 먼저 확인한다(해지 직후 낡은 자격이면 삭제하고 새로 등록)
      if (this.cred && !(await this.pushDevicePrefs())) await this.dropCred(this.cred.secret);
      if (g === this.gen) await this.goOnline(true);  // 사용자가 직접 켬 — 해지된 기기여도 새로 등록한다
    } else {
      this.halt();
      await this.session?.stop('host_disabled');
      if (this.cred) await this.pushDevicePrefs();
    }
    return this.status();
  }

  /** 서버 기기 설정을 앱 설정에 맞춘다. 기기가 없거나 해지되었으면(404) false */
  private async pushDevicePrefs(): Promise<boolean> {
    if (!this.cred) return false;
    try {
      await this.api.patchDevice(this.token, this.cred.deviceId, { allow_remote: this.prefs.allowRemote, unattended: this.prefs.unattended });
      return true;
    } catch (e) {
      if (e instanceof HttpError && e.status === 404) return false;
      console.warn('[remote] 기기 설정 반영 실패', e);
      return true;
    }
  }

  /** 자격을 삭제한다. 그 사이 다른 경로가 새 자격을 받았으면(비밀이 다르면) 건드리지 않는다 */
  private async dropCred(secret: string): Promise<void> {
    if (!this.cred || this.cred.secret !== secret) return;
    this.cred = null;
    await fs.rm(CRED(), { force: true });
  }

  /** reenable = 사용자가 직접 원격 허용을 켰을 때만 참. 자동 재등록(앱 시작·401 뒤)은 해지된 기기를 되살리지 않는다 */
  private async ensureRegistered(reenable = false): Promise<boolean> {
    if (this.cred) return true;
    const g = this.gen;
    const seq = this.enableSeq;
    let mine = '';
    try {
      const r = await this.api.register(this.token, this.deviceName(), process.platform, osName(), await installId(), reenable);
      // 등록하는 동안 로그아웃·해지·계정 전환이 있었다 — 이전 계정의 자격을 저장하지 않는다
      if (g !== this.gen) return false;
      mine = r.host_secret;
      this.cred = { deviceId: r.device.id, secret: r.host_secret };
      this.name = r.device.name;
      await saveCred(this.cred);
      if (this.cred?.secret !== mine) {
        // 저장하는 동안 해지·계정 전환으로 자격이 삭제되었다 — 방금 기록한 파일도 제거한다
        if (!this.cred) await fs.rm(CRED(), { force: true });
        return false;
      }
      await this.api.patchDevice(this.token, this.cred.deviceId, { allow_remote: this.prefs.allowRemote, unattended: this.prefs.unattended });
      return true;
    } catch (e) {
      console.warn('[remote] 기기 등록 실패', e);
      // 이 호출이 받은 자격만 삭제한다 — 그 사이 다른 경로(사용자가 직접 켬)가 받은 자격은 유지한다
      if (mine && this.cred?.secret === mine) this.cred = null;
      if (e instanceof HttpError && e.status === 409 && e.code === 'device_revoked' && !reenable && seq === this.enableSeq) {
        // 서버에서 해지된 기기 — 원격 허용을 비활성화한다(사용자가 다시 활성화하면 새로 등록).
        // 그 사이 사용자가 직접 활성화하였으면(enableSeq 증가) 그 결정이 우선이므로 끄지 않는다
        this.prefs = { allowRemote: false, unattended: false };
        await savePrefs(this.prefs).catch(() => {});
      }
      return false;
    }
  }

  private async goOnline(reenable = false): Promise<void> {
    const g = this.gen;
    if (!(await this.ensureRegistered(reenable))) return;
    if (this.running || g !== this.gen) return;
    this.running = true;
    const loop: Promise<void> = this.pollLoop(this.gen).finally(() => { if (this.loop === loop) this.loop = null; });
    this.loop = loop;
  }

  private hostCred(): Cred | null {
    return this.cred ? { kind: 'host', deviceId: this.cred.deviceId, secret: this.cred.secret } : null;
  }

  private async pollLoop(g: number): Promise<void> {
    let known = '';
    let backoff = 1000;
    while (this.running && g === this.gen) {
      const cred = this.hostCred();
      if (!cred || !this.cred) break;
      const secret = this.cred.secret;
      try {
        const r = await this.api.hostPoll(cred, 25, known);
        if (g !== this.gen) break;  // 기다리는 사이 정지되었다 — 이 응답의 요청은 처리하지 않는다
        backoff = 1000;
        this.name = r.device.name || this.name;
        this.org = { name: r.org_name ?? this.org.name, domain: r.org_domain ?? this.org.domain };
        known = r.sessions.map(s => `${s.id}:${s.status}`).join(',');
        // 서버가 종료한 세션(관리자 종료·만료·같은 요청자의 재접속)이면 여기서도 종료한다. 새 요청보다 먼저 처리한다 —
        // 나중에 처리하면 재접속 요청이 "이미 진행 중" 으로 거부된다
        if (this.session?.active && !r.sessions.some(s => s.status === 'active')) {
          await this.session.stop('server_ended');
          if (g !== this.gen) break;
        }
        // 동의 창의 요청이 취소되었거나 같은 요청자의 새 요청으로 대체되었다 — 이전 창을 닫아야 새 요청의 창이 표시된다
        if (this.asking && !r.sessions.some(s => s.id === this.asking && s.status === 'pending')) this.dismissConsent();
        for (const s of r.sessions) if (s.status === 'pending') void this.onRequest(cred, s, g);
      } catch (e) {
        if (g !== this.gen) break;  // 이미 정지되었다 — 다시 등록하거나 다음 세대의 상태를 변경하지 않는다
        if (e instanceof HttpError && (e.status === 401 || e.status === 404)) {
          // 비밀이 변경되었거나 기기가 해지됨 → 재등록(그동안 사용자가 다시 켜서 새 자격을 발급받았으면 해당 자격을 사용한다)
          await this.dropCred(secret);
          const registered = await this.ensureRegistered();
          if (g !== this.gen) break;
          if (!registered && !this.cred) { this.running = false; await this.session?.stop('device_revoked'); break; }
        } else if (e instanceof HttpError && e.status === 403) {
          // 플러그인이 비활성화되었거나 소유자가 권한을 상실함 — 진행 중인 세션도 종료한다(서버에서도 종료된 상태이다)
          this.available = false;
          this.running = false;
          await this.session?.stop('module_disabled');
          break;
        }
        await new Promise(res => setTimeout(res, backoff));
        backoff = Math.min(backoff * 2, 30_000);
      }
    }
  }

  private async onRequest(cred: Cred, s: SessionOut, g: number): Promise<void> {
    if (this.deciding.has(s.id)) return;
    this.deciding.add(s.id);
    try {
      let allow: boolean;
      if (this.session?.active) allow = false;
      else if (s.auto_allow && this.prefs.unattended) allow = true;
      else {
        this.asking = s.id;
        allow = await askConsent({
          requester: s.requester_name, email: s.requester_email ?? '', org: this.org.name, domain: this.org.domain, kind: 'device', timeoutS: 30,
        });
        if (this.asking === s.id) this.asking = null;
      }
      // 동의 창을 기다리는 사이 로그아웃·끔·해지되었으면 승인하지 않는다
      if (g !== this.gen || !this.running) allow = false;
      const r = await this.api.hostDecision(cred, s.id, allow);
      if (allow && g !== this.gen) {
        // 승인 응답이 오는 사이 정지되었다 — 열린 세션을 바로 닫는다
        await this.api.hostEnd(cred, s.id, { reason: 'signed_out' }).catch(() => {});
        return;
      }
      if (allow && r.livekit && r.session.status === 'active') {
        this.session = new HostSession({
          sessionId: s.id, requester: s.requester_name, livekit: r.livekit, addon: this.addon,
          notifyEnd: async (why) => { await this.api.hostEnd(cred, s.id, why).catch(() => this.api.hostEnd(cred, s.id)).catch(() => {}); },
          onClosed: () => { this.session = null; },
        });
        this.session.start();
      }
    } catch (e) {
      console.warn('[remote] 요청 처리 실패', e);
    } finally {
      this.deciding.delete(s.id);
    }
  }
}
