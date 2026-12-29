// 로그인·재인증 뒤 이동 주소 판정 — 서버 safe_local_redirect 와 같은 규칙(감사 12/11 #5·#91).
import { describe, it, expect } from 'vitest'
import { safeLocalPath, safeLocalPathAt, safeAfterLoginTarget } from '~/lib/safeRedirect'

describe('safeLocalPath', () => {
  it('같은 사이트 경로는 쿼리째 그대로', () => {
    expect(safeLocalPath('/files?path=%2Fa%2Fb')).toBe('/files?path=%2Fa%2Fb')
    expect(safeLocalPath('/oauth/authorize?client_id=x&redirect_uri=https%3A%2F%2Fa')).toBe('/oauth/authorize?client_id=x&redirect_uri=https%3A%2F%2Fa')
    expect(safeLocalPath('/')).toBe('/')
  })
  it('스킴 없는 다른 호스트·역슬래시·제어 문자는 거절', () => {
    for (const bad of ['//evil.example/x', '/\\evil.example', '/\tevil', '/\n/evil.example', '/a\u0000b', '/a\u007fb', 'evil', 'https://evil.example', '']) {
      expect(safeLocalPath(bad)).toBeNull()
    }
    expect(safeLocalPath(undefined)).toBeNull()
    expect(safeLocalPath(['/a'])).toBeNull()
  })
})

describe('safeLocalPath — 비특수 스킴 출처(iOS capacitor://localhost)', () => {
  const cap = { origin: 'null', protocol: 'capacitor:' }
  it('출처가 http(s) 가 아니면 출처 비교를 건너뛰고 경로 규칙만 본다', () => {
    expect(safeLocalPathAt('/files?path=a', cap)).toBe('/files?path=a')
    expect(safeLocalPathAt('//evil.example', cap)).toBeNull()
    expect(safeLocalPathAt('/\\evil.example', cap)).toBeNull()
    expect(safeLocalPathAt('/a\tb', cap)).toBeNull()
  })
  it('http(s) 출처면 같은 출처인지 확인한다', () => {
    expect(safeLocalPathAt('/mail', { origin: 'https://ws.example', protocol: 'https:' })).toBe('/mail')
  })
})

describe('safeAfterLoginTarget', () => {
  it('외부 주소·우회 꼴은 / 로', () => {
    expect(safeAfterLoginTarget('//evil.example/relogin')).toBe('/')
    expect(safeAfterLoginTarget('/\\evil.example')).toBe('/')
    expect(safeAfterLoginTarget('https://evil.example.com/x')).toBe('/')
    expect(safeAfterLoginTarget(`https://${window.location.hostname}.evil.example/x`)).toBe('/')
    expect(safeAfterLoginTarget('javascript:alert(1)')).toBe('/')
    expect(safeAfterLoginTarget(undefined)).toBe('/')
  })
  it('같은 사이트 경로와 우리 도메인(하위 포함) HTTPS 주소는 허용', () => {
    expect(safeAfterLoginTarget('/mail?folder=inbox')).toBe('/mail?folder=inbox')
    const host = window.location.hostname
    expect(safeAfterLoginTarget(`https://${host}/sso/x`)).toBe(`https://${host}/sso/x`)
    expect(safeAfterLoginTarget(`https://git.${host}/a`)).toBe(`https://git.${host}/a`)
  })
})
