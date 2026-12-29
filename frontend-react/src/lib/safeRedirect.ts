/**
 * 로그인 후 이동할 주소 판정 — 서버 safe_local_redirect(app/auth/router.py)와 동일한 규칙.
 *
 * "/" 로 시작하는지만 확인하면 "//evil.example"(스킴 없는 타 호스트)과 "/\\evil.example"(브라우저가 역슬래시를
 * "/" 로 해석)이 통과하여 외부 사이트로 이동한다. 제어 문자는 브라우저가 제거하고 해석하므로 함께 차단한다.
 * 마지막으로 현재 출처가 http(s) 이면 이를 기준으로 해석하여 출처가 동일한지 확인한다.
 * iOS 앱의 capacitor://localhost 와 같은 비특수 스킴은 URL.origin 이 'null' 이므로 출처 비교를 생략한다.
 *
 * @example safeLocalPath('/files?path=a') // '/files?path=a'
 * @example safeLocalPath('//evil.example') // null
 */
export function safeLocalPath(raw: unknown): string | null {
  return safeLocalPathAt(raw, window.location)
}

/** safeLocalPath 의 본체 — 현재 출처를 인자로 받는다(테스트에서 비특수 스킴 출처를 전달한다). */
export function safeLocalPathAt(raw: unknown, loc: { origin: string; protocol: string }): string | null {
  if (typeof raw !== 'string' || !raw.startsWith('/')) return null
  const second = raw.charAt(1)
  if (second === '/' || second === '\\') return null
  for (let i = 0; i < raw.length; i++) {
    const c = raw.charCodeAt(i)
    if (c < 0x20 || c === 0x7f) return null
  }
  try {
    const { origin, protocol } = loc
    if ((protocol === 'http:' || protocol === 'https:') && new URL(raw, origin).origin !== origin) return null
  } catch {
    return null
  }
  return raw
}

/**
 * 로그인 후 이동 대상. 같은 사이트의 경로이거나 본 서비스 도메인(하위 도메인 포함)의 HTTPS 주소만 허용하고,
 * 그 외에는 '/'(대시보드)를 반환한다.
 *
 * @example safeAfterLoginTarget('/oauth/authorize?x=1') // '/oauth/authorize?x=1'
 * @example safeAfterLoginTarget('/\\evil.example') // '/'
 */
export function safeAfterLoginTarget(raw: unknown): string {
  if (typeof raw !== 'string' || !raw) return '/'
  const local = safeLocalPath(raw)
  if (local) return local
  if (raw.startsWith('https://')) {
    for (let i = 0; i < raw.length; i++) {
      const c = raw.charCodeAt(i)
      if (c < 0x20 || c === 0x7f) return '/'
    }
    try {
      const parsed = new URL(raw)
      const host = window.location.hostname
      if (parsed.protocol === 'https:' && (parsed.hostname === host || parsed.hostname.endsWith(`.${host}`))) return raw
    } catch { /* 잘못된 주소 */ }
  }
  return '/'
}
