// 2단계 등록 강제 뒤 돌아갈 주소(감사 1211 oauthsso 검토) — 서버 인가·SAML 이어 가기 경로만 받는다
import { describe, it, expect } from 'vitest'
import { enrollReturnPath } from '~/components/settings/SettingsTwoFactor'

describe('enrollReturnPath', () => {
  it('OAuth 인가·SAML 이어 가기 경로는 그대로 돌려준다', () => {
    expect(enrollReturnPath('/oauth/authorize?client_id=gitea&response_type=code')).toBe('/oauth/authorize?client_id=gitea&response_type=code')
    expect(enrollReturnPath('/sso/saml/continue?p=abc.def')).toBe('/sso/saml/continue?p=abc.def')
  })
  it('다른 경로·외부 주소·이상한 값은 받지 않는다', () => {
    expect(enrollReturnPath(undefined)).toBeNull()
    expect(enrollReturnPath(['/oauth/authorize?a=1'])).toBeNull()
    expect(enrollReturnPath('/')).toBeNull()
    expect(enrollReturnPath('/admin')).toBeNull()
    expect(enrollReturnPath('https://evil.example/oauth/authorize?x')).toBeNull()
    expect(enrollReturnPath('//evil.example/oauth/authorize?x')).toBeNull()
    expect(enrollReturnPath('/oauth/authorize?x=\\evil')).toBeNull()
    expect(enrollReturnPath('/oauth/authorize?x=\n')).toBeNull()
  })
})
