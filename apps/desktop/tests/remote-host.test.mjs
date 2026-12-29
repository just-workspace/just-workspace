// 내 기기 원격 접속(호스트) — 로그아웃·계정 전환·해지·재접속이 진행 중인 요청과 겹치는 경우
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { access, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const app = { getPath() {} };
const safeStorage = {
  isAsyncEncryptionAvailable: async () => true,
  encryptStringAsync: async s => Buffer.from(s),
  decryptStringAsync: async b => ({ result: b.toString() }),
};
require.cache[require.resolve('electron')] = { exports: { app, safeStorage } };
const { RemoteHost } = require('../dist/main/remote/host.js');
const { RemoteApi, HttpError } = require('../dist/main/remote/api.js');
const windows = require('../dist/main/remote/windows.js');
const sessionMod = require('../dist/main/remote/session.js');

const until = async (fn, what) => {
  for (let i = 0; i < 400; i++) {
    if (fn()) return;
    await new Promise(r => setTimeout(r, 5));
  }
  assert.fail(`대기 시간 초과: ${what}`);
};
const exists = p => access(p).then(() => true, () => false);

async function setup(t, { prefs = { allowRemote: true, unattended: false } } = {}) {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'jw-host-'));
  t.mock.method(console, 'warn', () => {});
  t.mock.method(app, 'getPath', () => dir);
  await writeFile(path.join(dir, 'remote.json'), JSON.stringify(prefs));
  // 플러그인 사용 여부 조회
  t.mock.method(globalThis, 'fetch', async () => Response.json({ modules: [{ id: 'remote-desktop', enabled: true }] }));
  const polls = [];
  const sessions = [];
  const decisions = [];
  const m = {
    register: t.mock.method(RemoteApi.prototype, 'register', async () => ({ device: { id: 'dev1', name: 'PC' }, host_secret: 'sec1' })),
    patch: t.mock.method(RemoteApi.prototype, 'patchDevice', async () => ({ device: { name: 'PC' } })),
    poll: t.mock.method(RemoteApi.prototype, 'hostPoll', (cred) => {
      const p = Promise.withResolvers();
      polls.push({ ...p, cred });
      return p.promise;
    }),
    decide: t.mock.method(RemoteApi.prototype, 'hostDecision', async (_c, id, allow) => {
      decisions.push([id, allow]);
      return allow ? { session: { id, status: 'active' }, livekit: { peer_identity: 'v' } } : { session: { id, status: 'denied' } };
    }),
    end: t.mock.method(RemoteApi.prototype, 'hostEnd', async () => ({})),
  };
  const RealSession = sessionMod.HostSession;
  t.after(() => { sessionMod.HostSession = RealSession; });
  sessionMod.HostSession = class {
    constructor(opts) { this.opts = opts; this.active = false; sessions.push(this); }
    start() { this.active = true; }
    async stop(reason) {
      if (!this.active) return;
      this.active = false;
      this.reason = reason;
      await this.opts.notifyEnd({ reason });
      this.opts.onClosed(reason);
    }
  };
  const host = new RemoteHost('http://127.0.0.1:1', async () => 'token', null, () => 'PC');
  t.after(async () => {
    const stopped = host.stop();
    for (const p of polls) p.reject(new HttpError(403, 'end'));
    await stopped;
    await rm(dir, { recursive: true, force: true, maxRetries: 5 });
  });
  const reply = (list) => polls.at(-1).resolve({ device: { name: 'PC' }, sessions: list });
  const pending = (id, extra = {}) => ({ id, status: 'pending', requester_name: '요청자', auto_allow: false, ...extra });
  return { dir, host, m, polls, sessions, decisions, reply, pending };
}

test('등록 응답을 기다리는 동안 로그아웃하면 온라인이 되지 않고 자격도 저장하지 않는다', async t => {
  const { dir, host, m, polls } = await setup(t);
  const reg = Promise.withResolvers();
  m.register.mock.mockImplementation(() => reg.promise);
  const started = host.start();
  await until(() => m.register.mock.callCount() === 1, '등록 요청');
  await host.stop();
  reg.resolve({ device: { id: 'dev1', name: 'PC' }, host_secret: 'sec1' });
  await started;
  await new Promise(r => setTimeout(r, 20));
  assert.equal(polls.length, 0);
  assert.equal(await exists(path.join(dir, 'remote-host.bin')), false);
});

test('동의 창을 표시하는 동안 로그아웃하면 허용을 눌러도 승인하지 않는다', async t => {
  const { host, polls, decisions, reply, pending, sessions } = await setup(t);
  const consent = Promise.withResolvers();
  const ask = t.mock.method(windows, 'askConsent', () => consent.promise);
  await host.start();
  reply([pending('s1')]);
  await until(() => ask.mock.callCount() === 1, '동의 창');
  await host.stop();
  consent.resolve(true);
  await until(() => decisions.length === 1, '응답 전송');
  assert.deepEqual(decisions, [['s1', false]]);
  assert.equal(sessions.length, 0);
  assert.ok(polls.length <= 2);
});

