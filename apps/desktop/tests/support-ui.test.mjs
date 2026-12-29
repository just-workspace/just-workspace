import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { EventEmitter } from 'node:events';
import { runInNewContext } from 'node:vm';
import { desktop, electron, require } from './support-electron.mjs';

const { SupportController } = require('../dist/main/remote/support.js');
const read = path => readFileSync(new URL('../' + path, import.meta.url), 'utf8');
const flush = () => new Promise(resolve => setImmediate(resolve));

function render(t) {
  t.mock.timers.enable({ apis: ['Date', 'setInterval'], now: 10000 });
  const elements = {};
  for (const [, id] of read('dist/renderer/remote-support.html').matchAll(/ id="([^"]+)"/g)) {
    elements[id] = {
      style: {}, dataset: {}, focus() {},
      addEventListener(name, fn) { this['on' + name] = fn; },
      click() { if (!this.disabled) return this.onclick(); },
    };
  }
  const document = { getElementById: id => elements[id], querySelectorAll: () => [], addEventListener() {} };
  const support = {
    onView(fn) { this.show = fn; }, view: async () => null, newCode: t.mock.fn(),
    setServer: t.mock.fn(), changeServer: t.mock.fn(), copy: t.mock.fn(async () => true), stop: t.mock.fn(),
  };
  runInNewContext(read('dist/renderer/remote-support.js'), {
    window: { rd: { support } }, navigator: { userAgent: 'Windows' }, document, Date, setInterval, clearInterval,
  });
  return { el: elements, support };
}

test('서버 확인·다시 시도·새 코드 버튼은 다음 화면까지 연타를 차단한다', t => {
  const { el, support } = render(t);
  support.show({ phase: 'server' });
  el.server.onkeydown({ key: 'Enter' });
  el.server.onkeydown({ key: 'Enter' });
  el['server-ok'].click();
  assert.equal(support.setServer.mock.callCount(), 1);
  support.show({ phase: 'error', canChangeServer: true });
  assert.equal(el['server-ok'].disabled, false);
  assert.equal(el['error-server'].hidden, false);
  el['error-server'].click();
  assert.equal(support.changeServer.mock.callCount(), 1);
  support.show({ phase: 'error', canChangeServer: false });
  assert.equal(el['error-server'].hidden, true);
  el['error-retry'].click();
  el['error-retry'].click();
  assert.equal(support.newCode.mock.callCount(), 1);
  support.show({ phase: 'code', code: '012-345-678', expiresAt: new Date(Date.now() + 1000).toISOString() });
  assert.equal(el['code-left'].textContent, '0:01');
  t.mock.timers.tick(1000);
  assert.equal(el['v-expired'].hidden, false);
  assert.equal(el['exp-code'].textContent, '012 345 678');
  el['exp-new'].click();
  el['exp-new'].click();
  assert.equal(support.newCode.mock.callCount(), 2);
  support.show({ phase: 'expired', code: '012-345-678' });
  assert.equal(el['exp-new'].disabled, false);
});

test('코드 글자와 버튼 모두 앞자리 0을 유지하고 복사 성공·실패를 구분한다', async t => {
  const { el, support } = render(t);
  support.show({ phase: 'code', code: '012-345-678' });
  await el.code.click();
  assert.deepEqual([...support.copy.mock.calls[0].arguments], ['012345678']);
  assert.equal(el['code-copy-txt'].textContent, '복사했습니다');
  support.copy.mock.mockImplementation(async () => false);
  await el['code-copy'].click();
  assert.equal(el['code-copy-txt'].textContent, '복사하지 못했습니다');
  support.copy.mock.mockImplementation(async () => { throw new Error('ipc'); });
  await el.code.click();
  assert.equal(el['code-copy-txt'].textContent, '복사하지 못했습니다');
});

test('연결 준비와 보기 전용 및 실패 사유별 종료 문구를 구분한다', t => {
  const { el, support } = render(t);
  support.show({ phase: 'connecting' });
  assert.equal(el['v-connecting'].hidden, false);
  assert.equal(el['v-active'].hidden, true);
  el['connecting-stop'].click();
  assert.equal(support.stop.mock.callCount(), 1);
  support.show({ phase: 'active', viewOnly: true });
  assert.equal(el['act-view-only'].hidden, false);
  assert.equal(el['act-note'].hidden, true);
  for (const reason of ['failed', 'cancelled', 'runner_crashed', 'runner_failed']) {
    support.show({ phase: 'ended', reason });
    assert.equal(el['end-title'].textContent, '연결하지 못했습니다');
  }
  support.show({ phase: 'ended', reason: 'denied' });
  assert.equal(el['end-title'].textContent, '접속을 거부했습니다');
});

test('복사 IPC는 본창의 9자리만 받고 클립보드 쓰기 결과를 돌려준다', async t => {
  const { invoke } = desktop(t);
  const ctl = new SupportController('', null, async () => {});
  const win = ctl.open();
  assert.equal(await invoke('support:copy', {}, '012345678'), false);
  assert.equal(await invoke('support:copy', win.webContents, '012-345-678'), false);
  assert.equal(electron.clipboard.writeText.mock.callCount(), 0);
  assert.equal(await invoke('support:copy', win.webContents, '012345678'), true);
  electron.clipboard.writeText.mock.mockImplementation(async () => { throw new Error('busy'); });
  assert.equal(await invoke('support:copy', win.webContents, '012345678'), false);
});

