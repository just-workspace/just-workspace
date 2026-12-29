/**
 * 전역 단축키 등록 관리 — Electron globalShortcut 을 주입받는다(테스트는 가짜를 넣는다).
 *
 * register 가 false 를 반환하면 다른 앱(또는 OS)이 그 조합을 이미 잡고 있다. 그 상태를 'conflict' 로 남겨
 * 설정 화면이 "다른 앱이 이 단축키를 사용하고 있습니다" 를 표시한다. 값은 삭제하지 않는다 — 어떤 조합이 막혔는지 보여야 하고,
 * 그 앱을 끄면 다음 적용 때 다시 등록된다.
 *
 * 설정 화면에서 새 키를 받는 동안에는 전부 해제해 유지한다(suspend). 안 그러면 이미 걸린 조합을 누를 때 OS 가 먼저 가져가
 * 웹 화면은 키를 받지 못한다.
 */
import { normalizeAccelerator, sameCombo, SHORTCUT_ACTIONS, type ShortcutAction } from './accelerator';
import type { DesktopPrefs } from './prefs';

export interface Registrar {
  register(accelerator: string, fn: () => void): boolean;
  unregister(accelerator: string): void;
}

export type ShortcutStatus = 'ok' | 'conflict' | 'off' | 'suspended';

export interface ShortcutView {
  action: ShortcutAction;
  accelerator: string | null;
  status: ShortcutStatus;
}

export type SetShortcutError = 'invalid' | 'duplicate';

export class ShortcutManager {
  private registered = new Map<ShortcutAction, string>();
  private status = new Map<ShortcutAction, ShortcutStatus>();
  private suspended = false;

  constructor(
    private readonly reg: Registrar,
    private readonly handlers: Record<ShortcutAction, () => void>,
  ) {}

  /** 설정대로 다시 등록한다. 변경된 것만이 아니라 전부 해제하고 다시 — register 결과가 곧 상태다 */
  apply(prefs: DesktopPrefs): ShortcutView[] {
    this.releaseAll();
    for (const a of SHORTCUT_ACTIONS) {
      const acc = prefs.shortcuts[a];
      if (!acc) { this.status.set(a, 'off'); continue; }
      if (this.suspended) { this.status.set(a, 'suspended'); continue; }
      let ok = false;
      try {
        ok = this.reg.register(acc, () => this.handlers[a]());
      } catch {
        ok = false; // 형식 오류도 등록 실패로 판정한다(normalize 를 통과하였으면 나오지 않는다)
      }
      if (ok) this.registered.set(a, acc);
      this.status.set(a, ok ? 'ok' : 'conflict');
    }
    return this.view(prefs);
  }

  view(prefs: DesktopPrefs): ShortcutView[] {
    return SHORTCUT_ACTIONS.map((a) => ({
      action: a,
      accelerator: prefs.shortcuts[a],
      status: prefs.shortcuts[a] ? this.status.get(a) ?? 'off' : 'off',
    }));
  }

  /** 새 키 받는 동안 전부 해제 / 다시 등록 */
  suspend(on: boolean, prefs: DesktopPrefs): ShortcutView[] {
    this.suspended = on;
    return this.apply(prefs);
  }

  get isSuspended(): boolean {
    return this.suspended;
  }

  releaseAll(): void {
    for (const acc of this.registered.values()) {
      try { this.reg.unregister(acc); } catch { /* 이미 풀렸다 */ }
    }
    this.registered.clear();
  }

  /**
   * 한 동작의 단축키를 변경한 새 설정. 형식이 틀리거나 다른 동작과 겹치면 오류.
   * 저장·적용은 호출부가 한다.
   */
  static withShortcut(
    prefs: DesktopPrefs,
    action: ShortcutAction,
    raw: unknown,
    platform: string,
  ): { prefs: DesktopPrefs } | { error: SetShortcutError } {
    if (!SHORTCUT_ACTIONS.includes(action)) return { error: 'invalid' };
    let acc: string | null = null;
    if (raw !== null) {
      acc = normalizeAccelerator(raw);
      if (!acc) return { error: 'invalid' };
      for (const other of SHORTCUT_ACTIONS) {
        const v = prefs.shortcuts[other];
        if (other !== action && v && sameCombo(v, acc, platform)) return { error: 'duplicate' };
      }
    }
    return { prefs: { ...prefs, shortcuts: { ...prefs.shortcuts, [action]: acc } } };
  }
}
