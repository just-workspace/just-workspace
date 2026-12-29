import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdir, mkdtemp, readdir, readFile, rm, stat, writeFile } from 'node:fs/promises';
import path from 'node:path';

const require = createRequire(import.meta.url);
const app = { getPath() {} };
require.cache[require.resolve('electron')] = { exports: { app } };
const { broker } = require('../dist/main/auth/broker.js');
const config = require('../dist/main/sync/config.js');
const { syncNow, setEngineHandlers } = require('../dist/main/sync/engine.js');

async function setup(t) {
  const root = await mkdtemp(path.join(process.cwd(), '.sync-test-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  const local = path.join(root, 'files');
  await mkdir(local);
  const folder = { id: 'test', name: 'files', localPath: local, remotePath: 'my/files', conflicts: 0 };
  t.mock.method(app, 'getPath', () => root);
  t.mock.method(broker, 'getAccessToken', async () => '');
  t.mock.method(config, 'loadSync', async () => ({ folders: [folder] }));
  const progress = [];
  const conflicts = [];
  setEngineHandlers({ onProgress: p => progress.push(p), onConflict: (...args) => conflicts.push(args) });
  const snapshot = path.join(root, 'sync-state', 'test.json');
  return { local, folder, progress, conflicts, snapshot };
}

test('기존 사본을 보존하고 원본·사본 모두 다음 주기에는 전송하지 않는다', async (t) => {
  const { local, conflicts, snapshot, folder } = await setup(t);
  const name = 'note.txt';
  const first = 'note (충돌 나).txt';
  const second = 'note (충돌 나 2).txt';
  const third = 'note (충돌 나 3).txt';
  await writeFile(path.join(local, name), 'edit');
  await writeFile(path.join(local, first), 'old local');
  const remote = new Map([[name, 'server'], [second, 'old remote']]);
  const transfers = [];
  const modified_at = '2026-01-02T00:00:00Z';
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const { pathname, searchParams } = new URL(url);
    if (pathname === '/api/files/list') {
      const items = Array.from(remote, ([name, data]) => ({ name, is_dir: false, size: data.length, modified_at }));
      return Response.json({ items });
    }
    transfers.push(pathname);
    if (pathname === '/api/files/download') return new Response(remote.get(path.posix.basename(searchParams.get('path'))));
    const file = init.body.get('file');
    remote.set(file.name, await file.text());
    return Response.json({ modified_at, size: file.size });
  });
  await syncNow('나');
  assert.deepEqual(conflicts, [['files', name, third]]);
  assert.equal(remote.get(first), 'old local');
  assert.equal(remote.get(second), 'old remote');
  assert.equal(remote.get(third), 'edit');
  const snap = JSON.parse(await readFile(snapshot, 'utf8'));
  for (const file of [name, first, second, third]) {
    const dest = path.join(local, file);
    assert.equal(await readFile(dest, 'utf8'), remote.get(file));
    assert.deepEqual(snap[file], {
      localMtime: Math.floor((await stat(dest)).mtimeMs), localSize: remote.get(file).length,
      remoteMtime: Date.parse(modified_at), remoteSize: remote.get(file).length,
    });
  }
  transfers.length = 0;
  await syncNow('나');
  assert.equal(folder.state, 'up_to_date');
  assert.equal(conflicts.length, 1);
  assert.deepEqual(transfers, []);
});

test('전송 실패 시 성공한 쪽만 기록하고 사본 업로드만 다시 시도한다', async (t) => {
  const { local, snapshot, conflicts } = await setup(t);
  const original = path.join(local, 'note');
  await writeFile(original, 'edit');
  const modified_at = '2026-01-02T00:00:00Z';
  const items = [{ name: 'note', is_dir: false, size: 6, modified_at }];
  let downloads = 0;
  let uploads = 0;
  t.mock.method(globalThis, 'fetch', async url => {
    const { pathname } = new URL(url);
    if (pathname === '/api/files/list') return Response.json({ items });
    if (pathname === '/api/files/download') {
      return ++downloads === 1 ? new Response(null, { status: 503 }) : new Response('server');
    }
    return ++uploads === 1 ? new Response(null, { status: 503 }) : Response.json({ size: 4, modified_at });
  });
  await syncNow('나');
  assert.deepEqual(await readdir(local), ['note']);
  assert.equal(await readFile(original, 'utf8'), 'edit');
  await syncNow('나');
  assert.equal(await readFile(original, 'utf8'), 'server');
  assert.equal(await readFile(path.join(local, 'note (충돌 나)'), 'utf8'), 'edit');
  assert.deepEqual(Object.keys(JSON.parse(await readFile(snapshot, 'utf8'))), ['note']);
  await syncNow('나');
  assert.equal(downloads, 2);
  assert.equal(uploads, 2);
  assert.equal(conflicts.length, 1);
  assert.ok(JSON.parse(await readFile(snapshot, 'utf8'))['note (충돌 나)']);
});

