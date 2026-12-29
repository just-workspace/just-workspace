/**
 * 퀵런처·데스크톱 설정 IPC 의 발신자 판정 — 순수 함수.
 *
 * `window.jwDesktop` 은 서버가 내려준 웹 코드가 호출한다. 메인은 전송한 webContents 와 그 프레임 주소를 대조해
 * 본문 웹뷰(셸)·퀵런처 창에서 서버 출처로 온 것만 받는다. 퀵런처가 서버에 연결하지 못했을 때 표시하는 로컬 안내 화면
 * (renderer/quick-offline.html)은 "다시 연결·닫기·크기" 만 사용할 수 있다.
 */

export type SenderRole = 'shell' | 'launcher' | 'offline';

export type QuickMethod =
  | 'prefs' // 설정 읽기·바꾸기·단축키 받기 동안 풀기
  | 'launcher' // 캡처·닫기·크기·앱에서 열기
  | 'offline'; // 다시 연결·닫기·크기

const ALLOWED: Record<SenderRole, readonly QuickMethod[]> = {
  shell: ['prefs'],
  launcher: ['prefs', 'launcher', 'offline'],
  offline: ['offline'],
};

export function senderRole(
  sender: { id: number; url: string; isMainFrame: boolean },
  ids: { shell: number; launcher: number },
  isServerUrl: (url: string) => boolean,
  offlineUrl: string,
): SenderRole | null {
  if (!sender.isMainFrame) return null;
  if (sender.id === ids.launcher) {
    if (isServerUrl(sender.url)) return 'launcher';
    if (sameFile(sender.url, offlineUrl)) return 'offline';
    return null;
  }
  if (sender.id === ids.shell && isServerUrl(sender.url)) return 'shell';
  return null;
}

export function allowed(role: SenderRole | null, method: QuickMethod): boolean {
  return !!role && ALLOWED[role].includes(method);
}

/** file:// 주소 비교 — 쿼리·해시는 빼고 경로만 */
function sameFile(a: string, b: string): boolean {
  try {
    const x = new URL(a);
    const y = new URL(b);
    return x.protocol === 'file:' && y.protocol === 'file:' && decodeURIComponent(x.pathname).toLowerCase() === decodeURIComponent(y.pathname).toLowerCase();
  } catch {
    return false;
  }
}
