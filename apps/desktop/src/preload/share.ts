import { contextBridge, ipcRenderer } from 'electron';

// 웹 코드와 같은 실행 환경에서 캡처 트랙만 보관한다. 창에 IPC API 를 노출하지 않는다.
function watchDisplayMedia(report: (active: boolean) => void) {
  const devices = navigator.mediaDevices;
  if (!devices?.getDisplayMedia) return;
  const capture = devices.getDisplayMedia.bind(devices);
  const streams = new Set<MediaStream>();
  devices.getDisplayMedia = async (options) => {
    const stream = await capture(options);
    // 웹앱이 원래 스트림에서 트랙을 빼더라도 종료까지 같은 트랙을 추적한다.
    const tracked = new MediaStream(stream.getTracks());
    if (tracked.active) {
      streams.add(tracked);
      if (streams.size === 1) report(true);
      // 웹앱이 스스로 트랙을 중지한 경우. 이미 정리한 스트림이면 다시 알리지 않는다.
      tracked.addEventListener('inactive', () => {
        if (streams.delete(tracked) && !streams.size) report(false);
      }, { once: true });
    }
    return stream;
  };
  return () => {
    for (const stream of streams) {
      for (const track of stream.getTracks()) {
        if (track.readyState === 'ended') continue;
        track.stop();
        // stop() 은 ended 를 발생시키지 않는다. LiveKit 도 송출을 해제하도록 통지한다.
        track.dispatchEvent(new Event('ended'));
      }
    }
    // stop() 직후 트랙은 동기적으로 ended 다. 비표준 inactive 이벤트에 기대지 않고 바로 종료를 통지한다.
    if (streams.size) {
      streams.clear();
      report(false);
    }
  };
}

if (process.isMainFrame) {
  const stop = contextBridge.executeInMainWorld({
    func: watchDisplayMedia,
    args: [(active: boolean) => ipcRenderer.send('share:active', active)],
  });
  if (stop) ipcRenderer.on('share:stopped', () => stop());
}
