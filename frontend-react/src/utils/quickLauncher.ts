/**
 * 데스크톱 퀵런처(/desktop/quick) 순수 도우미 — 답 접기 판정·캡처 → 파일·연결 끊김 판정.
 */
import { errorStatus } from '~/lib/api'
import type { DesktopCaptureMode } from '~/lib/desktopBridge'

/** 답이 이 줄 수를 넘으면 접고 [앱에서 이어 보기] */
export const FOLD_LINES = 6
/** 본문 줄 높이(px) */
export const LINE_PX = 24
/** 접었을 때 보이는 높이 */
export const FOLDED_PX = 168

/** 접을까 — 그려진 높이(있으면)가 6줄을 넘거나, 글의 줄 수가 6을 넘으면 */
export function shouldFold(text: string, renderedPx = 0): boolean {
  if (renderedPx > FOLD_LINES * LINE_PX + LINE_PX / 2) return true
  const lines = (text || '').split('\n').filter(l => l.trim()).length
  return lines > FOLD_LINES
}

/** 캡처 바이트 → 올릴 파일(보내기 전까지 이 컴퓨터 메모리에만 있다) */
export function captureToFile(c: { png: Uint8Array; name: string }): File {
  // 다른 창(프리로드)에서 온 버퍼라 복사해 유지한다 — 원래 버퍼가 해제돼도 파일은 남는다
  const bytes = new Uint8Array(c.png)
  return new File([bytes], c.name || 'capture.png', { type: 'image/png' })
}

/** 캡처 칩 이름 키(i18n desktopApp.quick.capture.<mode>) */
export function captureModeKey(mode: DesktopCaptureMode): string {
  return `desktopApp.quick.capture.${mode === 'screen' || mode === 'window' ? mode : 'region'}`
}

/** 서버에 못 닿았나 — 응답 없음(네트워크) 또는 앞단이 백엔드를 못 찾음(502·503·504) */
export function isUnreachable(e: unknown): boolean {
  const s = errorStatus(e)
  return s === undefined || s === 0 || s === 502 || s === 503 || s === 504
}
