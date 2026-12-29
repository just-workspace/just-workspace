/**
 * 관리 › 보안 › 2단계 인증(Duo) — 설정의 형식과 저장 본문 생성(순수 함수).
 * 서버는 비밀값을 "***" 또는 빈 값으로만 반환한다. 저장 본문에는 관리자가 새로 입력한 비밀값만 포함한다.
 */

export interface DuoCfg {
  enabled: boolean
  client_id: string
  has_client_secret: boolean
  api_host: string
  scope: 'all' | 'groups'
  groups: string[]
  mode: 'optional' | 'required'
  failmode: 'open' | 'closed'
  username_attr: 'username' | 'email'
  break_glass: string[]
  /** 정지·삭제되어 사용할 수 없는 비상 계정 */
  break_glass_unusable: string[]
  auth_api_ikey: string
  has_auth_api_skey: boolean
  redirect_uri: string
}

export interface DuoAdminCfg {
  ikey: string
  has_skey: boolean
  api_host: string
  api_host_override: string
  collect_enabled: boolean
  interval_minutes: number
  deprovision_action: 'off' | 'disable' | 'delete'
  collector: { last_run: number; ok: boolean; error: string | null; auth_total: number; denied: number; fraud: number } | null
}

const DUO_FIELDS = ['client_id', 'api_host', 'scope', 'groups', 'mode', 'failmode', 'username_attr', 'break_glass', 'auth_api_ikey'] as const
/** 화면의 필드 → 저장 본문의 이름 */
const ADMIN_FIELDS = { ikey: 'ikey', api_host_override: 'api_host', collect_enabled: 'collect_enabled', interval_minutes: 'interval_minutes', deprovision_action: 'deprovision_action' } as const

const changed = (a: unknown, b: unknown) => JSON.stringify(a) !== JSON.stringify(b)

function withSecrets(body: Record<string, unknown>, secrets: Record<string, string>) {
  for (const [k, v] of Object.entries(secrets)) if (v.trim()) body[k] = v.trim()
  return body
}

/** 변경한 필드와 새로 입력한 비밀값만 포함한다 */
export function duoSavePayload(orig: DuoCfg, draft: DuoCfg, secrets: { client_secret: string; auth_api_skey: string }): Record<string, unknown> {
  return withSecrets(Object.fromEntries(DUO_FIELDS.filter(k => changed(orig[k], draft[k])).map(k => [k, draft[k]])), secrets)
}

export function duoAdminSavePayload(orig: DuoAdminCfg, draft: DuoAdminCfg, skey: string): Record<string, unknown> {
  const keys = (Object.keys(ADMIN_FIELDS) as (keyof typeof ADMIN_FIELDS)[]).filter(k => changed(orig[k], draft[k]))
  return withSecrets(Object.fromEntries(keys.map(k => [ADMIN_FIELDS[k], draft[k]])), { skey })
}

export interface DuoUserRow {
  user_id: string
  username: string
  display_name: string
  duo_username: string
  workspace_locked_seconds: number
  in_scope: boolean
  in_duo: boolean
  status?: string
  is_enrolled?: boolean
  last_login?: number | null
  devices?: number
}

export type DuoBadge = 'enrolled' | 'unenrolled' | 'lockedDuo' | 'lockedWs' | 'bypass' | 'disabled'

/** 사용자의 상태(잠김이 먼저, 여러 개일 수 있다) */
export function duoUserBadges(u: DuoUserRow): DuoBadge[] {
  const out: DuoBadge[] = []
  if (u.workspace_locked_seconds > 0) out.push('lockedWs')
  if (u.status === 'locked out') out.push('lockedDuo')
  if (u.status === 'bypass') out.push('bypass')
  if (u.status === 'disabled') out.push('disabled')
  if (!u.in_duo || !u.is_enrolled) out.push('unenrolled')
  else if (u.status === 'active') out.push('enrolled')
  return out
}

/** 행의 작업. unlockWs 외의 상태 변경은 모두 Duo 사용자의 상태를 active 로 변경하는 같은 API 를 사용한다 */
export type DuoUserAction = 'unlockWs' | 'unlockDuo' | 'reenable' | 'bypassOff' | 'enroll' | null
export function duoUserAction(u: DuoUserRow): DuoUserAction {
  if (u.workspace_locked_seconds > 0) return 'unlockWs'
  if (u.status === 'locked out') return 'unlockDuo'
  if (u.status === 'disabled') return 'reenable'
  if (u.status === 'bypass') return 'bypassOff'
  return u.in_duo && u.is_enrolled ? null : 'enroll'
}

/** 초 단위 시각 → MM-DD HH:MM */
export function shortTime(sec: number | null | undefined): string {
  if (!sec) return '—'
  const d = new Date(sec * 1000)
  const p = (n: number) => String(n).padStart(2, '0')
  return `${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`
}
