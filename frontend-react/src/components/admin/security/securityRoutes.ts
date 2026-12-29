/**
 * 관리 › 로그인·보안의 경로(/admin/security/<화면>).
 * 이전의 보안·SSL 화면(/admin/security, ?tab=)과 알 수 없는 하위 경로는 securityRedirect 가 새 경로로 이동시킨다.
 */
export const SECURITY_SECTIONS = ['policy', 'sources', 'mfa', 'apps', 'ssl'] as const
export type SecuritySection = typeof SECURITY_SECTIONS[number]

/** 이전의 ?tab= 값 → 화면 */
const TAB_TO_SECTION = new Map<unknown, SecuritySection>([['general', 'policy'], ['mfa', 'mfa'], ['idp', 'sources'], ['apps', 'apps'], ['ssl', 'ssl']])

export function securitySection(path: string): SecuritySection | null {
  const name = path.match(/^\/admin\/security\/([^/]+)\/?$/)?.[1]
  return SECURITY_SECTIONS.find(s => s === name) ?? null
}

/** 이동할 주소. 이미 새 경로이면 null. 시험 로그인의 결과(idp_test)는 유지한다 */
export function securityRedirect(path: string, query: Record<string, unknown>): string | null {
  if (securitySection(path)) return null
  const test = typeof query.idp_test === 'string' ? query.idp_test : ''
  const section = TAB_TO_SECTION.get(query.tab) ?? (test ? 'sources' : 'policy')
  return `/admin/security/${section}${test ? `?idp_test=${encodeURIComponent(test)}` : ''}`
}
