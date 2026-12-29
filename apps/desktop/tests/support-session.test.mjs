import { test } from 'node:test';
import assert from 'node:assert/strict';
import { desktop, electron, require } from './support-electron.mjs';

const { HostSession } = require('../dist/main/remote/session.js');
const { SCANCODES } = require('../dist/main/remote/protocol.js');
const { askConsent, createRunner, showBar } = require('../dist/main/remote/windows.js');

function start(t, options = {}) {
  const env = desktop(t);
  const addon = {
    key: t.mock.fn(() => false), mouseButton: t.mock.fn(() => false), mouseMove: t.mock.fn(),
    secureDesktop: () => false, foregroundBlocked: () => false,
  };
  const notifyEnd = t.mock.fn(async () => {});
  const session = new HostSession({ livekit: { peer_identity: 'helper' }, addon, support: true, notifyEnd, ...options });
  session.start();
  const sender = env.windows[0].webContents;
  const input = (msg, from = 'helper') => env.ipcMain.emit('rd:runner:input', { sender }, Buffer.from(JSON.stringify(msg)), from);
  const state = (...args) => env.ipcMain.emit('rd:runner:state', { sender }, ...args);
  const sent = name => sender.send.mock.calls.map(c => c.arguments).filter(([ch]) => ch === 'rd:runner:' + name).map(([, v]) => v);
  const packets = () => sent('send').map(v => JSON.parse(Buffer.from(v).toString()));
  const invoke = (name, ...args) => env.invoke('runner:' + name, sender, ...args);
  return { ...env, session, input, state, addon, notifyEnd, sent, packets, invoke };
}

test('모니터 교체 전에는 입력을 보류하고 실제 대체 소스로 좌표를 맞춘다', async t => {
  const { input, addon, session, partition, sent, invoke, packets } = start(t);
  const move = { t: 'mm', x: 0, y: 0 };
  input({ t: 'mon', i: 1 });
  input({ t: 'mon', i: 2 });
  input(move);
  assert.equal(sent('switch').length, 1);
  assert.equal(addon.mouseMove.mock.callCount(), 0);
  assert.equal(session.displayIndex, 0);
  const [{ seq }] = sent('switch');
  await partition.capture({}, result => assert.equal(result.video.id, 'screen2'));
  assert.equal(await invoke('source', true), 'screen2');
  assert.equal(await invoke('used', 'screen3', seq), true);
  assert.equal(packets().at(-1).cur, 2);
  input(move);
  assert.deepEqual(addon.mouseMove.mock.calls[0].arguments, [200, 0]);
  await session.stop('host_stop');
});

test('전환 실패·2초 미응답·늦은 교체 결과는 기존 모니터와 입력을 유지한다', async t => {
  const { input, addon, sent, invoke, session, packets } = start(t);
  await invoke('sources');
  const change = () => { input({ t: 'mon', i: 1 }); return sent('switch').at(-1).seq; };
  assert.equal(await invoke('used', null, change()), false);
  assert.equal(packets().at(-1).cur, 0);
  const stale = change();
  t.mock.timers.tick(1999);
  assert.ok(session.switching);
  t.mock.timers.tick(1);
  assert.equal(session.switching, null);
  assert.equal(packets().at(-1).cur, 0);
  input({ t: 'mm', x: 0, y: 0 });
  assert.deepEqual(addon.mouseMove.mock.calls[0].arguments, [0, 0]);
  const fresh = change();
  assert.equal(await invoke('used', 'screen2', stale), false);
  assert.equal(session.switching.seq, fresh);
  assert.equal(await invoke('used', 'screen2', fresh), true);
  await session.stop('host_stop');
});

test('애드온 누락은 지정된 상대의 입력에만 한 번 알린다', async t => {
  const { input, packets, session } = start(t, { addon: null });
  const key = { t: 'kd', c: 'KeyA' };
  input(key, 'other');
  assert.deepEqual(packets(), []);
  input(key);
  input(key);
  assert.deepEqual(packets(), [{ t: 'err', code: 'noaddon' }]);
  await session.stop('host_stop');
});

test('관리자 창·보안 화면에서 복귀하면 이전 키와 버튼 및 좌우 수정키를 한 번 더 뗀다', async t => {
  const { input, addon, session } = start(t);
  input({ t: 'kd', c: 'KeyA' });
  input({ t: 'kd', c: 'ShiftLeft' });
  input({ t: 'md', b: 2, x: 0, y: 0 });
  addon.foregroundBlocked = () => true;
  t.mock.timers.tick(1000);
  assert.equal(addon.key.mock.callCount(), 4);
  addon.secureDesktop = () => true;
  t.mock.timers.tick(1000);
  addon.foregroundBlocked = addon.secureDesktop = () => false;
  t.mock.timers.tick(1000);
  const released = addon.key.mock.calls.slice(4).map(c => c.arguments);
  assert.equal(released.length, 9);
  for (const name of ['KeyA', 'ControlLeft', 'ControlRight', 'AltLeft', 'AltRight', 'MetaLeft', 'MetaRight', 'ShiftLeft', 'ShiftRight']) {
    assert.ok(released.some(([sc, ext, down]) => sc === SCANCODES[name][0] && ext === SCANCODES[name][1] && down === false));
  }
  assert.deepEqual(addon.mouseButton.mock.calls.map(c => c.arguments), [[2, true], [2, false], [2, false]]);
  t.mock.timers.tick(1000);
  assert.equal(addon.key.mock.callCount(), 13);
  await session.stop('host_stop');
});

