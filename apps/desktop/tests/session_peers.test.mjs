// HiresSession — 피어별 재생 이득(사람별 음량·나만 음소거)과 재접속 welcome 뒤 구버전 피어 정리. 장치·애드온 없이 믹서·제어 경로만 판정한다
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { HiresSession } = require('../dist/main/nativeAudio/session.js');

/** s16 스테레오 프레임(같은 값으로 채움) */
function s16Frame(frames, value) {
  const b = new Uint8Array(frames * 2 * 2);
  const v = new DataView(b.buffer);
  for (let i = 0; i < frames * 2; i++) v.setInt16(i * 2, value, true);
  return b;
}
const firstSample = (bytes) => new DataView(bytes.buffer, bytes.byteOffset).getInt16(0, true);

function fakeRx(peer, bytes) {
  return { peer, rate: 48000, channels: 2, streamFormat: 's16', resampler: null, fifo: [], jitter: { pull: () => ({ bytes, kind: 'ok' }) } };
}

test('이득 1 이면 바이트 그대로(빠른 길), 0.5 면 절반, 0 이면 무음', () => {
  const s = new HiresSession();
  const frame = s16Frame(480, 10000);
  s.rx.set(2, fakeRx(2, frame));
  const out1 = s.mixOnce(480, frame.byteLength, 's16', 2, 48000);
  assert.equal(out1, frame);   // 같은 버퍼 — 변환 없음
  s.setPeerGain(2, 0.5);
  const out2 = s.mixOnce(480, frame.byteLength, 's16', 2, 48000);
  assert.ok(Math.abs(firstSample(out2) - 5000) <= 1, `got ${firstSample(out2)}`);
  s.setPeerGain(2, 0);
  assert.equal(firstSample(s.mixOnce(480, frame.byteLength, 's16', 2, 48000)), 0);
  s.setPeerGain(2, 1);
  assert.equal(s.peerGain(2), 1);
  assert.equal(s.mixOnce(480, frame.byteLength, 's16', 2, 48000), frame);
});

test('두 사람 중 한 명만 음소거하면 다른 사람 소리만 남는다', () => {
  const s = new HiresSession();
  s.rx.set(2, fakeRx(2, s16Frame(480, 8000)));
  s.rx.set(3, fakeRx(3, s16Frame(480, 4000)));
  s.setPeerGain(2, 0);
  const out = s.mixOnce(480, 480 * 4, 's16', 2, 48000);
  assert.ok(Math.abs(firstSample(out) - 4000) <= 1, `got ${firstSample(out)}`);
});

test('이득은 0..2 로 자른다 · 잘못된 값은 1', () => {
  const s = new HiresSession();
  s.setPeerGain(5, 9);
  assert.equal(s.peerGain(5), 2);
  s.setPeerGain(5, -1);
  assert.equal(s.peerGain(5), 0);
  s.setPeerGain(5, Number.NaN);
  assert.equal(s.peerGain(5), 1);
});

test('재접속 welcome 에 없는 피어는 수신 상태·이득을 지우고 peer_left 를 낸다', () => {
  const s = new HiresSession();
  const events = [];
  s.on('event', (ev) => events.push(ev));
  const tr = { kind: 'websocket', close() {} };
  s.onWelcome(tr, { peer: 1, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }, { peer: 3, uid: 'u3', identity: 'lk-3', transport: 'websocket' }] });
  s.rx.set(2, fakeRx(2, s16Frame(480, 1)));
  s.rx.set(3, fakeRx(3, s16Frame(480, 1)));
  s.setPeerGain(3, 0);
  events.length = 0;
  // 끊긴 사이 3 이 나갔다 — 새 welcome 에는 2 만
  s.onWelcome({ kind: 'webtransport', close() {} }, { peer: 7, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }] });
  assert.deepEqual([...s.rx.keys()], [2]);
  assert.equal(s.peerGain(3), 1);
  assert.deepEqual(s.getPeers().map((p) => p.peer), [2]);
  const left = events.filter((e) => e.type === 'peer_left');
  assert.deepEqual(left.map((e) => e.peer), [3]);
  assert.equal(events.at(-1).type, 'connected');
});
