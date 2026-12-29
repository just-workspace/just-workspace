import { createRequire } from 'node:module';
import { EventEmitter } from 'node:events';

export const require = createRequire(import.meta.url);
export const electron = { ipcMain: { removeHandler() {}, removeListener() {} } };
require.cache[require.resolve('electron')] = { exports: electron };

export function desktop(t) {
  t.mock.timers.enable({ apis: ['Date', 'setTimeout', 'setInterval'], now: 1000 });
  const windows = [];
  const handlers = new Map();
  const ipcMain = Object.assign(new EventEmitter(), {
    handle: (name, fn) => handlers.set(name, fn),
    removeHandler: name => handlers.delete(name),
  });
  class BrowserWindow extends EventEmitter {
    constructor(options) {
      super();
      this.options = options;
      this.webContents = Object.assign(new EventEmitter(), { send: t.mock.fn(), reload: t.mock.fn() });
      windows.push(this);
    }
    loadFile() {}
    setAlwaysOnTop(...args) { this.top = args; }
    setContentProtection(value) { this.protected = value; }
    setClosable() {}
    isDestroyed() { return !!this.destroyed; }
    isVisible() { return !!this.visible; }
    showInactive() { this.visible = true; }
    destroy() { this.destroyed = true; this.emit('closed'); }
  }
  const displays = [1, 2, 3].map(id => ({
    id, scaleFactor: 1, size: { width: 100, height: 100 },
    bounds: { x: (id - 1) * 100, y: 0, width: 100, height: 100 },
    workArea: { x: 0, y: 0, width: 1000, height: 800 },
  }));
  const partition = {
    webRequest: { onBeforeSendHeaders() {} },
    setPermissionRequestHandler() {}, setPermissionCheckHandler() {},
    setDisplayMediaRequestHandler(fn) { this.capture = fn; },
  };
  Object.assign(electron, {
    BrowserWindow, ipcMain, nativeTheme: {}, app: {},
    clipboard: { writeText: t.mock.fn(async () => {}) },
    session: { fromPartition: () => partition },
    screen: {
      getAllDisplays: () => displays, getPrimaryDisplay: () => displays[0],
      dipToScreenRect: (_, rect) => rect, getCursorScreenPoint: () => ({}), getDisplayNearestPoint: () => displays[0],
    },
    desktopCapturer: { getSources: async () => displays.map(d => ({ id: 'screen' + d.id, display_id: String(d.id) })) },
  });
  const invoke = (channel, sender, ...args) => handlers.get('rd:' + channel)({ sender }, ...args);
  return { windows, ipcMain, partition, invoke };
}
