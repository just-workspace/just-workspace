// 관리 › 로그인·보안 — 외부 IdP, 비밀번호 로그인의 차단, SSO 앱 등록부.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent, cleanup, within } from '@testing-library/react'

const api = vi.hoisted(() => ({
  calls: [] as { url: string; opts?: Record<string, any> }[],
  routes: {} as Record<string, (opts?: Record<string, any>) => unknown>,
}))
vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: Record<string, any>) => {
    api.calls.push({ url, opts })
    const r = api.routes[`${opts?.method ?? 'GET'} ${url}`]
    if (!r) return {}
    return r(opts)
  }
  return { ...real, $fetch: Object.assign(fake, { raw: fake, native: fetch, create: () => fake }) }
})
const dialog = vi.hoisted(() => ({ answer: 'cancel' as string | null, asked: [] as any[] }))
vi.mock('~/composables/useDialog', async orig => ({
  ...(await orig<object>()),
  confirmBox: async (m: string) => { dialog.asked.push(m); return true },
  choose: async (o: any) => { dialog.asked.push(o); return dialog.answer },
}))

const { AdminIdpPanel, IdpTestCard } = await import('~/components/admin/security/AdminIdpPanel')
const { LocalLoginCard } = await import('~/components/admin/security/LocalLoginCard')
const { AdminSsoPanel, SsoKeysCard } = await import('~/components/admin/security/AdminSsoPanel')
const T = await import('~/components/admin/security/ssoTypes')
const ko = (await import('~/i18n/locales/ko.json')).default as any
const en = (await import('~/i18n/locales/en.json')).default as any
const { hardNav } = await import('~/lib/hardNav')

const fail = (status: number, detail: unknown) => () => { throw Object.assign(new Error('x'), { status, statusCode: status, data: { detail } }) }
const sent = (method: string, url: string) => api.calls.filter(c => c.url === url && c.opts?.method === method).map(c => c.opts?.body)
const VALUES = {
  scopes: 'openid email profile', token_auth_method: 'client_secret_basic', subject_claim: 'sub', email_claim: 'email', email_verified_claim: 'email_verified',
  name_claim: 'name', username_claim: 'preferred_username', groups_claim: 'groups', mfa_method: 'acr' as const, mfa_amr: [], mfa_acr: ['2'],
}
const KEYCLOAK = {
  id: 'keycloak', name: 'Keycloak', issuer: 'https://{host}/realms/{realm}', values: VALUES, editable: ['mfa_acr' as const],
  params: [{ key: 'host', placeholder: 'sso.example.com', pattern: '[a-z.]+' }, { key: 'realm', placeholder: 'company', pattern: '[a-z]+' }],
}
const PROVIDER = {
  ...T.newProvider(KEYCLOAK, 'https://ws.example.com/api/auth/idp/{id}/callback'), id: 'corp', name: '회사 계정', client_id: 'rp',
  has_client_secret: true, template_params: { host: 'sso.example.com', realm: 'company' }, issuer: 'https://sso.example.com/realms/company', linked: 3, idp_only: 1,
}
const TPL = (id: string, protocol: 'oidc' | 'saml', extra: object = {}) => ({ id, name: id === 'tailscale' ? 'Tailscale' : id, protocol, params: [], config: {}, auto: false, paste: [], ...extra })
const META = {
  endpoints: { issuer: 'https://ws.example.com', saml_sso: 'https://ws.example.com/sso/saml/sso' }, attribute_sources: ['username', 'email'],
  scopes: ['openid', 'profile', 'email', 'groups'], saml_available: true, saml_cert: null,
  templates: [
    TPL('grafana', 'oidc', { params: [{ key: 'host', placeholder: 'grafana.example.com' }], config: { redirect_uris: ['https://{host}/login/generic_oauth'], scopes: ['openid'] } }),
    TPL('tailscale', 'oidc', { auto: true, config: { redirect_uris: ['https://login.tailscale.com/a/oauth_response'] }, paste: [{ label: 'Client ID', value: 'client_id' }, { label: 'Client secret', value: 'client_secret' }] }),
    TPL('oidc', 'oidc'), TPL('saml', 'saml'),
  ],
}
const APP = {
  id: 'a1', protocol: 'oidc' as const, name: 'Tailscale', template: 'tailscale', enabled: true, source: 'screen' as const, readonly: false, importable: false,
  client_id: 'tailscale-1', entity_id: null, has_secret: true, secret_last4: 'abcd', config: { redirect_uris: ['https://login.tailscale.com/a/oauth_response'], scopes: ['openid'] },
  allowed_groups: [], last_login_at: null,
}

