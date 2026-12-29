// 메인 진입점(index.ts)의 로그인 상태 흐름 — 창·트레이·소켓은 모의 객체, 브로커·소유자 확인·동기화 설정은 실제 모듈
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { EventEmitter } from 'node:events';
import { mkdtempSync, rmSync, writeFileSync, existsSync, readFileSync, readdirSync } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const dir = mkdtempSync(path.join(os.tmpdir(), 'jw-main-'));
process.on('exit', () => rmSync(dir, { recursive: true, force: true }));
writeFileSync(path.join(dir, 'credentials.bin'), 'rt-A');
writeFileSync(path.join(dir, 'owner.json'), JSON.stringify({ userId: 'A' }));
writeFileSync(path.join(dir, 'sync.json'), JSON.stringify({ startWithOs: false, folders: [{ id: 'fa', name: 'fa', localPath: dir, remotePath: 'my/fa', state: 'idle', conflicts: 0 }] }));

const log = [];
const ipc = new Map();
const ready = Promise.withResolvers();
const app = Object.assign(new EventEmitter(), {
  getPath: () => dir, getVersion: () => '0', getName: () => 'jw', quit() {}, exit() {},
  requestSingleInstanceLock: () => true, whenReady: () => ready.promise,
});
const defaultSession = { webRequest: { onCompleted() {} }, registerPreloadScript() {}, setDisplayMediaRequestHandler() {} };
const mock = (id, exports) => { require.cache[require.resolve(id)] = { exports }; };
const anything = (extra) => new Proxy(extra, { get: (o, k) => (k in o ? o[k] : () => undefined) });
mock('electron', {
  app, session: { defaultSession }, shell: {}, dialog: {}, webContents: {}, screen: {}, globalShortcut: {}, clipboard: {},
  BrowserWindow: { fromWebContents: () => null },
  ipcMain: { handle: (n, f) => ipc.set(n, f), on: (n, f) => ipc.set(n, f), off() {} },
  safeStorage: {
    isAsyncEncryptionAvailable: async () => true,
    encryptStringAsync: async s => Buffer.from(s),
    decryptStringAsync: async b => ({ result: b.toString() }),
  },
});
const M = '../dist/main/';
class Shell {
  win = Object.assign(new EventEmitter(), {
    webContents: { once: (_n, f) => f(), send() {} }, isDestroyed: () => false, isMinimized: () => false, isVisible: () => true, show() {}, focus() {}, hide() {},
  });
  linked = false;
  viewId = 1;
  constructor() { log.push('shell'); }
  async mount() {}
  reload() { log.push('reload'); }
  destroy() { log.push('shell-destroy'); }
}
mock(`${M}windows/shell.js`, { ShellWindow: Shell });
mock(`${M}windows/login.js`, { createLoginWindow: () => { log.push('login'); return Object.assign(new EventEmitter(), { isDestroyed: () => false, isMinimized: () => false, show() {}, focus() {}, close() {} }); } });
mock(`${M}auth/webSession.js`, { clearWebSession: async () => { log.push('web-logout'); } });
mock(`${M}autostart.js`, { setAutoStart() {}, startedHidden: () => false });
mock(`${M}windows/toasts.js`, anything({ showToast: (t) => log.push(`toast:${t.title}`) }));
mock(`${M}quick/service.js`, { QuickService: class { setAvailable(v) { log.push(`quick:${v}`); } signedOut() {} registerIpc() {} async start() {} stop() {} current() { return null; } } });
mock(`${M}remote/host.js`, { RemoteHost: class { async start() { log.push('remote-start'); } async stop() {} async resetForNewOwner() { log.push('remote-reset'); } async setPrefs(p) { log.push('remote-set'); return p; } } });
for (const m of ['tray', 'windows/trayMenu', 'events', 'permissions', 'contextMenu', 'windows/meeting', 'windows/settings', 'windows/sharePicker', 'windows/shareBar', 'nativeAudio/ipc']) {
  mock(`${M}${m}.js`, anything({}));
}
mock('../native/remote-input.js', { load: () => null });

const requests = [];
let online = false;
let user = 'A';
let userinfo = async () => Response.json({ sub: user, name: user });
globalThis.fetch = async (url) => {
  const { pathname } = new URL(url);
  requests.push(pathname);
  if (!online) throw new TypeError('fetch failed');
  if (pathname === '/oauth/token') return online === 'reject' ? Response.json({ error: 'invalid_grant' }, { status: 400 }) : Response.json({ access_token: `at-${user}`, expires_in: 3600, refresh_token: `rt-${user}` });
  if (pathname === '/oauth/userinfo') return userinfo();
  if (pathname === '/api/platform/capabilities') return Response.json({ features: ['desktop.quick'] });
  if (pathname === '/api/ai/conversations') return Response.json({ conversations: [] });
  return new Response('', { status: 404 });
};
console.warn = () => {};

