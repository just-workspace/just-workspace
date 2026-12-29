// 퀵런처 — 단축키 검사·등록(충돌)·설정 정규화·캡처 좌표·긴 작업 알림 판정·IPC 발신자 판정
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
import os from 'node:os';
import path from 'node:path';
import fs from 'node:fs/promises';
const require = createRequire(import.meta.url);
const A = require('../dist/main/quick/accelerator.js');
const P = require('../dist/main/quick/prefs.js');
const { ShortcutManager } = require('../dist/main/quick/shortcuts.js');
const G = require('../dist/main/quick/captureGeom.js');
const J = require('../dist/main/quick/jobNotice.js');
const S = require('../dist/main/quick/senders.js');
const { isAppPathString } = require('../dist/main/quick/paths.js');

test('normalizeAccelerator — 정렬·별칭·거부', () => {
  assert.equal(A.normalizeAccelerator('ctrl+shift+space'), 'Ctrl+Shift+Space');
  assert.equal(A.normalizeAccelerator('Shift+CmdOrCtrl+k'), 'CommandOrControl+Shift+K');
  assert.equal(A.normalizeAccelerator('Alt+F12'), 'Alt+F12');
  assert.equal(A.normalizeAccelerator('Command+Option+/'), 'Command+Alt+/');
  assert.equal(A.normalizeAccelerator('Ctrl+Plus'), 'Ctrl+Plus');
  for (const bad of [
    '', 'Space', 'Shift+A', 'Ctrl', 'Ctrl+Shift', 'Ctrl+A+B', 'Ctrl+Escape', 'Ctrl+Esc', 'Ctrl++', 'Ctrl+Ctrl+A',
    'CommandOrControl+Ctrl+A', 'Ctrl+F25', 'Ctrl+한', null, 42, 'Ctrl+'.repeat(20) + 'A',
  ]) assert.equal(A.normalizeAccelerator(bad), null, String(bad));
});

test('sameCombo — CommandOrControl 은 플랫폼에 따라 Ctrl/Command', () => {
  assert.equal(A.sameCombo('CommandOrControl+Shift+Space', 'Ctrl+Shift+Space', 'win32'), true);
  assert.equal(A.sameCombo('CommandOrControl+Shift+Space', 'Ctrl+Shift+Space', 'darwin'), false);
  assert.equal(A.sameCombo('CommandOrControl+Shift+Space', 'Command+Shift+Space', 'darwin'), true);
});

test('normalizePrefs — 기본값·잘못된 값·중복 단축키', () => {
  assert.deepEqual(P.normalizePrefs(null), P.DEFAULT_PREFS);
  const p = P.normalizePrefs({
    shortcuts: { launcher: 'ctrl+alt+j', capture: 'Ctrl+Alt+J', recent: 'nope' },
    captureMode: 'everything',
    longTaskNotify: 'yes',
  });
  assert.equal(p.shortcuts.launcher, 'Ctrl+Alt+J');
  assert.equal(p.shortcuts.capture, null, '같은 조합은 뒤의 것을 끈다');
  assert.equal(p.shortcuts.recent, null, '형식 오류는 기본값(recent 기본 = 없음)');
  assert.equal(p.captureMode, 'region');
  assert.equal(p.longTaskNotify, true);
  assert.equal(P.normalizePrefs({ shortcuts: { launcher: null } }).shortcuts.launcher, null, 'null = 사용 안 함');
});

test('loadPrefs/savePrefs — 파일 왕복, 깨진 파일은 기본값', async () => {
  const dir = await fs.mkdtemp(path.join(os.tmpdir(), 'jwq-'));
  try {
    assert.deepEqual(await P.loadPrefs(dir), P.DEFAULT_PREFS);
    const next = { ...P.DEFAULT_PREFS, captureMode: 'window', longTaskNotify: false };
    await P.savePrefs(dir, next);
    assert.deepEqual(await P.loadPrefs(dir), next);
    await fs.writeFile(path.join(dir, P.PREFS_FILE), '{oops');
    assert.deepEqual(await P.loadPrefs(dir), P.DEFAULT_PREFS);
  } finally {
    await fs.rm(dir, { recursive: true, force: true });
  }
});

function fakeRegistrar(taken = []) {
  const live = new Map();
  return {
    live,
    register(acc, fn) {
      if (taken.includes(acc) || live.has(acc)) return false;
      live.set(acc, fn);
      return true;
    },
    unregister(acc) { live.delete(acc); },
  };
}