beforeEach(() => {
  api.calls.length = 0
  dialog.asked.length = 0
  dialog.answer = 'cancel'
  api.routes = {
    'GET /api/admin/groups': () => ({ groups: [{ id: 'g1', name: '운영팀' }] }),
    'GET /api/admin/users': () => ({ users: [{ username: 'boss', auth_source: 'local' }, { username: 'ldapboss', auth_source: 'ldap' }] }),
    'GET /api/admin/auth/idp': () => ({ providers: [PROVIDER], templates: [KEYCLOAK], redirect_uri_format: 'https://ws.example.com/api/auth/idp/{id}/callback' }),
    'GET /api/admin/auth/local-login': () => ({ disabled: false, break_glass: [], break_glass_unusable: [] }),
    'GET /api/admin/sso/apps': () => ({ apps: [], saml_error: false }),
    'GET /api/admin/sso/templates': () => META,
    'GET /api/admin/sso/keys': () => ({ oidc: [], saml_available: false, saml: null }),
    'GET /api/admin/sso/settings': () => ({ slo: false, mfa_authn_context: false }),
  }
})
afterEach(cleanup)
const input = (label: string) => screen.getByLabelText(label) as HTMLInputElement
const type = (label: string, value: string) => fireEvent.change(input(label), { target: { value } })

describe('템플릿과 저장 본문', () => {
  it('템플릿이 관리하는 값은 직접 수정을 켜야 바뀐다', () => {
    expect(T.shownValues(PROVIDER, KEYCLOAK).issuer).toBe('https://sso.example.com/realms/company')
    expect(T.shownValues({ ...PROVIDER, scopes: 'openid' }, KEYCLOAK).scopes).toBe(VALUES.scopes)
    expect(T.idpPayload(PROVIDER, { ...PROVIDER, scopes: 'openid', mfa_acr: ['3'] }, KEYCLOAK, '')).toEqual({ mfa_acr: ['3'] })
    expect(T.idpPayload(PROVIDER, { ...PROVIDER, scopes: 'openid', overrides: ['scopes'] }, KEYCLOAK, 's')).toEqual({ overrides: ['scopes'], scopes: 'openid', client_secret: 's' })
  })

  it('앱은 변경한 값만 저장하고 비운 값은 null 로 전송한다', () => {
    const d = T.draftOf({ ...APP, config: { ...APP.config, backchannel_logout_uri: 'https://x/y' } }, META.templates[1] as any)
    const orig = { ...APP, config: { ...APP.config, backchannel_logout_uri: 'https://x/y' } }
    expect(T.appPayload(orig, d, META.templates[1] as any)).toEqual({})
    expect(T.appPayload(orig, { ...d, backchannel_logout_uri: '', redirect_uris: ['https://a/b', ''] }, META.templates[1] as any)).toEqual({ backchannel_logout_uri: null, redirect_uris: ['https://a/b'] })
  })

  it('SP 메타데이터를 읽는다', () => {
    const xml = `<md:EntityDescriptor xmlns:md="urn:oasis:names:tc:SAML:2.0:metadata" xmlns:ds="http://www.w3.org/2000/09/xmldsig#" entityID="https://sp/meta"><md:SPSSODescriptor>
      <md:KeyDescriptor use="encryption"><ds:X509Certificate>ENC</ds:X509Certificate></md:KeyDescriptor><md:KeyDescriptor use="signing"><ds:X509Certificate> QUJD </ds:X509Certificate></md:KeyDescriptor>
      <md:SingleLogoutService Binding="urn:HTTP-Redirect" Location="https://sp/slo"/><md:AssertionConsumerService Binding="urn:HTTP-Artifact" Location="https://sp/art"/>
      <md:AssertionConsumerService Binding="urn:HTTP-POST" Location="https://sp/acs"/></md:SPSSODescriptor></md:EntityDescriptor>`
    expect(T.parseSpMetadata(xml)).toEqual({ entity_id: 'https://sp/meta', acs_url: 'https://sp/acs', slo_url: 'https://sp/slo', cert: '-----BEGIN CERTIFICATE-----\nQUJD\n-----END CERTIFICATE-----' })
    expect(T.parseSpMetadata('<html/>')).toBeNull()
    expect(T.parseSpMetadata('not xml')).toBeNull()
  })

  it('서버의 템플릿·점검 항목마다 ko·en 문구가 있다', () => {
    for (const d of [ko, en]) {
      for (const id of ['google', 'entra', 'okta', 'duo', 'keycloak', 'oidc']) expect(Object.keys(d.admin.idp.tpl[id]).sort()).toEqual(['docs', 'note', 'paste'])
      for (const id of ['grafana', 'gitea', 'tailscale', 'aws', 'atlassian', 'slack', 'duo', 'oidc', 'saml']) expect(Object.keys(d.admin.sso.tpl[id]).sort()).toEqual(['docs', 'note', 'paste'])
      for (const k of ['mail_sender_login', 'mail_sender_directory', 'mail_directory_mismatch', 'mail_directory_not_ready', 'mail_accounts_missing', 'mail_accounts_deleted']) expect(Object.keys(d.admin.update.warning[k]).sort(), k).toEqual(['body', 'title'])
      for (const f of T.IDP_FIELDS) expect(d.admin.idp.field[f], f).toBeTruthy()
      for (const c of ['enabled', 'redirect', 'secret', 'acs', 'saml_service', 'access']) for (const s of ['Ok', 'Bad']) expect(d.admin.sso.checks[c + s], c).toBeTruthy()
    }
  })
})

