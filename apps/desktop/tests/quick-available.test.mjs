// 퀵런처 — 서버에서 AI 를 사용할 수 있을 때만 전역 단축키를 등록한다
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import { mkdtemp, rm } from 'node:fs/promises';
import os from 'node:os';
import path from 'node:path';

const require = createRequire(import.meta.url);
const registered = new Set();
const globalShortcut = {
  register: a => { registered.add(a); return true; },
  unregister: a => { registered.delete(a); },
};
require.cache[require.resolve('electron')] = {
  exports: { globalShortcut, app: { getVersion: () => '0', getPath: () => '' }, ipcMain: { handle() {}, on() {} }, shell: {}, screen: {}, systemPreferences: {} },
};
const { QuickService } = require('../dist/main/quick/service.js');

test('사용 가능 여부에 따라 단축키를 등록·해제하고 로그아웃하면 해제한다', async t => {
  const dir = await mkdtemp(path.join(os.tmpdir(), 'jw-quick-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const quick = new QuickService({ userDataDir: dir, shellViewId: () => -1, openInApp() {}, openRecent() {}, signedIn: () => true, showApp() {} });
  await quick.start();
  assert.equal(registered.size, 0); // 확인 전(1.1.0 서버·AI 미설치 포함)에는 등록하지 않는다
  quick.setAvailable(true);
  assert.deepEqual([...registered], ['CommandOrControl+Shift+Space']);
  quick.signedOut();
  assert.equal(registered.size, 0);
  quick.setAvailable(true);
  quick.setAvailable(false);
  assert.equal(registered.size, 0);
});

test('설정을 읽기 전에 사용 가능 여부가 확정되어도 등록한다', async t => {
  registered.clear();
  const dir = await mkdtemp(path.join(os.tmpdir(), 'jw-quick-'));
  t.after(() => rm(dir, { recursive: true, force: true }));
  const quick = new QuickService({ userDataDir: dir, shellViewId: () => -1, openInApp() {}, openRecent() {}, signedIn: () => true, showApp() {} });
  quick.setAvailable(true);
  await quick.start();
  assert.equal(registered.size, 1);
});
