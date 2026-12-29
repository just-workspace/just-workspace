import { test } from 'node:test';
import assert from 'node:assert/strict';
import { require } from './support-electron.mjs';
const windows = require('../dist/main/remote/windows.js');
const { HttpError, RemoteApi } = require('../dist/main/remote/api.js');
const { HostSession } = require('../dist/main/remote/session.js');
const { SupportController } = require('../dist/main/remote/support.js');

function support(t, next) {
  const consent = t.mock.method(windows, 'askConsent', async () => true);
  t.mock.method(windows, 'remoteLog', async () => {});
  const start = t.mock.method(HostSession.prototype, 'start', () => {});
  const stop = t.mock.method(HostSession.prototype, 'stop');
  const controller = new SupportController('https://example.com', null, async () => {});
  controller.cred = { kind: 'support', sessionId: 'test' };
  const polls = [];
  const end = t.mock.fn(async () => {});
  controller.api = {
    async supportPoll(_cred, wait, since) {
      polls.push([wait, since]);
      const status = polls.length === 1 ? 'pending' : await next(controller, polls.length);
      return { session: { status, requester_name: 'tester' } };
    },
    async supportDecision() { return { livekit: {}, session: { status: 'active' } }; },
    supportEnd: end,
  };
  return { controller, polls, start, stop, end, consent };
}

for (const terminal of ['ended', 'expired', 'denied']) {
  test(`승인 후 25초 롱폴링을 이어가고 ${terminal} 응답으로 러너를 종료한다`, async (t) => {
    const { controller, polls, start, stop, end } = support(t, (_, n) => n < 6 ? 'active' : terminal);
    await controller.poll();
    assert.deepEqual(polls, [[25, 'waiting_code'], ...Array(5).fill([25, 'active'])]);
    assert.equal(start.mock.callCount(), 1);
    assert.equal(stop.mock.callCount(), 1);
    assert.equal(end.mock.callCount(), 0);
    assert.equal(controller.view.phase, 'ended');
    assert.equal(controller.session, null);
    assert.equal(controller.cred, null);
    assert.equal(controller.polling, false);
  });
}

test('활성 세션의 권한이 회수되면 폴링을 종료한다', async (t) => {
  const { controller, polls, stop } = support(t, () => { throw new HttpError(403, '사용 불가'); });
  await controller.poll();
  assert.equal(polls.length, 2);
  assert.equal(stop.mock.callCount(), 1);
  assert.equal(controller.view.phase, 'ended');
  assert.equal(controller.polling, false);
});

test('로컬 종료 뒤 도착한 폴링 응답으로 세션을 다시 열지 않는다', async (t) => {
  const { controller, polls, end } = support(t, async (host) => {
    await host.shutdown();
    return 'active';
  });
  await controller.poll();
  assert.equal(polls.length, 2);
  assert.equal(end.mock.callCount(), 1);
  assert.equal(controller.view.reason, 'host_closed');
  assert.equal(controller.polling, false);
});

const flush = () => new Promise(resolve => setImmediate(resolve));
const code = { session_id: 'new', code: '012-345-678', expires_at: '', org_name: 'test' };

test('발급 연타를 무시하고 이전 코드의 늦은 pending 뒤 새 코드만 다시 폴링한다', async t => {
  const { controller, consent } = support(t);
  const old = Promise.withResolvers();
  const issued = Promise.withResolvers();
  controller.api.supportPoll = () => old.promise;
  const issue = t.mock.method(RemoteApi.prototype, 'supportCode', () => issued.promise);
  const poll = t.mock.method(RemoteApi.prototype, 'supportPoll', async () => ({ session: { status: 'expired' } }));
  const first = controller.poll();
  const a = controller.newCode();
  const b = controller.newCode();
  await flush();
  assert.equal(issue.mock.callCount(), 1);
  issued.resolve(code);
  await Promise.all([a, b]);
  assert.equal(controller.cred.sessionId, 'new');
  old.resolve({ session: { status: 'pending' } });
  await first;
  await flush();
  assert.equal(consent.mock.callCount(), 0);
  assert.equal(poll.mock.callCount(), 1);
  assert.equal(poll.mock.calls[0].arguments[0].sessionId, 'new');
  assert.equal(controller.view.phase, 'expired');
});

test('발급 도중 창을 닫으면 뒤늦게 받은 코드를 한 번 폐기하고 폴링하지 않는다', async t => {
  const ctl = new SupportController('https://example.com', null, async () => {});
  const issued = Promise.withResolvers();
  t.mock.method(RemoteApi.prototype, 'supportCode', () => issued.promise);
  const end = t.mock.method(RemoteApi.prototype, 'supportEnd', async () => {});
  const poll = t.mock.method(ctl, 'poll', async () => {});
  const issuing = ctl.newCode();
  await flush();
  const closing = ctl.shutdown();
  issued.resolve(code);
  await Promise.all([issuing, closing, ctl.shutdown()]);
  assert.equal(end.mock.callCount(), 1);
  assert.equal(poll.mock.callCount(), 0);
  assert.equal(ctl.cred, null);
});

for (const status of [401, 403, 404]) {
  test(`코드 대기 중 HTML ${status} 응답은 발급 정보를 비우고 오류로 끝낸다`, async t => {
    const { controller } = support(t);
    const fetch = t.mock.fn(async () => new Response('<html>', { status }));
    controller.api = new RemoteApi('https://example.com', fetch);
    await controller.poll();
    assert.equal(fetch.mock.callCount(), 1);
    assert.equal(controller.cred, null);
    assert.deepEqual(controller.view, { phase: 'error', message: '이 서버에서는 원격 지원을 쓸 수 없습니다' });
  });
}

