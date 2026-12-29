import { test } from 'node:test';
import assert from 'node:assert/strict';
import { EventEmitter } from 'node:events';
import { createRequire } from 'node:module';
import { runInNewContext } from 'node:vm';

const require = createRequire(import.meta.url);
let bar;
class Bar extends EventEmitter {
  constructor() { super(); bar = this; }
  webContents = {};
  setAlwaysOnTop() {}
  setVisibleOnAllWorkspaces() {}
  loadFile() {}
  showInactive() {}
  isDestroyed() { return false; }
  destroy() { this.emit('closed'); }
}
const electron = {
  BrowserWindow: Bar,
  screen: { getCursorScreenPoint() {}, getDisplayNearestPoint: () => ({ workArea: {} }) },
};
require.cache[require.resolve('electron')] = { exports: electron };
const { setCaptureActive, stopCaptures, isShareBarOpen } = require('../dist/main/windows/shareBar.js');

function renderer() {
  const wc = new EventEmitter();
  wc.isDestroyed = () => false;
  const ipc = new EventEmitter();
  wc.send = (channel) => ipc.emit(channel);
  ipc.send = (channel, active) => {
    assert.equal(channel, 'share:active');
    setCaptureActive(wc, active);
  };
  const devices = { getDisplayMedia: async (stream) => stream };
  const streams = [];
  class MediaStream extends EventTarget {
    constructor(tracks) { super(); this.tracks = tracks; streams.push(this); }
    get active() { return this.tracks.some(track => track.readyState === 'live'); }
    getTracks() { return this.tracks; }
  }
  const contextBridge = {
    executeInMainWorld: ({ func, args }) =>
      runInNewContext(`(${func})`, { navigator: { mediaDevices: devices }, MediaStream, Event })(...args),
  };
  const preload = require.resolve('../dist/preload/share.js');
  const source = require('node:fs').readFileSync(preload, 'utf8');
  runInNewContext(source, {
    exports: {}, process: { isMainFrame: true }, require: () => ({ contextBridge, ipcRenderer: ipc }),
  });
  return { wc, devices, streams };
}

class Track extends EventTarget {
  readyState = 'live';
  stop() { this.readyState = 'ended'; }
}

test('공유 창의 영상·소리를 중지하고 마지막 트랙 종료 확인 후 막대를 닫는다', async () => {
  const { devices, streams } = renderer();
  const video = new Track();
  const audio = new Track();
  let ended = 0;
  video.addEventListener('ended', () => { ended += 1; });
  const stream = { getTracks: () => [video, audio] };
  assert.equal(await devices.getDisplayMedia(stream), stream);
  assert.ok(isShareBarOpen());
  stopCaptures({});
  assert.equal(video.readyState, 'live');
  stopCaptures(bar.webContents);
  assert.equal(video.readyState, 'ended');
  assert.equal(audio.readyState, 'ended');
  assert.equal(ended, 1);
  // 트랙이 모두 ended 가 된 뒤에 막대를 닫는다(inactive 이벤트가 오지 않아도).
  assert.equal(isShareBarOpen(), false);
  // 뒤늦은 inactive 는 무해하다.
  streams[0].dispatchEvent(new Event('inactive'));
  assert.equal(isShareBarOpen(), false);
});

test('웹앱이 스스로 트랙을 멈추면(inactive) 막대를 닫는다', async () => {
  const { devices, streams } = renderer();
  const video = new Track();
  await devices.getDisplayMedia({ getTracks: () => [video] });
  assert.ok(isShareBarOpen());
  video.stop();
  streams[0].dispatchEvent(new Event('inactive'));
  assert.equal(isShareBarOpen(), false);
});

test('웹뷰와 회의 창의 종료·탐색을 따로 처리한다', async () => {
  const view = renderer();
  const meeting = renderer();
  const video = new Track();
  await view.devices.getDisplayMedia({ getTracks: () => [video] });
  await meeting.devices.getDisplayMedia({ getTracks: () => [new Track()] });
  video.stop();
  view.streams[0].dispatchEvent(new Event('inactive'));
  assert.ok(isShareBarOpen());
  meeting.wc.emit('did-navigate');
  assert.equal(isShareBarOpen(), false);
});