describe('외부 IdP', () => {
  async function edit() {
    render(<AdminIdpPanel testHandle="" onTestSeen={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: /회사 계정/ }))
  }

  it('템플릿을 선택하고 값을 입력하여 등록한다', async () => {
    api.routes['POST /api/admin/auth/idp'] = () => ({ ...PROVIDER, id: 'keycloak' })
    render(<AdminIdpPanel testHandle="" onTestSeen={() => {}} />)
    fireEvent.click(await screen.findByRole('button', { name: '외부 IdP 추가' }))
    fireEvent.click(screen.getByRole('radio', { name: /Keycloak/ }))
    fireEvent.click(screen.getByRole('button', { name: '다음' }))
    type('서비스 주소', 'sso.example.com')
    type('렐름', 'company')
    type('Client ID', 'rp')
    type('Client Secret', 'sec')
    fireEvent.click(screen.getByRole('button', { name: /연결 정보와 클레임/ }))
    expect(input('발급자 주소(Issuer)').value).toBe('https://sso.example.com/realms/company')
    fireEvent.click(screen.getByRole('button', { name: /저장/ }))
    await waitFor(() => expect(sent('POST', '/api/admin/auth/idp')).toHaveLength(1))
    const body = sent('POST', '/api/admin/auth/idp')[0]
    expect(body).toMatchObject({ id: 'keycloak', template: 'keycloak', client_secret: 'sec', template_params: { host: 'sso.example.com', realm: 'company' }, jit: false, link_by_email: false, trust_mfa: false })
    expect(body).not.toHaveProperty('issuer')
  })

  it('발급자를 변경하면 기존 연결의 처리를 선택한 후 저장한다', async () => {
    let n = 0
    api.routes['PUT /api/admin/auth/idp/corp'] = (o) => { if (!n++) fail(409, { code: 'links_affected', count: 3 })(); return { ...PROVIDER, ...o?.body } }
    dialog.answer = 'reset'
    await edit()
    type('서비스 주소', 'new.example.com')
    fireEvent.click(screen.getByRole('button', { name: /저장/ }))
    await waitFor(() => expect(sent('PUT', '/api/admin/auth/idp/corp')).toHaveLength(2))
    expect(dialog.asked[0].title).toContain('3개')
    expect(sent('PUT', '/api/admin/auth/idp/corp')[1]).toMatchObject({ links: 'reset', template_params: { host: 'new.example.com' } })
  })

  it('메일함 부여는 계정 생성을 켠 경우에만 선택할 수 있고 변경한 값만 저장한다', async () => {
    api.routes['PUT /api/admin/auth/idp/corp'] = o => ({ ...PROVIDER, ...o?.body })
    await edit()
    const box = () => screen.getByRole('switch', { name: /내장 메일함 부여/ }) as HTMLButtonElement
    expect(box().getAttribute('aria-checked')).toBe('false')
    expect(box().disabled).toBe(true)
    fireEvent.click(screen.getByRole('switch', { name: /첫 로그인 시 계정 생성/ }))
    fireEvent.click(box())
    fireEvent.click(screen.getByRole('button', { name: /저장/ }))
    await waitFor(() => expect(sent('PUT', '/api/admin/auth/idp/corp')).toHaveLength(1))
    expect(sent('PUT', '/api/admin/auth/idp/corp')[0]).toMatchObject({ jit_mailbox: true })
    expect(sent('PUT', '/api/admin/auth/idp/corp')[0]).not.toHaveProperty('trust_email')
  })

  it('삭제하면 로그인할 수 없게 되는 계정의 수를 알린다', async () => {
    await edit()
    fireEvent.click(screen.getByRole('button', { name: '삭제' }))
    await waitFor(() => expect(dialog.asked[0].message).toMatch(/3개의 연결이 해제[\s\S]*1개는 비밀번호가 없어/))
    expect(sent('DELETE', '/api/admin/auth/idp/corp')).toHaveLength(0)
  })

  it('시험 로그인을 시작하고 결과를 표시한다', async () => {
    const go = vi.spyOn(hardNav, 'go').mockImplementation(() => {})
    api.routes['POST /api/admin/auth/idp/corp/test'] = () => ({ auth_url: 'https://sso.example.com/auth' })
    await edit()
    fireEvent.click(screen.getByRole('button', { name: '시험 로그인' }))
    await waitFor(() => expect(go).toHaveBeenCalledWith('https://sso.example.com/auth'))
    go.mockRestore()
    cleanup()
    const claims = { sub: 's', email: 'a@x', email_ok: false, name: '', username: 'a', amr: [], acr: '2', groups: [] }
    render(<IdpTestCard onClose={() => {}} result={{ ok: true, provider: 'corp', claims, how: 'linked', username: 'hana', active: true, mfa_evidence: true, trust_mfa: false }} />)
    expect(screen.getByText('연결된 계정 hana(으)로 로그인합니다')).toBeTruthy()
    expect(screen.getByText('a@x (확인되지 않음)')).toBeTruthy()
    expect(screen.getByText(/인정하지 않도록 설정/)).toBeTruthy()
    cleanup()
    render(<IdpTestCard onClose={() => {}} result={{ ok: true, provider: 'corp', claims, how: null, refused: 'account_exists' }} />)
    expect(screen.getByText('같은 이메일을 사용하는 계정이 이미 있습니다')).toBeTruthy()
  })

  it('비밀번호 로그인의 차단 — 비상 계정은 로컬 관리자만 선택할 수 있고, 서버의 거부 사유를 유지한다', async () => {
    api.routes['PUT /api/admin/auth/local-login'] = fail(400, '비상 계정이 필요합니다')
    render(<LocalLoginCard />)
    const sw = await screen.findByRole('switch', { name: /비밀번호 로그인 차단/ })
    fireEvent.click(sw)
    await waitFor(() => expect(sent('PUT', '/api/admin/auth/local-login')).toEqual([{ disabled: true }]))
    expect(sw.getAttribute('aria-checked')).toBe('false')
    fireEvent.click(screen.getByRole('combobox', { name: '비상 계정 추가' }))
    expect(await screen.findByRole('option', { name: 'boss' })).toBeTruthy()
    expect(screen.queryByRole('option', { name: 'ldapboss' })).toBeNull()
  })
})