test('무인 접속은 서버의 표시와 이 기기의 설정이 모두 있을 때만 동의 창 없이 연다', async t => {
  const { host, decisions, reply, pending } = await setup(t);
  const ask = t.mock.method(windows, 'askConsent', async () => false);
  await host.start();
  reply([pending('s1', { auto_allow: true })]);
  await until(() => decisions.length === 1, '응답 전송');
  assert.equal(ask.mock.callCount(), 1);
  assert.deepEqual(decisions, [['s1', false]]);
});

test('같은 요청자의 재접속: 서버가 종료한 이전 세션을 먼저 종료하고 새 요청을 허용한다', async t => {
  const { host, polls, decisions, sessions, reply, pending } = await setup(t, { prefs: { allowRemote: true, unattended: true } });
  await host.start();
  reply([pending('s1', { auto_allow: true })]);
  await until(() => sessions.length === 1 && polls.length === 2, '첫 세션');
  // 서버: s1 은 replaced 로 종료되었고 s2 가 대기 중이다
  reply([pending('s2', { auto_allow: true })]);
  await until(() => decisions.length === 2, '두 번째 응답');
  assert.deepEqual(decisions, [['s1', true], ['s2', true]]);
  await until(() => sessions.length === 2, '두 번째 세션');
  assert.equal(sessions[0].reason, 'server_ended');
  assert.equal(sessions[1].active, true);
});

test('해지된 기기는 자동으로 재등록하지 않고 원격 허용을 끄며, 사용자가 켤 때만 다시 등록한다', async t => {
  const { dir, host, m, polls } = await setup(t);
  await host.start();
  assert.equal(m.register.mock.calls[0].arguments[5], false);
  m.register.mock.mockImplementation(async (...a) => {
    if (!a[5]) throw new HttpError(409, '해지된 기기', 'device_revoked');
    return { device: { id: 'dev2', name: 'PC' }, host_secret: 'sec2' };
  });
  polls.at(-1).reject(new HttpError(401, '기기 인증 실패'));
  await until(() => m.register.mock.callCount() === 2, '재등록 시도');
  await until(() => host.prefs.allowRemote === false, '원격 허용 해제');
  assert.deepEqual(JSON.parse(await readFile(path.join(dir, 'remote.json'), 'utf8')), { allowRemote: false, unattended: false });
  assert.equal(polls.length, 1);
  await host.setPrefs({ allowRemote: true });
  assert.equal(m.register.mock.calls[2].arguments[5], true);
  // 같은 설치본 식별자를 사용한다
  assert.equal(m.register.mock.calls[2].arguments[4], m.register.mock.calls[0].arguments[4]);
  assert.match(m.register.mock.calls[0].arguments[4], /^[0-9a-f-]{36}$/);
  await until(() => polls.length === 2, '다시 온라인');
});

test('다른 계정으로 전환하면 기기 자격과 원격 허용·무인 접속을 삭제한다', async t => {
  const { dir, host } = await setup(t, { prefs: { allowRemote: true, unattended: true } });
  await host.start();
  assert.equal(await exists(path.join(dir, 'remote-host.bin')), true);
  await host.resetForNewOwner();
  assert.equal(await exists(path.join(dir, 'remote-host.bin')), false);
  const s = await host.status();
  assert.deepEqual([s.allowRemote, s.unattended, s.registered], [false, false, false]);
});

test('권한 회수(403)는 진행 중인 세션을 종료한다', async t => {
  const { host, polls, sessions, reply, pending } = await setup(t, { prefs: { allowRemote: true, unattended: true } });
  await host.start();
  reply([pending('s1', { auto_allow: true })]);
  await until(() => sessions.length === 1 && polls.length === 2, '세션');
  polls.at(-1).reject(new HttpError(403, '비활성'));
  await until(() => sessions[0].reason, '종료');
  assert.equal(sessions[0].reason, 'module_disabled');
});

test('동의 창에 표시 중인 요청을 같은 요청자의 새 요청이 대체하면 이전 창을 닫고 새 창을 표시한다', async t => {
  const { host, polls, decisions, reply, pending } = await setup(t);
  const asks = [];
  t.mock.method(windows, 'askConsent', () => { const p = Promise.withResolvers(); asks.push(p); return p.promise; });
  t.mock.method(windows, 'answerConsent', (v) => asks.at(-1).resolve(v));
  await host.start();
  reply([pending('s1')]);
  await until(() => asks.length === 1 && polls.length === 2, '첫 동의 창');
  reply([pending('s2')]);
  await until(() => asks.length === 2, '새 동의 창');
  await until(() => decisions.length === 1, '이전 요청 정리');
  asks[1].resolve(true);
  await until(() => decisions.length === 2, '새 요청 허용');
  assert.deepEqual(decisions, [['s1', false], ['s2', true]]);
});

test('원격 허용을 켜는 동안 로그아웃하면 온라인이 되지 않는다', async t => {
  const { host, m, polls } = await setup(t);
  await host.start();
  await until(() => polls.length === 1, '온라인');
  await host.setPrefs({ allowRemote: false });
  const patch = Promise.withResolvers();
  const before = m.patch.mock.callCount();
  m.patch.mock.mockImplementation(() => patch.promise);
  const on = host.setPrefs({ allowRemote: true });
  await until(() => m.patch.mock.callCount() > before, '설정 전송');
  await host.stop();
  patch.resolve({ device: { name: 'PC' } });
  await on;
  await new Promise(r => setTimeout(r, 20));
  assert.equal(polls.length, 1);
});
