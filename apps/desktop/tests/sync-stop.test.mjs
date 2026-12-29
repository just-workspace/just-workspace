// 동기화 — 계정 전환·정지와 진행 중인 주기의 경합, 열려 있는 파일의 충돌 처리
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir, mkdtemp, readdir, readFile, rm, writeFile } from 'node:fs/promises';
import { promises as cjsFs } from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const app = { getPath() {} };
require.cache[require.resolve('electron')] = { exports: { app } };
const { broker } = require('../dist/main/auth/broker.js');
const config = require('../dist/main/sync/config.js');
const { syncNow, stopSync, setEngineHandlers } = require('../dist/main/sync/engine.js');

async function setup(t) {
  const root = await mkdtemp(path.join(os.tmpdir(), 'jw-sync-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  t.mock.method(console, 'warn', () => {});
  const local = path.join(root, 'files');
  await mkdir(local);
  t.mock.method(app, 'getPath', () => root);
  const folder = { id: 'test', name: 'files', localPath: local, remotePath: 'my/files', conflicts: 0 };
  t.mock.method(config, 'loadSync', async () => ({ folders: [folder] }));
  const saved = t.mock.method(config, 'saveSync', async s => s);
  const conflicts = [];
  const progress = [];
  setEngineHandlers({ onProgress: p => progress.push(p), onConflict: (...a) => conflicts.push(a) });
  return { root, local, saved, conflicts, progress };
}

test('동기화 도중 로그아웃하면 다음 계정의 토큰으로 나머지 파일을 전송하지 않는다', async t => {
  const { local, saved } = await setup(t);
  for (const n of ['a.txt', 'b.txt', 'c.txt']) await writeFile(path.join(local, n), n);
  let account = 'A';
  t.mock.method(broker, 'getAccessToken', async () => account);
  const uploads = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    if (new URL(url).pathname === '/api/files/list') return Response.json({ items: [] });
    uploads.push(init.headers.Authorization);
    // 첫 파일을 전송하는 동안 A 가 로그아웃하고 B 가 로그인하였다
    stopSync();
    account = 'B';
    return Response.json({ modified_at: '2026-01-02T00:00:00Z', size: 5 });
  });
  await syncNow('나');
  assert.deepEqual(uploads, ['Bearer A']);
  // 정지된 주기는 이전 사용자의 폴더 목록을 다시 저장하지 않는다
  assert.equal(saved.mock.callCount(), 0);
});

test('원본을 교체할 수 없는 충돌은 주기마다 사본을 추가하지 않고 원본을 유지한다', async t => {
  const { local, conflicts, progress } = await setup(t);
  await writeFile(path.join(local, 'note.txt'), 'edit');
  t.mock.method(broker, 'getAccessToken', async () => '');
  t.mock.method(globalThis, 'fetch', async (url) => {
    const { pathname } = new URL(url);
    if (pathname === '/api/files/list') return Response.json({ items: [{ name: 'note.txt', is_dir: false, size: 6, modified_at: '2026-01-02T00:00:00Z' }] });
    if (pathname === '/api/files/download') return new Response('server');
    assert.fail('전송하지 않아야 한다');
  });
  // 다른 프로그램이 원본을 열어 둔 상태(Windows 의 EBUSY)
  const busy = (dest) => { if (path.basename(String(dest)) === 'note.txt') throw Object.assign(new Error('busy'), { code: 'EBUSY' }); };
  const rename = cjsFs.rename;
  const write = cjsFs.writeFile;
  t.mock.method(cjsFs, 'rename', async (a, b) => { busy(b); return rename(a, b); });
  t.mock.method(cjsFs, 'writeFile', async (f, ...r) => { busy(f); return write(f, ...r); });
  await syncNow('나');
  await syncNow('나');
  assert.deepEqual(await readdir(local), ['note.txt']);
  assert.equal(await readFile(path.join(local, 'note.txt'), 'utf8'), 'edit');
  assert.equal(conflicts.length, 0);
  assert.equal(progress.at(-1).state, 'error');
});

test('계정 전환 시 동기화 목록을 옮기지 못하면 실패로 처리한다', async t => {
  const { root } = await setup(t);
  await config.setAsideSyncForNewOwner(); // 파일이 없으면 실패가 아니다
  await writeFile(path.join(root, 'sync.json'), '{}');
  t.mock.method(cjsFs, 'rename', async () => { throw Object.assign(new Error('locked'), { code: 'EPERM' }); });
  await assert.rejects(config.setAsideSyncForNewOwner(), /locked/);
});