test('주소 변경 IPC는 주소가 내장되지 않은 본창 오류 화면에만 허용한다', t => {
  const { ipcMain } = desktop(t);
  const ctl = new SupportController('', null, async () => {});
  const win = ctl.open();
  ctl.server = 'https://example.com';
  ctl.setView({ phase: 'error', message: 'error' });
  ipcMain.emit('rd:support:change-server', { sender: {} });
  assert.equal(ctl.view.phase, 'error');
  ipcMain.emit('rd:support:change-server', { sender: win.webContents });
  assert.deepEqual(ctl.view, { phase: 'server', server: 'https://example.com' });
});

test('허용 직후 준비 화면에서 끊으면 늦은 승인 응답이 와도 세션을 열지 않는다', async t => {
  const { ipcMain } = desktop(t);
  const ctl = new SupportController('', null, async () => {});
  const win = ctl.open();
  const pending = Promise.withResolvers();
  ctl.cred = { kind: 'support' };
  ctl.api = {
    supportPoll: async () => ({ session: { status: 'pending', requester_name: 'tester' } }),
    supportDecision: () => pending.promise, supportEnd: t.mock.fn(async () => {}),
  };
  const poll = ctl.poll();
  await flush();
  ipcMain.emit('rd:support:answer', { sender: win.webContents }, true);
  await flush();
  assert.equal(ctl.view.phase, 'connecting');
  ipcMain.emit('rd:support:stop', { sender: win.webContents });
  pending.resolve({ livekit: {}, session: { status: 'active' } });
  await poll;
  assert.equal(ctl.api.supportEnd.mock.callCount(), 1);
  assert.equal(ctl.session, null);
  assert.equal(ctl.view.reason, 'host_stop');
});

test('관리자 재시작 실패 후 잠금을 되찾지 못하면 코드 폐기 후 종료한다', async t => {
  desktop(t);
  const order = [];
  const ctl = new SupportController('', null, async () => {});
  ctl.cred = { kind: 'support' };
  ctl.api = { supportEnd: async () => order.push('release') };
  electron.app = {
    releaseSingleInstanceLock() {}, requestSingleInstanceLock: () => false, quit: () => order.push('quit'),
  };
  t.mock.property(process, 'platform', 'win32');
  t.mock.method(require('node:child_process'), 'spawn', () => {
    const child = new EventEmitter();
    queueMicrotask(() => child.emit('exit', 1));
    return child;
  });
  await ctl.elevateRestart();
  assert.deepEqual(order, ['release', 'quit']);
});

for (const timeout of [false, true]) {
  test(`before-quit 중복 호출을 막고 ${timeout ? '3초 제한' : '종료 보고 완료'} 뒤 다시 종료한다`, async t => {
    t.mock.timers.enable({ apis: ['setTimeout'] });
    const pending = Promise.withResolvers();
    const shutdown = t.mock.fn(() => pending.promise);
    const app = Object.assign(new EventEmitter(), {
      requestSingleInstanceLock: () => true, whenReady: async () => {}, quit: t.mock.fn(),
    });
    const modules = {
      electron: { app, Menu: { buildFromTemplate() {}, setApplicationMenu() {} } },
      './config': { CONFIG: { serverUrl: 'https://example.com' } },
      './contextMenu': { installContextMenu() {} },
      './remote/support': { SupportController: class { open() {} shutdown = shutdown; } },
      '../../native/remote-input.js': { load() {} },
    };
    runInNewContext(read('dist/main/support.js'), {
      exports: {}, require: name => modules[name] ?? require(name), setTimeout, clearTimeout,
    });
    await flush();
    const e = { preventDefault: t.mock.fn() };
    app.emit('before-quit', e);
    app.emit('before-quit', e);
    assert.equal(shutdown.mock.callCount(), 1);
    assert.equal(e.preventDefault.mock.callCount(), 2);
    t.mock.timers.tick(2999);
    assert.equal(app.quit.mock.callCount(), 0);
    if (timeout) t.mock.timers.tick(1);
    else pending.resolve();
    await flush();
    assert.equal(app.quit.mock.callCount(), 1);
    app.emit('before-quit', e);
    assert.equal(e.preventDefault.mock.callCount(), 2);
  });
}

test('두 배포 스크립트 모두 입력 애드온 누락 시 패키징 전에 실패한다', () => {
  const { scripts } = require('../package.json');
  for (const name of ['dist', 'dist:support']) assert.match(scripts[name], /^npm run check:remote-input && /);
  const [, check] = scripts['check:remote-input'].match(/^node -e "(.+)"$/);
  for (const present of [true, false]) {
    let exit = 0;
    const statSync = path => {
      assert.equal(path, 'native/build/Release/jw_remote_input.node');
      return present ? { isFile: () => true } : undefined;
    };
    runInNewContext(check, { require: () => ({ statSync }), process: { exit: n => { exit = n; } } });
    assert.equal(exit, present ? 0 : 1);
  }
});