for (const status of [0, 409, 503]) {
  test(`허용 응답 실패(${status}) 시 거부와 구분하고 한 번만 종료한다`, async t => {
    const { controller, start, end } = support(t);
    const cred = controller.cred;
    controller.api.supportDecision = async () => { throw status ? new HttpError(status, '') : new Error('lost'); };
    let atEnd;
    end.mock.mockImplementation(async () => { atEnd = controller.cred; });
    await controller.poll();
    const reason = status === 409 ? 'cancelled' : 'failed';
    assert.equal(start.mock.callCount(), 0);
    assert.equal(controller.view.reason, reason);
    assert.equal(controller.cred, null);
    await controller.shutdown();
    assert.equal(end.mock.callCount(), 1);
    assert.deepEqual(end.mock.calls[0].arguments, [cred, { reason }]);
    assert.equal(atEnd, cred);
  });
}

test('사용자 거부는 그대로 denied로 끝낸다', async t => {
  const { controller, consent, end } = support(t);
  consent.mock.mockImplementation(async () => false);
  await controller.poll();
  assert.equal(controller.view.reason, 'denied');
  assert.equal(end.mock.callCount(), 0);
});

test('본창 종료는 동의를 즉시 거부하고 중복 종료 호출은 같은 요청을 기다린다', async t => {
  const { controller, consent, end } = support(t);
  const decision = Promise.withResolvers();
  const released = Promise.withResolvers();
  consent.mock.mockImplementation(() => decision.promise);
  const answer = t.mock.method(windows, 'answerConsent', v => decision.resolve(v));
  end.mock.mockImplementation(() => released.promise);
  const decide = t.mock.method(controller.api, 'supportDecision');
  const polling = controller.poll();
  await flush();
  assert.equal(controller.view.phase, 'pending');
  const closing = controller.shutdown();
  assert.equal(answer.mock.calls[0].arguments[0], false);
  assert.equal(controller.shutdown(), closing);
  await polling;
  assert.equal(decide.mock.callCount(), 0);
  assert.equal(end.mock.callCount(), 1);
  released.resolve();
  await closing;
});

test('서버 주소는 재시도 발급 성공 뒤에 저장하고 저장 실패에도 코드를 표시한다', async t => {
  const save = t.mock.fn(async () => { throw new Error('read only'); });
  const ctl = new SupportController('', null, save);
  const issue = t.mock.method(RemoteApi.prototype, 'supportCode', async () => { throw new Error('offline'); });
  const poll = t.mock.method(ctl, 'poll', async () => {});
  await ctl.setServer('https://example.com/path');
  assert.equal(ctl.view.phase, 'error');
  assert.equal(ctl.payload().canChangeServer, true);
  assert.equal(save.mock.callCount(), 0);
  issue.mock.mockImplementation(async () => code);
  await ctl.newCode();
  assert.deepEqual(save.mock.calls[0].arguments, ['https://example.com']);
  assert.equal(ctl.view.code, code.code);
  assert.equal(poll.mock.callCount(), 1);
  const baked = new SupportController('https://example.com', null, save, true);
  assert.equal(baked.payload().canChangeServer, false);
  await baked.setServer('https://localhost');
  assert.equal(baked.server, 'https://example.com');
});

test('연결 준비 → 송출 → 로컬 종료 화면은 서버 보고를 기다리지 않는다', async t => {
  const pending = Promise.withResolvers();
  const { controller, end } = support(t, () => pending.promise);
  const reporting = Promise.withResolvers();
  end.mock.mockImplementation(() => reporting.promise);
  const polling = controller.poll();
  await flush();
  assert.equal(controller.view.phase, 'connecting');
  assert.equal(controller.payload().viewOnly, true);
  controller.session.opts.onConnected();
  assert.equal(controller.view.phase, 'active');
  const session = controller.session;
  await session.stop('host_stop');
  await session.stop('host_stop');
  assert.equal(controller.view.phase, 'ended');
  assert.equal(controller.view.reason, 'host_stop');
  assert.equal(end.mock.callCount(), 1);
  let closed = false;
  const shutdown = controller.shutdown().then(() => { closed = true; });
  await flush();
  assert.equal(closed, false);
  reporting.resolve();
  pending.resolve('active');
  await Promise.all([polling, shutdown]);
  assert.equal(closed, true);
});

test('코드 남은 시간은 서버 절대 시각이 아니라 이 PC 시계 기준 5분으로 잡는다(시계가 틀린 PC 에서 즉시 만료 방지)', async t => {
  const ctl = new SupportController('https://example.com', null, async () => {});
  // 서버 시각이 이 PC 보다 3시간 뒤처진 경우 — 서버 expires_at 을 그대로 쓰면 발급 즉시 만료로 보였다
  const skewed = { ...code, expires_at: new Date(Date.now() - 3 * 3600_000 + 300_000).toISOString() };
  t.mock.method(RemoteApi.prototype, 'supportCode', async () => skewed);
  t.mock.method(ctl, 'poll', async () => {});
  const before = Date.now();
  await ctl.newCode();
  assert.equal(ctl.view.phase, 'code');
  const left = new Date(ctl.view.expiresAt).getTime() - before;
  assert.ok(left > 290_000 && left <= 301_000, `left=${left}`);
});
