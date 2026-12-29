/**
 * 2단계 인증·재인증의 안내 문구. 로그인 화면과 재인증 창이 공용한다.
 * 남은 시도 횟수와 잠금 해제 시각은 서버 응답의 값을 표시한다.
 */
export type Translate = (key: string, named?: Record<string, unknown>) => string

export interface Msg { title: string; body?: string; tone: 'danger' | 'warning' | 'info' }

/** 지금부터 seconds 초 후의 HH:MM(잠금 해제 시각) */
export function untilClock(seconds: number, now: number = Date.now()): string {
  const d = new Date(now + Math.max(0, seconds) * 1000)
  return `${String(d.getHours()).padStart(2, '0')}:${String(d.getMinutes()).padStart(2, '0')}`
}

/** 응답의 Retry-After(초) */
export function retryAfterSeconds(e: unknown): number | null {
  const n = Number((e as { response?: Response } | null)?.response?.headers?.get?.('retry-after'))
  return Number.isFinite(n) && n > 0 ? n : null
}

/** 응답 본문의 remaining_attempts */
export function remainingAttempts(e: unknown): number | null {
  const v = (e as { data?: { remaining_attempts?: unknown } } | null)?.data?.remaining_attempts
  return typeof v === 'number' ? v : null
}

export function errorDetail(e: unknown): string {
  const d = (e as { data?: { detail?: unknown } } | null)?.data?.detail
  return typeof d === 'string' ? d : ''
}

const join = (...parts: (string | false)[]) => parts.filter(Boolean).join(' ')
const remaining = (t: Translate, n: number | null) => (n == null ? '' : t('auth.mfa.remaining', { n }))

/** 연속 실패로 잠긴 상태 */
export function lockedMessage(t: Translate, seconds: number | null, context: 'login' | 'stepup'): Msg {
  const at = seconds ? untilClock(seconds) : ''
  if (context === 'stepup') return { tone: 'danger', title: t('auth.stepup.lockedTitle'), body: at ? t('auth.stepup.lockedBody', { at }) : t('auth.stepup.lockedBodyNoTime') }
  return { tone: 'danger', title: t('auth.mfa.lockedTitle'), body: at ? t('auth.mfa.lockedBody', { at }) : t('auth.mfa.lockedBodyNoTime') }
}

export type CodeKind = 'totp' | 'recovery' | 'duoPasscode'

/** 코드가 올바르지 않은 경우 */
export function wrongCodeMessage(t: Translate, left: number | null, kind: CodeKind): Msg {
  return {
    tone: 'danger',
    title: kind === 'recovery' ? t('auth.mfa.recoveryWrong') : t('auth.mfa.codeWrong'),
    body: join(kind === 'totp' && t('auth.mfa.codeWrongHint'), remaining(t, left)) || undefined,
  }
}

/** /login?duo_error=…(Duo 콜백의 실패) */
export function duoErrorMessage(t: Translate, code: string, left: number | null): Msg {
  switch (code) {
    case 'denied': return { tone: 'danger', title: t('auth.mfa.duoDenied'), body: join(t('auth.mfa.duoDeniedBody'), remaining(t, left)) }
    case 'state': return { tone: 'info', title: t('auth.mfa.duoExpired'), body: t('auth.mfa.duoExpiredBody') }
    case 'browser': return { tone: 'info', title: t('auth.mfa.duoBrowser'), body: t('auth.mfa.duoBrowserBody') }
    case 'unavailable': return { tone: 'danger', title: t('auth.mfa.duoDown'), body: t('auth.mfa.duoDownBody') }
    case 'session':
    case 'user': return { tone: 'danger', title: t('auth.mfa.duoSession'), body: t('auth.mfa.duoSessionBody') }
    default: return { tone: 'danger', title: t('auth.mfa.duoFailed'), body: join(t('auth.mfa.duoFailedBody'), remaining(t, left)) }
  }
}

const IDP_ERRORS = [
  'unknown', 'unavailable', 'denied', 'state', 'browser', 'session', 'inactive', 'domain', 'email_unverified', 'no_account', 'account_exists',
  'mail_conflict', 'no_subject', 'linked_elsewhere', 'already_linked', 'not_linked', 'not_reauthenticated',
]

/** 외부 IdP 의 실패(/login?idp_error=…, 설정의 계정 연결, 시험 로그인) */
export function idpErrorMessage(t: Translate, code: string): Msg {
  const key = IDP_ERRORS.includes(code) ? code : 'failed'
  return { tone: key === 'state' || key === 'browser' ? 'info' : 'danger', title: t(`auth.idp.${key}`), body: t(`auth.idp.${key}Body`) }
}

/** 로그인 직후 한 번 표시하는 안내(로그인 응답의 notice) */
export function loginNoticeMessage(t: Translate, notice: string): Msg | null {
  if (notice === 'duo_failopen') return { tone: 'warning', title: t('auth.mfa.failopenTitle'), body: t('auth.mfa.failopenBody') }
  if (notice === 'break_glass') return { tone: 'warning', title: t('auth.mfa.breakGlassTitle'), body: t('auth.mfa.breakGlassBody') }
  return null
}

/** Duo 화면이나 외부 IdP 에서 돌아온 재인증의 실패(?stepup_error=…) */
export function stepUpErrorMessage(t: Translate, reason: string, left: number | null): Msg {
  if (reason === 'not_linked' || reason === 'not_reauthenticated') return idpErrorMessage(t, reason)
  if (reason === 'denied') return { tone: 'danger', title: t('auth.stepup.duoDenied'), body: join(t('auth.stepup.duoDeniedHint'), remaining(t, left)) }
  return { tone: 'danger', title: t('auth.stepup.failed'), body: join(t('auth.stepup.notPerformed'), remaining(t, left)) }
}
