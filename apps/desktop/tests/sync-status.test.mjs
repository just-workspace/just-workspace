// 동기화 실패를 "최신" 으로 표시하지 않음, 토큰 브로커 구독자 여러 개
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir, mkdtemp, rm, writeFile } from 'node:fs/promises';
import path from 'node:path';

const require = createRequire(import.meta.url);
const app = { getPath() {} };
require.cache[require.resolve('electron')] = { exports: { app } };
const { broker } = require('../dist/main/auth/broker.js');
const config = require('../dist/main/sync/config.js');
const { syncNow, setEngineHandlers } = require('../dist/main/sync/engine.js');

async function setup(t, { makeLocal = true } = {}) {
  const root = await mkdtemp(path.join(process.cwd(), '.sync-test-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const local = path.join(root, 'files');
  if (makeLocal) await mkdir(local);
  const folder = { id: 'test', name: 'files', localPath: local, remotePath: 'my/files', conflicts: 0 };
  t.mock.method(app, 'getPath', () => root);
  t.mock.method(broker, 'getAccessToken', async () => '');
  t.mock.method(config, 'loadSync', async () => ({ folders: [folder] }));
  t.mock.method(config, 'saveSync', async (s) => s);
  const progress = [];
  setEngineHandlers({ onProgress: p => progress.push(p), onConflict: () => {} });
  return { local, folder, progress };
}

test('파일 업로드가 실패하면 폴더 상태는 error 다', async (t) => {
  const { local, progress } = await setup(t);
  await writeFile(path.join(local, 'a.txt'), 'a');
  t.mock.method(globalThis, 'fetch', async (url) => {
    const { pathname } = new URL(url);
    if (pathname === '/api/files/list') return Response.json({ items: [] });
    return new Response('busy', { status: 503 });
  });
  await syncNow('나');
  assert.equal(progress.at(-1).state, 'error');
});

test('로컬 동기화 폴더를 읽을 수 없으면 서버 파일을 내려받지 않고 error 다', async (t) => {
  const { progress } = await setup(t, { makeLocal: false });
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url) => {
    const { pathname } = new URL(url);
    calls.push(pathname);
    if (pathname === '/api/files/list') return Response.json({ items: [{ name: 'b.txt', is_dir: false, size: 1, modified_at: null }] });
    return new Response('b');
  });
  await syncNow('나');
  assert.equal(progress.at(-1).state, 'error');
  assert.ok(!calls.includes('/api/files/download'));
});

test('브로커 상태 구독자는 모두 불리고 한쪽 예외가 다른 쪽을 막지 않는다', async (t) => {
  const seen = [];
  broker.addStateListener(() => { throw new Error('boom'); });
  broker.addStateListener((s) => seen.push(`b:${s}`));
  t.mock.method(console, 'warn', () => {});
  // signOut 은 키체인을 삭제하고 'signed-out' 을 통지한다
  const keychain = require('../dist/main/auth/keychain.js');
  t.mock.method(keychain, 'clearRefreshToken', async () => {});
  await broker.signOut();
  assert.deepEqual(seen, ['b:signed-out']);
});

test('세션 복원: 서버에 연결할 수 없으면 토큰을 유지하고, 서버가 거부하면 삭제한다', async (t) => {
  t.mock.method(console, 'warn', () => {});
  const keychain = require('../dist/main/auth/keychain.js');
  let stored = 'refresh-token';
  t.mock.method(keychain, 'loadRefreshToken', async () => stored);
  t.mock.method(keychain, 'saveRefreshToken', async (v) => { stored = v; });
  t.mock.method(keychain, 'clearRefreshToken', async () => { stored = null; });
  const fetchMock = t.mock.method(globalThis, 'fetch', async () => { throw new TypeError('fetch failed'); });
  assert.equal(await broker.restore(), 'offline');
  assert.equal(stored, 'refresh-token');
  fetchMock.mock.mockImplementation(async () => new Response('', { status: 502 }));
  assert.equal(await broker.restore(), 'offline');
  fetchMock.mock.mockImplementation(async () => Response.json({ access_token: 'a', expires_in: 3600, refresh_token: 'next' }));
  assert.equal(await broker.restore(), 'signed-in');
  assert.equal(stored, 'next');
  fetchMock.mock.mockImplementation(async () => Response.json({ error: 'invalid_grant' }, { status: 400 }));
  assert.equal(await broker.restore(), 'signed-out');
  assert.equal(stored, null);
});
