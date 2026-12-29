import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { stripTypeScriptTypes } from 'node:module';
import { runInNewContext } from 'node:vm';
import { EventEmitter } from 'node:events';

// 러너는 독립 IIFE로만 빌드되므로 LiveKit 경계만 가짜로 변환하여 같은 진입점을 실행한다.
const source = stripTypeScriptTypes(readFileSync(new URL('../src/runner/remote-runner.ts', import.meta.url), 'utf8'))
  .replace(/^import .* from 'livekit-client';/m, '');
const flush = () => new Promise(resolve => setImmediate(resolve));
const video = t => ({ stop: t.mock.fn() });
const stream = track => ({ getVideoTracks: () => [track] });

async function run(t, { present = false, support = true, capture } = {}) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout'], now: 1000 });
  const states = [], used = [], tracks = [];
  const room = Object.assign(new EventEmitter(), {
    remoteParticipants: new Map(present ? [['helper', {}]] : []),
    async connect() {}, async disconnect() {},
    localParticipant: { async publishTrack(track) { room.local = track; } },
  });
  const runner = {
    init: async () => ({ peer: 'helper', peerDeadline: support ? Date.now() + 60000 : 0 }),
    onSend() {}, onQuality() {}, onSwitch(f) { this.switch = f; }, onStop(f) { this.stop = f; },
    state: (...args) => states.push(args),
    source: async () => 'screen' + tracks.length,
    used: async (...args) => { used.push(args); return true; },
  };
  const mediaDevices = {
    getDisplayMedia: capture ?? (async () => {
      const track = video(t);
      tracks.push(track);
      return stream(track);
    }),
  };
  runInNewContext(source, {
    console: { warn() {} }, Date, setTimeout, clearTimeout, window: { rd: { runner } }, navigator: { mediaDevices },
    Room: class { constructor() { return room; } },
    RoomEvent: new Proxy({}, { get: (_, event) => event }),
    Track: { Source: { ScreenShare: 'screen' } },
    LocalVideoTrack: class {
      constructor(track) { this.mediaStreamTrack = track; }
      async replaceTrack(track) { this.mediaStreamTrack = track; }
      stop() { this.mediaStreamTrack.stop(); }
    },
  });
  await flush();
  return { states, room, runner, used, tracks, mediaDevices };
}

test('활성화 후 다른 참가자만 있으면 60초에 지원자 미입장으로 종료한다', async t => {
  const { states, room } = await run(t);
  room.emit('ParticipantConnected', { identity: 'other' });
  t.mock.timers.tick(59999);
  assert.deepEqual(states, [['connected']]);
  t.mock.timers.tick(1);
  assert.deepEqual(states.at(-1), ['closed', 'peer_left']);
});

test('이미 입장한 지원자와 재입장을 인식하고 마지막 이탈 후 60초를 센다', async t => {
  const { states, room } = await run(t, { present: true });
  const peer = { identity: 'helper' };
  room.emit('ParticipantDisconnected', { identity: 'other' });
  t.mock.timers.tick(61000);
  room.emit('ParticipantDisconnected', peer);
  t.mock.timers.tick(59999);
  room.emit('ParticipantConnected', peer);
  t.mock.timers.tick(61000);
  assert.deepEqual(states, [['peer_present'], ['connected'], ['peer_absent'], ['peer_present']]);
  room.emit('ParticipantDisconnected', peer);
  t.mock.timers.tick(60000);
  assert.deepEqual(states.at(-1), ['closed', 'peer_left']);
});

test('내 기기 러너에는 지원자 입장 타이머가 없다', async t => {
  const { states, room } = await run(t, { support: false });
  room.emit('ParticipantDisconnected', { identity: 'helper' });
  t.mock.timers.tick(120000);
  assert.deepEqual(states, [['connected']]);
});

test('초기 캡처 30초 초과를 보고하고 뒤늦은 트랙을 폐기한다', async t => {
  const capture = Promise.withResolvers();
  const { states } = await run(t, { capture: () => capture.promise });
  t.mock.timers.tick(30000);
  await flush();
  assert.deepEqual(states, [['failed', 'capture timeout']]);
  const late = video(t);
  capture.resolve(stream(late));
  await flush();
  assert.equal(late.stop.mock.callCount(), 1);
  assert.equal(states.length, 1);
});

test('교체가 끝나야 실제 소스를 보고하고 실패 시 새 트랙만 폐기한다', async t => {
  const { runner, room, used, tracks } = await run(t);
  const replaced = Promise.withResolvers();
  room.local.replaceTrack = async track => { await replaced.promise; room.local.mediaStreamTrack = track; };
  const first = runner.switch({ seq: 1, deadline: Date.now() + 2000 });
  await flush();
  assert.deepEqual(used, [['screen1']]);
  replaced.resolve();
  await first;
  assert.deepEqual(used.at(-1), ['screen2', 1]);
  assert.equal(tracks[0].stop.mock.callCount(), 1);
  room.local.replaceTrack = async () => { throw new Error('replace'); };
  await runner.switch({ seq: 2, deadline: Date.now() + 2000 });
  assert.deepEqual(used.at(-1), [null, 2]);
  assert.equal(tracks[1].stop.mock.callCount(), 0);
  assert.equal(tracks[2].stop.mock.callCount(), 1);
});

test('메인이 시한이 지난 교체를 거부하면 이전 트랙으로 복원한다', async t => {
  const { runner, room, tracks } = await run(t);
  runner.used = async () => false;
  await runner.switch({ seq: 1, deadline: Date.now() + 2000 });
  assert.equal(room.local.mediaStreamTrack, tracks[0]);
  assert.equal(tracks[0].stop.mock.callCount(), 0);
  assert.equal(tracks[1].stop.mock.callCount(), 1);
});

test('내 기기(설치판)도 모니터 전환 시 실제로 캡처한 소스를 보고하고 새 화면을 송출한다', async t => {
  const { runner, room, used, tracks } = await run(t, { support: false });
  await runner.switch({ seq: 1, deadline: Date.now() + 2000 });
  assert.deepEqual(used.at(-1), ['screen2', 1]);
  assert.equal(room.local.mediaStreamTrack, tracks[1]);
  assert.equal(tracks[0].stop.mock.callCount(), 1);
});