test('지원자 이탈은 peer_left로 보고하고 다시 종료하지 않는다', t => {
  const { state, invoke, notifyEnd } = start(t);
  assert.equal(invoke('init').peerDeadline, Date.now() + 60_000);
  state('closed', 'peer_left');
  state('closed');
  assert.equal(notifyEnd.mock.callCount(), 1);
  assert.deepEqual(notifyEnd.mock.calls[0].arguments, [{ reason: 'peer_left' }]);
});

test('송출 중 러너 재시작에는 새 유예를 주고 이탈 중 재시작에는 기존 기한을 보존한다', async t => {
  const { state, invoke, windows, session } = start(t);
  const crash = () => windows[0].webContents.emit('render-process-gone', {}, { reason: 'crashed' });
  state('peer_present');
  t.mock.timers.tick(61000);
  crash();
  assert.equal(invoke('init').peerDeadline, Date.now() + 60000);
  state('peer_absent');
  const deadline = Date.now() + 60000;
  t.mock.timers.tick(5000);
  crash();
  assert.equal(invoke('init').peerDeadline, deadline);
  await session.stop('host_stop');
});

test('내 기기는 지원 전용 시간 제한 없이 기존 순서로 종료한다', async t => {
  const order = [];
  const { invoke, session } = start(t, { support: false, notifyEnd: async () => order.push('end'), onClosed: () => order.push('close') });
  assert.equal(invoke('init').peerDeadline, 0);
  await session.stop('host_stop');
  assert.deepEqual(order, ['end', 'close']);
});

test('캡처 소스 조회가 실패하면 빈 응답을 한 번만 돌려준다', async t => {
  const { partition } = desktop(t);
  createRunner(async () => { throw new Error('capture'); });
  const cb = t.mock.fn();
  await partition.capture({}, cb);
  assert.deepEqual(cb.mock.calls.map(c => c.arguments), [[{}]]);
});

test('캡처 시간 초과 때 진단 조회가 멈춰도 바로 실패한다', t => {
  const { state, notifyEnd } = start(t);
  electron.desktopCapturer.getSources = () => new Promise(() => {});
  state('failed', 'capture timeout');
  assert.deepEqual(notifyEnd.mock.calls[0].arguments, [{ reason: 'runner_failed', detail: 'capture timeout' }]);
});

test('동의 창은 최상단에 남고 잘못된 송신자를 무시하며 30초에 자동 거부한다', async t => {
  const { windows, ipcMain } = desktop(t);
  const answer = askConsent({ kind: 'support', timeoutS: 30 });
  const [win] = windows;
  win.visible = true;
  assert.deepEqual(win.top, [true, 'screen-saver']);
  ipcMain.emit('rd:consent:answer', { sender: {} }, true);
  t.mock.timers.tick(29999);
  assert.equal(win.isDestroyed(), false);
  t.mock.timers.tick(1);
  assert.equal(await answer, false);
  assert.equal(win.isDestroyed(), true);
});

test('접속 막대는 불투명·닫기 금지·캡처 보호를 유지하고 1.5초 안에 표시한다', t => {
  const { windows } = desktop(t);
  const close = showBar('test', () => {});
  const [bar] = windows;
  assert.ok(!bar.options.transparent);
  assert.match(bar.options.backgroundColor, /^#[0-9a-f]{6}$/i);
  assert.equal(bar.options.closable, false);
  assert.deepEqual(bar.top, [true, 'screen-saver']);
  assert.equal(bar.protected, true);
  t.mock.timers.tick(1499);
  assert.equal(bar.isVisible(), false);
  t.mock.timers.tick(1);
  assert.equal(bar.isVisible(), true);
  close();
  assert.equal(bar.isDestroyed(), true);
});

test('클립보드 내용은 요청 없이 보내지 않고 10초가 지난 응답을 폐기한다', async t => {
  const { packets, input, session } = start(t);
  const result = Promise.withResolvers();
  electron.clipboard.readText = t.mock.fn(() => result.promise);
  t.mock.timers.tick(10000);
  assert.equal(electron.clipboard.readText.mock.callCount(), 0);
  input({ t: 'clipreq' });
  t.mock.timers.tick(10001);
  result.resolve('late');
  await result.promise;
  assert.ok(!packets().some(m => m.t === 'clip'));
  await session.stop('host_stop');
});