describe('SSO 앱', () => {
  const pick = async (name: RegExp, next: string) => {
    fireEvent.click(await screen.findByRole('button', { name: '앱 등록' }))
    fireEvent.click(screen.getByRole('radio', { name }))
    fireEvent.click(screen.getByRole('button', { name: next }))
  }

  it('입력할 것이 없는 템플릿은 [등록]으로 바로 등록하고 Client Secret 을 표시한다', async () => {
    let apps: unknown[] = []
    api.routes['GET /api/admin/sso/apps'] = () => ({ apps, saml_error: false })
    api.routes['POST /api/admin/sso/apps'] = () => { apps = [APP]; return { ...APP, client_secret: 'ws_secret' } }
    render(<AdminSsoPanel />)
    // 선택만으로는 등록하지 않는다
    fireEvent.click(await screen.findByRole('button', { name: '앱 등록' }))
    fireEvent.click(screen.getByRole('radio', { name: /Tailscale/ }))
    expect(sent('POST', '/api/admin/sso/apps')).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: '등록' }))
    expect(await screen.findByText('Client Secret은 지금만 표시됩니다')).toBeTruthy()
    expect(input('Client secret').value).toBe('ws_secret')
    expect(sent('POST', '/api/admin/sso/apps')).toEqual([{ template: 'tailscale', duplicate: false }])
  })

  it('같은 템플릿의 앱이 있으면 등록하지 않고 선택하게 한다', async () => {
    api.routes['GET /api/admin/sso/apps'] = () => ({ apps: [APP], saml_error: false })
    api.routes['POST /api/admin/sso/apps'] = () => ({ ...APP, id: 'a2', client_secret: 's' })
    render(<AdminSsoPanel />)
    dialog.answer = 'cancel'
    await pick(/Tailscale/, '등록')
    await waitFor(() => expect(dialog.asked).toHaveLength(1))
    expect(sent('POST', '/api/admin/sso/apps')).toHaveLength(0)
    dialog.answer = 'open'
    await pick(/Tailscale/, '등록')
    // 기존 앱을 열면 Client Secret 은 다시 표시하지 않는다
    expect((await screen.findByLabelText('Client secret') as HTMLInputElement).value).toBe('발급됨(끝 4자리 abcd). 다시 표시할 수 없음')
    expect(sent('POST', '/api/admin/sso/apps')).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: 'SSO 앱 목록' }))
    dialog.answer = 'new'
    await pick(/Tailscale/, '등록')
    await waitFor(() => expect(sent('POST', '/api/admin/sso/apps')).toEqual([{ template: 'tailscale', duplicate: true }]))
  })

  it('다른 관리자가 먼저 등록한 경우 서버의 409 를 같은 선택으로 처리한다', async () => {
    api.routes['POST /api/admin/sso/apps'] = o => (o?.body.duplicate ? { ...APP, client_secret: 's' } : fail(409, { code: 'duplicate', apps: [{ id: 'a1', name: 'Tailscale' }] })())
    dialog.answer = 'new'
    render(<AdminSsoPanel />)
    await pick(/Tailscale/, '등록')
    await waitFor(() => expect(sent('POST', '/api/admin/sso/apps')).toEqual([{ template: 'tailscale', duplicate: false }, { template: 'tailscale', duplicate: true }]))
  })

  it('주소를 입력하면 리디렉션 URI 를 채우고 접근 허용 그룹과 함께 저장한다', async () => {
    api.routes['POST /api/admin/sso/apps'] = () => ({ ...APP, client_secret: 's' })
    render(<AdminSsoPanel />)
    await pick(/grafana/, '다음')
    expect(input('리디렉션 URI').value).toBe('')
    type('서비스 주소', 'grafana.example.com')
    expect(input('리디렉션 URI').value).toBe('https://grafana.example.com/login/generic_oauth')
    fireEvent.click(screen.getByRole('combobox', { name: '그룹 추가' }))
    fireEvent.click(await screen.findByRole('option', { name: '운영팀' }))
    fireEvent.click(screen.getByRole('button', { name: /등록/ }))
    await waitFor(() => expect(sent('POST', '/api/admin/sso/apps')).toHaveLength(1))
    expect(sent('POST', '/api/admin/sso/apps')[0]).toMatchObject({ template: 'grafana', redirect_uris: ['https://grafana.example.com/login/generic_oauth'], allowed_groups: ['g1'], skip_consent: false, public: false })
  })

  it('설정 파일의 앱은 조회와 가져오기만 할 수 있다', async () => {
    api.routes['GET /api/admin/sso/apps'] = () => ({ saml_error: true, apps: [
      { ...APP, id: 'config:lab', name: '실습 환경', source: 'config', readonly: true, importable: true, client_id: 'lab', config: { trusted: true } },
      { ...APP, id: 'builtin:gitea', name: 'gitea', source: 'builtin', readonly: true, importable: false },
      { ...APP, id: 'dynamic:dcr_1', name: 'AI 앱', source: 'dynamic', readonly: true },
    ] })
    api.routes['POST /api/admin/sso/import'] = () => ({ ...APP, id: 'a9' })
    render(<AdminSsoPanel />)
    const row = (name: string) => within(screen.getByText(name).closest('.border-t') as HTMLElement)
    expect((await screen.findByText('실습 환경'))).toBeTruthy()
    expect(screen.getByText(/SAML_SPS_JSON을 읽을 수 없습니다/)).toBeTruthy()
    expect(row('gitea').queryByRole('button')).toBeNull()
    fireEvent.click(row('AI 앱').getByRole('button', { name: '삭제' }))
    await waitFor(() => expect(api.calls.some(c => c.url === '/api/admin/sso/apps/dynamic%3Adcr_1' && c.opts?.method === 'DELETE')).toBe(true))
    fireEvent.click(row('실습 환경').getByRole('button', { name: '화면에서 관리' }))
    await waitFor(() => expect(sent('POST', '/api/admin/sso/import')).toEqual([{ protocol: 'oidc', key: 'lab' }]))
  })

  it('SSO 구역이 없으면 SAML 템플릿을 표시하지 않는다', async () => {
    api.routes['GET /api/admin/sso/templates'] = () => ({ ...META, saml_available: false })
    render(<AdminSsoPanel />)
    fireEvent.click(await screen.findByRole('button', { name: '앱 등록' }))
    expect(screen.queryByRole('radio', { name: /SAML/ })).toBeNull()
    expect(screen.getByText(/관리 › 시스템 › 구역에서 SSO·LDAP 제공을 추가/)).toBeTruthy()
  })

  it('서명 키의 교체와 폐기는 확인한 후 실행한다', async () => {
    const key = (state: string) => ({ kid: `k-${state}`, alg: 'RS256', state, created_at: '2026-12-01T00:00:00Z', rotate_at: null, remove_at: null })
    api.routes['GET /api/admin/sso/keys'] = () => ({ oidc: [key('active')], saml_available: true, saml: null })
    api.routes['POST /api/admin/sso/keys/prepublish'] = () => ({ oidc: [key('active'), key('next')] })
    api.routes['PUT /api/admin/sso/settings'] = () => ({ slo: true, mfa_authn_context: false })
    render(<SsoKeysCard />)
    fireEvent.click(await screen.findByRole('button', { name: '다음 키 미리 게시' }))
    expect(await screen.findByText('k-next')).toBeTruthy()
    expect(dialog.asked).toHaveLength(0)
    fireEvent.click(screen.getByRole('button', { name: '전체 폐기' }))
    await waitFor(() => expect(sent('POST', '/api/admin/sso/keys/revoke')).toHaveLength(1))
    expect(dialog.asked[0]).toContain('유출된 경우에만')
    expect(screen.getByText(/ws-sso\)가 응답하지 않아/)).toBeTruthy()
    fireEvent.click(screen.getByRole('switch', { name: /단일 로그아웃/ }))
    await waitFor(() => expect(screen.getByRole('switch', { name: /단일 로그아웃/ }).getAttribute('aria-checked')).toBe('true'))
  })
})