test('ShortcutManager — 등록·충돌 상태·풀기·다시 걸기', () => {
  const reg = fakeRegistrar(['Ctrl+Shift+V']);
  const hits = [];
  const m = new ShortcutManager(reg, {
    launcher: () => hits.push('launcher'), capture: () => hits.push('capture'), recent: () => hits.push('recent'),
  });
  const prefs = { ...P.DEFAULT_PREFS, shortcuts: { launcher: 'CommandOrControl+Shift+Space', capture: null, recent: 'Ctrl+Shift+V' } };
  const v = m.apply(prefs);
  assert.deepEqual(v.map((x) => [x.action, x.status]), [['launcher', 'ok'], ['capture', 'off'], ['recent', 'conflict']]);
  reg.live.get('CommandOrControl+Shift+Space')();
  assert.deepEqual(hits, ['launcher']);

  // 새 키 받는 동안 전부 푼다
  const s = m.suspend(true, prefs);
  assert.equal(reg.live.size, 0);
  assert.equal(s[0].status, 'suspended');
  m.suspend(false, prefs);
  assert.equal(reg.live.size, 1);

  // 다시 적용해도 두 번 걸리지 않는다
  m.apply(prefs);
  assert.equal(reg.live.size, 1);
  m.releaseAll();
  assert.equal(reg.live.size, 0);
});

test('ShortcutManager — register 가 던져도 충돌로 본다', () => {
  const m = new ShortcutManager({ register() { throw new Error('bad'); }, unregister() {} }, { launcher() {}, capture() {}, recent() {} });
  assert.equal(m.apply(P.DEFAULT_PREFS)[0].status, 'conflict');
});

test('withShortcut — 형식 오류·다른 동작과 겹침·지우기', () => {
  const base = P.DEFAULT_PREFS;
  assert.deepEqual(ShortcutManager.withShortcut(base, 'capture', 'Shift+A', 'win32'), { error: 'invalid' });
  assert.deepEqual(ShortcutManager.withShortcut(base, 'capture', 'Ctrl+Shift+Space', 'win32'), { error: 'duplicate' });
  assert.equal(ShortcutManager.withShortcut(base, 'capture', 'Ctrl+Shift+Space', 'darwin').prefs.shortcuts.capture, 'Ctrl+Shift+Space');
  assert.deepEqual(ShortcutManager.withShortcut(base, 'nope', 'Ctrl+K', 'win32'), { error: 'invalid' });
  const r = ShortcutManager.withShortcut(base, 'launcher', null, 'win32');
  assert.equal(r.prefs.shortcuts.launcher, null);
  assert.equal(base.shortcuts.launcher, 'CommandOrControl+Shift+Space', '원본은 그대로');
  // 자기 자신과는 겹침이 아니다
  assert.ok('prefs' in ShortcutManager.withShortcut(base, 'launcher', 'ctrl+shift+space', 'win32'));
});

test('captureGeom — 드래그 정규화·DIP→픽셀(배율)·자르기', () => {
  assert.deepEqual(G.rectFromDrag({ x: 300, y: 200 }, { x: 100, y: 50 }, { width: 1920, height: 1080 }), { x: 100, y: 50, width: 200, height: 150 });
  assert.deepEqual(G.rectFromDrag({ x: -10, y: 1000 }, { x: 50, y: 2000 }, { width: 1920, height: 1080 }), { x: 0, y: 1000, width: 50, height: 80 });
  // 150% 배율: 1280×720 DIP 화면, 1920×1080 이미지
  assert.deepEqual(G.regionToImageRect({ x: 100, y: 100, width: 200, height: 100 }, { width: 1280, height: 720 }, { width: 1920, height: 1080 }),
    { x: 150, y: 150, width: 300, height: 150 });
  // 오른쪽 아래 끝까지 — 이미지 밖으로 나가지 않는다
  const r = G.regionToImageRect({ x: 1200, y: 700, width: 80.4, height: 20.2 }, { width: 1280, height: 720 }, { width: 1920, height: 1080 });
  assert.ok(r.x + r.width <= 1920 && r.y + r.height <= 1080);
  assert.equal(G.regionToImageRect({ x: 0, y: 0, width: 4, height: 100 }, { width: 100, height: 100 }, { width: 100, height: 100 }), null, '너무 작음');
  assert.equal(G.regionToImageRect({ x: NaN, y: 0, width: 50, height: 50 }, { width: 100, height: 100 }, { width: 100, height: 100 }), null);
  assert.equal(G.regionToImageRect({ x: 0, y: 0, width: 50, height: 50 }, { width: 0, height: 100 }, { width: 100, height: 100 }), null);
  assert.deepEqual(G.physicalSize({ width: 2560, height: 1440 }, 1.25), { width: 3200, height: 1800 });
  assert.deepEqual(G.physicalSize({ width: 100, height: 50 }, 0), { width: 100, height: 50 });
});