for (const failure of ['HTTP', 'forbidden', 'network', 'nested', 'malformed']) {
  test(`목록 조회 실패(${failure}) 시 전송과 스냅샷 갱신을 중단한다`, async (t) => {
    const { local, folder, progress, snapshot } = await setup(t);
    await writeFile(path.join(local, 'note.txt'), 'edit');
    await mkdir(path.dirname(snapshot));
    await writeFile(snapshot, '{"previous":{}}');
    const calls = [];
    t.mock.method(globalThis, 'fetch', async (url) => {
      calls.push(new URL(url).pathname);
      if (failure === 'network') throw new Error('offline');
      if (failure === 'malformed') return Response.json({ items: '' });
      if (failure === 'nested' && calls.length === 1) {
        return Response.json({ items: [{ name: 'sub', is_dir: true }] });
      }
      return new Response(null, { status: failure === 'forbidden' ? 403 : 503 });
    });
    await syncNow('나');
    assert.deepEqual(calls, Array(failure === 'nested' ? 2 : 1).fill('/api/files/list'));
    assert.equal(folder.state, 'error');
    assert.equal(progress.at(-1).state, 'error');
    assert.equal(await readFile(snapshot, 'utf8'), '{"previous":{}}');
  });
}

test('정상 빈 목록에는 로컬 파일을 올린다', async (t) => {
  const { local, folder } = await setup(t);
  await writeFile(path.join(local, 'note.txt'), 'edit');
  const calls = [];
  t.mock.method(globalThis, 'fetch', async url => {
    calls.push(new URL(url).pathname);
    return Response.json({ items: [] });
  });
  await syncNow('나');
  assert.deepEqual(calls, ['/api/files/list', '/api/files/upload']);
  assert.equal(folder.state, 'up_to_date');
});

test('서버에 아직 없는 동기화 루트(404)는 빈 목록으로 보고 첫 업로드로 만든다', async (t) => {
  const { local, folder, snapshot } = await setup(t);
  await mkdir(path.join(local, 'sub'));
  await writeFile(path.join(local, 'note.txt'), 'edit');
  await writeFile(path.join(local, 'sub', 'deep.txt'), 'deep');
  const calls = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const u = new URL(url);
    calls.push([u.pathname, u.searchParams.get('path') ?? JSON.parse(init?.body && typeof init.body === 'string' ? init.body : '{}').path]);
    if (u.pathname === '/api/files/list') return Response.json({ detail: '경로를 찾을 수 없습니다' }, { status: 404 });
    if (u.pathname === '/api/files/mkdir') return Response.json({}, { status: 201 });
    const file = init.body.get('file');
    return Response.json({ modified_at: '2026-01-02T00:00:00Z', size: file.size });
  });
  await syncNow('나');
  assert.equal(folder.state, 'up_to_date');
  assert.deepEqual(calls.filter(c => c[0] === '/api/files/list'), [['/api/files/list', 'my/files']]);
  const uploads = calls.filter(c => c[0] === '/api/files/upload').map(c => c[1]).sort();
  assert.deepEqual(uploads, ['my/files', 'my/files/sub']);
  const snap = JSON.parse(await readFile(snapshot, 'utf8'));
  assert.deepEqual(Object.keys(snap).sort(), ['note.txt', 'sub/deep.txt']);
});

test('목록 직후 사라진 하위 폴더(404)는 빈 폴더로 보고 나머지는 동기화한다', async (t) => {
  const { local, folder } = await setup(t);
  await mkdir(path.join(local, 'sub'));
  await writeFile(path.join(local, 'sub', 'deep.txt'), 'deep');
  const modified_at = '2026-01-02T00:00:00Z';
  const uploads = [];
  t.mock.method(globalThis, 'fetch', async (url, init) => {
    const u = new URL(url);
    if (u.pathname === '/api/files/list') {
      if (u.searchParams.get('path') === 'my/files') {
        return Response.json({ items: [
          { name: 'sub', is_dir: true, size: 0, modified_at: null },
          { name: 'top.txt', is_dir: false, size: 3, modified_at },
        ] });
      }
      return new Response(null, { status: 404 });
    }
    if (u.pathname === '/api/files/download') return new Response('top');
    if (u.pathname === '/api/files/mkdir') return Response.json({}, { status: 409 });
    uploads.push(u.searchParams.get('path'));
    return Response.json({ modified_at, size: init.body.get('file').size });
  });
  await syncNow('나');
  assert.equal(folder.state, 'up_to_date');
  assert.deepEqual(uploads, ['my/files/sub']);
  assert.equal(await readFile(path.join(local, 'top.txt'), 'utf8'), 'top');
});