const until = async (fn, what) => {
  for (let i = 0; i < 400; i++) {
    if (fn()) return;
    await new Promise(r => setImmediate(r));
    await new Promise(r => realTimeout(r, 2));
  }
  assert.fail(`대기 시간 초과: ${what} — ${log.join(', ')}`);
};
const realTimeout = globalThis.setTimeout;
const cred = () => (existsSync(path.join(dir, 'credentials.bin')) ? readFileSync(path.join(dir, 'credentials.bin'), 'utf8') : null);
const owner = () => JSON.parse(readFileSync(path.join(dir, 'owner.json'), 'utf8')).userId;

test('로그인 상태 흐름', async (t) => {
  t.mock.timers.enable({ apis: ['setTimeout'] });
  require(`${M}index.js`);
  const { broker } = require(`${M}auth/broker.js`);

  await t.test('서버에 연결할 수 없는 상태로 시작: 로그인 창 대신 본문을 열고 로그인을 유지한다', async () => {
    ready.resolve();
    await until(() => log.includes('shell'), '본문');
    assert.ok(!log.includes('login'));
    assert.equal(cred(), 'rt-A');
  });

  await t.test('소유 계정을 확인하기 전에는 동기화 목록·원격 설정을 변경하지 않는다', async () => {
    await assert.rejects(ipc.get('sync:patch')(null, { startWithOs: true }), /확인하지 못했습니다/);
    await assert.rejects(ipc.get('sync:now')(null), /확인하지 못했습니다/);
    await assert.rejects(ipc.get('remote:patch')(null, { allowRemote: true }), /확인하지 못했습니다/);
    assert.ok(!log.includes('remote-set'));
  });

  await t.test('연결되면 로그인을 복원하고 본문을 다시 로드한다', async () => {
    t.mock.timers.tick(15_000); // 아직 오프라인 — 다시 예약
    await until(() => true, '');
    await new Promise(r => realTimeout(r, 30));
    online = true;
    t.mock.timers.tick(15_000);
    await until(() => log.includes('reload') && log.includes('remote-start'), '재연결');
    assert.equal(broker.state, 'signed-in');
    assert.ok(log.includes('quick:true'));
    assert.ok(!log.includes('remote-reset'));
    await ipc.get('remote:patch')(null, { allowRemote: true });
    assert.ok(log.includes('remote-set'));
  });

  await t.test('서버가 토큰을 거부하면(기기 해지) 본문 웹도 로그아웃하고 로그인 창을 연다', async () => {
    log.length = 0;
    online = 'reject';
    await assert.rejects(broker.refresh());
    await until(() => log.includes('login'), '로그인 창');
    assert.deepEqual(log.filter(x => /^(shell-destroy|web-logout|login)$/.test(x)), ['shell-destroy', 'web-logout', 'login']);
    assert.equal(cred(), null);
  });

  await t.test('확인하는 동안에는 트레이에서도 동기화하지 않고, 그동안 로그아웃한 결과를 다음 로그인에 적용하지 않는다', async () => {
    online = true;
    log.length = 0;
    const slow = Promise.withResolvers();
    let asked = 0;
    userinfo = () => { asked += 1; return slow.promise; };
    await broker.adopt('at-A', 3600, 'rt-A', '');
    await until(() => asked === 1, 'A 확인');
    requests.length = 0;
    ipc.get('tray:action')(null, 'sync');
    await new Promise(r => realTimeout(r, 30));
    assert.ok(!requests.some(p => p.startsWith('/api/files')), requests.join(', '));
    await broker.signOut();
    user = 'B';
    userinfo = async () => Response.json({ sub: 'B', name: 'B' });
    await broker.adopt('at-B', 3600, 'rt-B', '');
    slow.resolve(Response.json({ sub: 'A', name: 'A' }));
    await until(() => log.includes('remote-start'), 'B 시작');
    assert.ok(log.includes('remote-reset'));
    assert.equal(owner(), 'B');
    assert.deepEqual((await ipc.get('sync:load')()).folders, []);
    assert.ok(readdirSync(dir).some(n => n.startsWith('sync.json.prev-')));
  });
});