test('pickScreenSource — 멀티 모니터: display_id 우선, 비어 있으면 순서', () => {
  const src = [{ id: 'screen:0', display_id: '11' }, { id: 'screen:1', display_id: '22' }];
  assert.equal(G.pickScreenSource(src, 22, 0).id, 'screen:1');
  assert.equal(G.pickScreenSource(src, 99, 1).id, 'screen:0', '못 찾으면 첫 번째');
  const noIds = [{ id: 'a', display_id: '' }, { id: 'b', display_id: '' }];
  assert.equal(G.pickScreenSource(noIds, 5, 1).id, 'b');
  assert.equal(G.pickScreenSource([], 1, 0), null);
});

test('jobNotice — 30초 기준·스위치·단추·실패', () => {
  const n = { title: '파일 3개를 압축했습니다', body: '대화 “보고서”', link: '/ai?c=1' };
  assert.equal(J.jobNotice(n, true), null, 'job 없으면 평소 알림');
  assert.equal(J.jobNotice({ ...n, job: { duration_s: 12 } }, true), 'skip');
  assert.equal(J.jobNotice({ ...n, job: { duration_s: 300 } }, false), 'skip');
  const t = J.jobNotice({ ...n, job: { duration_s: 134, ok: true, folder: 'my/보고서' } }, true);
  assert.equal(t.body, '대화 “보고서” · 2분 14초');
  assert.deepEqual(t.actions.map((a) => [a.id, a.path]), [['open', '/ai?c=1'], ['folder', `/files?path=${encodeURIComponent('my/보고서')}`]]);
  assert.equal(t.failed, false);
  const f = J.jobNotice({ ...n, link: 'https://evil.example/', job: { duration_s: 31, ok: false, folder: '/etc' } }, true);
  assert.equal(f.failed, true);
  assert.deepEqual(f.actions, [], '바깥 주소·절대 경로 폴더는 단추를 만들지 않는다');
  assert.equal(J.fmtDuration(45), '45초');
  assert.equal(J.fmtDuration(120), '2분');
  assert.equal(J.fmtDuration(3780), '1시간 3분');
  assert.equal(J.fmtDuration(7200), '2시간');
});

test('senderRole/allowed — 본문 웹뷰·퀵런처·로컬 안내만', () => {
  const isServer = (u) => u.startsWith('https://ws.example.com/');
  const offline = 'file:///C:/app/dist/renderer/quick-offline.html';
  const ids = { shell: 3, launcher: 7 };
  const role = (id, url, isMainFrame = true) => S.senderRole({ id, url, isMainFrame }, ids, isServer, offline);
  assert.equal(role(3, 'https://ws.example.com/settings/desktop'), 'shell');
  assert.equal(role(7, 'https://ws.example.com/desktop/quick'), 'launcher');
  assert.equal(role(7, 'file:///c:/app/dist/renderer/quick-offline.html'), 'offline');
  assert.equal(role(7, 'file:///C:/app/dist/renderer/other.html'), null);
  assert.equal(role(3, 'https://evil.example/'), null);
  assert.equal(role(9, 'https://ws.example.com/'), null, '다른 창');
  assert.equal(role(3, 'https://ws.example.com/', false), null, '하위 프레임');
  assert.equal(S.allowed('shell', 'prefs'), true);
  assert.equal(S.allowed('shell', 'launcher'), false, '본문은 캡처·퀵런처 조작 불가');
  assert.equal(S.allowed('offline', 'prefs'), false);
  assert.equal(S.allowed('offline', 'offline'), true);
  assert.equal(S.allowed(null, 'prefs'), false);
});

test('isAppPathString', () => {
  assert.equal(isAppPathString('/ai?c=1'), true);
  for (const bad of ['//evil', 'https://x', '/\\x', '', null, '/' + 'a'.repeat(3000)]) assert.equal(isAppPathString(bad), false);
});
