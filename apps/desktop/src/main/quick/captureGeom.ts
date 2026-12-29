/**
 * 화면 캡처 좌표 계산 — 순수 함수.
 *
 * 영역 선택 창은 디스플레이 하나를 DIP(논리 픽셀)로 덮는다. 캡처 이미지는 물리 픽셀(배율 125%·150% 면 더 크다)이고,
 * desktopCapturer 가 요청한 크기와 다르게 줄 때도 있다. 그래서 배율을 "이미지 폭 ÷ 디스플레이 폭" 으로 다시 잰다.
 */

export interface Rect { x: number; y: number; width: number; height: number }
export interface Size { width: number; height: number }

/** 이보다 작은 영역은 실수로 누른 것으로 판정한다(DIP) */
export const MIN_REGION = 8;

/** 끌어 그린 두 점 → 정규화한 사각형(음수 폭 없음), 디스플레이 안으로 자른다 */
export function rectFromDrag(a: { x: number; y: number }, b: { x: number; y: number }, display: Size): Rect {
  const clamp = (v: number, max: number) => Math.min(Math.max(v, 0), max);
  const x1 = clamp(Math.min(a.x, b.x), display.width);
  const y1 = clamp(Math.min(a.y, b.y), display.height);
  const x2 = clamp(Math.max(a.x, b.x), display.width);
  const y2 = clamp(Math.max(a.y, b.y), display.height);
  return { x: x1, y: y1, width: x2 - x1, height: y2 - y1 };
}

/**
 * DIP 영역 → 이미지 픽셀 영역. 범위 밖·너무 작은 영역은 null.
 * 결과는 정수이고 이미지 안에 있다(nativeImage.crop 은 밖으로 나가면 빈 이미지를 준다).
 */
export function regionToImageRect(r: Rect, display: Size, image: Size): Rect | null {
  if (![r.x, r.y, r.width, r.height].every(Number.isFinite)) return null;
  if (display.width <= 0 || display.height <= 0 || image.width <= 0 || image.height <= 0) return null;
  if (r.width < MIN_REGION || r.height < MIN_REGION) return null;
  const sx = image.width / display.width;
  const sy = image.height / display.height;
  const x = Math.max(0, Math.floor(r.x * sx));
  const y = Math.max(0, Math.floor(r.y * sy));
  const x2 = Math.min(image.width, Math.ceil((r.x + r.width) * sx));
  const y2 = Math.min(image.height, Math.ceil((r.y + r.height) * sy));
  if (x2 - x < 1 || y2 - y < 1) return null;
  return { x, y, width: x2 - x, height: y2 - y };
}

/** 디스플레이 전체를 물리 픽셀로 받을 크기 — desktopCapturer thumbnailSize */
export function physicalSize(display: Size, scaleFactor: number): Size {
  const s = Number.isFinite(scaleFactor) && scaleFactor > 0 ? scaleFactor : 1;
  return { width: Math.round(display.width * s), height: Math.round(display.height * s) };
}

/**
 * 캡처할 화면 소스 선택 — display_id 가 맞는 것, 없으면(일부 리눅스는 비어 있다) 순서상 같은 자리, 그래도 없으면 첫 번째.
 */
export function pickScreenSource<T extends { id: string; display_id: string }>(
  sources: T[],
  displayId: number | string,
  displayIndex: number,
): T | null {
  if (!sources.length) return null;
  return sources.find((s) => s.display_id === String(displayId))
    ?? (sources.every((s) => !s.display_id) ? sources[displayIndex] : undefined)
    ?? sources[0];
}
