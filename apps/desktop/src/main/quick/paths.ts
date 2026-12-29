/** 앱 내부 경로('/x')만 — 바깥 주소·'//host'·역슬래시는 버린다(웹 desktopBridge.isAppPath 와 같은 규칙) */
export function isAppPathString(p: unknown): p is string {
  return typeof p === 'string' && p.length <= 2048 && p.startsWith('/') && !p.startsWith('//') && !p.includes('\\');
}
