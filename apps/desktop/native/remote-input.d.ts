// jw_remote_input 애드온 타입(src/remote_input.cpp 정본).
export interface RemoteInputAddon {
  supported(): boolean;
  virtualScreen(): { x: number; y: number; w: number; h: number };
  mouseMove(x: number, y: number): boolean;
  mouseButton(button: 0 | 1 | 2, down: boolean): boolean;
  wheel(dx: number, dy: number): boolean;
  key(scancode: number, extended: boolean, down: boolean): boolean;
  secureDesktop(): boolean;
  /** 이 프로세스가 관리자 권한으로 실행 중인지 */
  elevated(): boolean;
  /** 맨 앞 창이 이 프로세스보다 높은 권한이라 입력이 막히는지(UIPI) */
  foregroundBlocked(): boolean;
}
export function load(): RemoteInputAddon | null;
