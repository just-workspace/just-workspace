/**
 * 앱에서 로그아웃할 때 본문 웹(서버 사이트)의 로그인도 종료한다.
 *
 * 본문 웹은 앱의 토큰이 아니라 defaultSession 의 세션 쿠키(ws_session)로 로그인되어 있다.
 * 앱 토큰만 삭제하면 다음 사용자가 같은 PC 에서 로그인할 때까지 본문 웹이 이전 사용자 계정으로 남는다. 순서:
 *   1. 서버에 로그아웃을 전송한다 — 쿠키만 삭제하면 서버 쪽 세션(기기 목록의 세션)이 살아 남는다.
 *   2. 서버 출처의 쿠키·저장소를 삭제한다.
 * 어느 단계가 실패해도 로그아웃 자체는 진행한다.
 */
import { session } from 'electron';
import { CONFIG } from '../config';

export async function clearWebSession(): Promise<void> {
  const sess = session.defaultSession;
  let origin: string;
  try {
    origin = new URL(CONFIG.serverUrl).origin;
  } catch {
    return;
  }
  try {
    // 쿠키를 실어 전송한다(같은 세션). Origin 헤더가 없는 요청이라 서버 CSRF 검사에도 걸리지 않는다.
    await sess.fetch(`${origin}/api/auth/logout`, { method: 'POST' });
  } catch (e) {
    console.warn('[auth] 서버 로그아웃 실패 — 쿠키만 지운다', e);
  }
  try {
    await sess.clearStorageData({
      origin,
      storages: ['cookies', 'localstorage', 'indexdb', 'serviceworkers', 'cachestorage'],
    });
    // 상위 도메인에 심긴 쿠키(Domain=.example.com)는 origin 지정으로 안 삭제될 수 있다 — 남은 것을 하나씩
    const left = await sess.cookies.get({ url: `${origin}/` });
    for (const c of left) {
      const host = (c.domain || new URL(origin).hostname).replace(/^\./, '');
      const scheme = c.secure ? 'https' : new URL(origin).protocol.replace(':', '');
      await sess.cookies.remove(`${scheme}://${host}${c.path || '/'}`, c.name).catch(() => {});
    }
    await sess.cookies.flushStore();
  } catch (e) {
    console.warn('[auth] 웹 쿠키·저장소 지우기 실패', e);
  }
}
