/**
 * 외부 IdP 와 SSO 앱 화면의 형식과 순수 함수. 서버 응답의 형식은 backend/app/auth/idp_router.py · sso_apps_router.py 참고.
 */

// ── 외부 IdP ──

export type MfaMethod = 'amr' | 'acr' | 'none'
export const IDP_FIELDS = [
  'issuer', 'scopes', 'token_auth_method', 'subject_claim', 'email_claim', 'email_verified_claim', 'name_claim', 'username_claim',
  'groups_claim', 'mfa_method', 'mfa_amr', 'mfa_acr',
] as const
export type IdpField = typeof IDP_FIELDS[number]
export interface IdpValues {
  issuer: string; scopes: string; token_auth_method: string; subject_claim: string; email_claim: string; email_verified_claim: string
  name_claim: string; username_claim: string; groups_claim: string; mfa_method: MfaMethod; mfa_amr: string[]; mfa_acr: string[]
}
export interface IdpTemplate {
  id: string
  name: string
  /** 발급자 주소의 형식 — {자리}는 입력값으로 채운다 */
  issuer: string
  params: { key: string; placeholder: string; pattern: string }[]
  values: Omit<IdpValues, 'issuer'>
  /** 템플릿이 있어도 항상 수정할 수 있는 필드 */
  editable: IdpField[]
}
export interface IdpProvider extends IdpValues {
  id: string
  name: string
  enabled: boolean
  template: string
  template_params: Record<string, string>
  overrides: IdpField[]
  client_id: string
  has_client_secret: boolean
  allowed_domains: string[]
  group_map: Record<string, string>
  jit: boolean
  /** 생성한 계정에 내장 사서함 부여(jit 를 켠 경우에만 사용) */
  jit_mailbox: boolean
  link_by_email: boolean
  trust_email: boolean
  block_local_password: boolean
  trust_mfa: boolean
  redirect_uri: string
  linked: number
  /** 연결이 해제되면 로그인할 수 없는 계정의 수 */
  idp_only: number
  last_login_at: string | null
}
export interface IdpList { providers: IdpProvider[]; templates: IdpTemplate[]; redirect_uri_format: string }
export interface IdpTestResult {
  ok: boolean
  provider: string
  /** ok 가 거짓일 때 */
  reason?: string
  message?: string
  claims?: { sub: string; email: string; email_ok: boolean; name: string; username: string; amr: string[]; acr: string; groups: string[] }
  how?: 'linked' | 'email' | 'jit' | null
  refused?: string | null
  username?: string | null
  active?: boolean | null
  groups?: string[]
  mfa_evidence?: boolean
  trust_mfa?: boolean
  mfa_method?: MfaMethod
}

/** 새 IdP 의 초기값 */
export function newProvider(t: IdpTemplate, redirectFormat: string): IdpProvider {
  return {
    ...t.values, issuer: '', id: t.id, name: '', enabled: true, template: t.id, template_params: {}, overrides: [], client_id: '',
    has_client_secret: false, allowed_domains: [], group_map: {}, jit: false, jit_mailbox: false, link_by_email: false, trust_email: false,
    block_local_password: false, trust_mfa: false, redirect_uri: redirectFormat.replace('{id}', t.id), linked: 0, idp_only: 0, last_login_at: null,
  }
}

/** 관리자가 수정할 수 있는 필드인지 여부 */
export function fieldOpen(p: Pick<IdpProvider, 'overrides'>, t: IdpTemplate, f: IdpField): boolean {
  return t.editable.includes(f) || p.overrides.includes(f)
}

/** 화면에 표시하는 값 — 템플릿이 관리하는 필드는 템플릿의 값이다 */
export function shownValues(p: IdpProvider, t: IdpTemplate): IdpValues {
  const issuer = t.issuer.replace(/\{([a-z_]+)\}/g, (m, k: string) => (k === 'client_id' ? p.client_id : p.template_params[k]) || m)
  const own = Object.fromEntries(IDP_FIELDS.filter(f => fieldOpen(p, t, f)).map(f => [f, p[f]]))
  return { ...t.values, issuer, ...own } as IdpValues
}

/** 공백·쉼표로 구분한 입력 → 목록 */
export const splitList = (s: string) => s.split(/[\s,]+/).filter(Boolean)

const same = (a: unknown, b: unknown) => JSON.stringify(a) === JSON.stringify(b)
const EDITED = ['name', 'enabled', 'template_params', 'overrides', 'client_id', 'allowed_domains', 'group_map', 'jit', 'jit_mailbox', 'link_by_email', 'trust_email', 'block_local_password', 'trust_mfa'] as const

/** 저장 본문 — 변경한 필드만 포함한다. orig 가 없으면(추가) 전체 */
export function idpPayload(orig: IdpProvider | null, draft: IdpProvider, t: IdpTemplate, secret: string): Record<string, unknown> {
  const out: Record<string, unknown> = orig ? {} : { id: draft.id, template: t.id }
  for (const k of [...EDITED, ...IDP_FIELDS.filter(f => fieldOpen(draft, t, f))]) {
    if (!orig ? k !== 'name' || draft.name : !same(orig[k], draft[k])) out[k] = draft[k]
  }
  if (secret) out.client_secret = secret
  return out
}

// ── SSO 앱 ──

export type AppSource = 'screen' | 'config' | 'builtin' | 'dynamic'
export interface AppConfig {
  redirect_uris?: string[]; post_logout_redirect_uris?: string[]; scopes?: string[] | null; public?: boolean; trusted?: boolean
  skip_consent?: boolean; backchannel_logout_uri?: string | null
  acs_url?: string; slo_url?: string | null; name_id_format?: string; attribute_map?: Record<string, string>; has_cert?: boolean
  want_authn_requests_signed?: boolean; allow_idp_initiated?: boolean; honor_login_hint?: boolean; mfa_authn_context?: string | null
  strict_authn_context?: boolean
}
export interface SsoApp {
  id: string
  protocol: 'oidc' | 'saml'
  name: string
  template: string | null
  enabled: boolean
  source: AppSource
  /** 등록부에 없는 항목(.env · 내장 · 동적 등록) */
  readonly: boolean
  importable: boolean
  client_id: string | null
  entity_id: string | null
  has_secret: boolean
  secret_last4?: string | null
  secret_issued_at?: string | null
  config: AppConfig
  allowed_groups: string[]
  last_login_at: string | null
  /** 등록·재발급 응답에만 포함된다 */
  client_secret?: string | null
}
export interface AppTemplate {
  id: string
  name: string
  protocol: 'oidc' | 'saml'
  params: { key: string; placeholder: string }[]
  config: AppConfig & { entity_id?: string }
  hints?: { entity_id?: string; acs_url?: string }
  /** 입력할 것이 없어 바로 등록하는 템플릿 */
  auto: boolean
  /** 상대 서비스에 입력할 값 */
  paste: { label: string; value?: string; text?: string }[]
}
export interface AppTemplates {
  templates: AppTemplate[]
  endpoints: Record<string, string>
  attribute_sources: string[]
  scopes: string[]
  saml_available: boolean
  saml_cert: string | null
}

/** {자리}를 입력값으로 채운다. 비어 있는 자리는 그대로 둔다 */
export function fill(format: string, params: Record<string, string>): string {
  return format.replace(/\{([a-z_]+)\}/g, (m, k: string) => params[k]?.trim() || m)
}

/** 앱의 저장 본문에 사용하는 값(등록 화면의 상태) */
export interface AppDraft {
  name: string
  enabled: boolean
  allowed_groups: string[]
  entity_id: string
  public: boolean
  redirect_uris: string[]
  scopes: string[]
  skip_consent: boolean
  backchannel_logout_uri: string
  acs_url: string
  slo_url: string
  cert: string
  name_id_format: string
  attribute_map: [string, string][]
  want_authn_requests_signed: boolean
  allow_idp_initiated: boolean
  honor_login_hint: boolean
  mfa_authn_context: string
}

export function draftOf(app: SsoApp | null, t: AppTemplate | undefined): AppDraft {
  const c = app?.config ?? t?.config ?? {}
  return {
    name: app?.name ?? t?.name ?? '', enabled: app?.enabled ?? true, allowed_groups: app?.allowed_groups ?? [],
    entity_id: app?.entity_id ?? t?.config.entity_id ?? '', public: !!c.public,
    redirect_uris: c.redirect_uris?.length ? c.redirect_uris : [''], scopes: c.scopes ?? ['openid', 'profile', 'email', 'groups'],
    skip_consent: !!c.skip_consent, backchannel_logout_uri: c.backchannel_logout_uri ?? '',
    acs_url: c.acs_url ?? '', slo_url: c.slo_url ?? '', cert: '', name_id_format: c.name_id_format ?? 'persistent',
    attribute_map: Object.entries(c.attribute_map ?? {}), want_authn_requests_signed: !!c.want_authn_requests_signed,
    allow_idp_initiated: !!c.allow_idp_initiated, honor_login_hint: !!c.honor_login_hint, mfa_authn_context: c.mfa_authn_context ?? '',
  }
}

const COMMON = ['name', 'enabled', 'allowed_groups'] as const
const OIDC = ['redirect_uris', 'scopes', 'skip_consent', 'backchannel_logout_uri'] as const
const SAML = ['acs_url', 'slo_url', 'name_id_format', 'attribute_map', 'want_authn_requests_signed', 'allow_idp_initiated', 'honor_login_hint', 'mfa_authn_context'] as const
const CLEARABLE = new Set<string>(['backchannel_logout_uri', 'slo_url', 'mfa_authn_context'])

/** 저장 본문 — 수정이면 변경한 값만, 등록이면 전체 */
export function appPayload(orig: SsoApp | null, draft: AppDraft, t: AppTemplate): Record<string, unknown> {
  const before = orig ? draftOf(orig, t) : null
  const out: Record<string, unknown> = {}
  for (const k of [...COMMON, ...(t.protocol === 'oidc' ? OIDC : SAML)]) {
    if (before && same(before[k], draft[k])) continue
    const v = k === 'redirect_uris' ? draft.redirect_uris.map(u => u.trim()).filter(Boolean)
      : k === 'attribute_map' ? Object.fromEntries(draft.attribute_map.filter(([n]) => n.trim()))
        : draft[k]
    if (CLEARABLE.has(k) && v === '') { if (before) out[k] = null } else out[k] = v
  }
  if (draft.cert.trim()) out.cert = draft.cert.trim()
  if (!orig) Object.assign(out, { template: t.id }, t.protocol === 'oidc' ? { public: draft.public } : { entity_id: draft.entity_id.trim() })
  return out
}

/** SP 메타데이터(XML)에서 읽은 값. 읽을 수 없으면 null */
export function parseSpMetadata(xml: string): Pick<AppDraft, 'entity_id' | 'acs_url' | 'slo_url' | 'cert'> | null {
  const doc = new DOMParser().parseFromString(xml, 'application/xml')
  if (doc.getElementsByTagName('parsererror').length) return null
  // 네임스페이스 접두어는 생성기마다 다르므로 로컬 이름으로 찾는다
  const find = (root: Element | Document, name: string) => Array.from(root.getElementsByTagName('*')).filter(e => e.localName === name)
  const entity = find(doc, 'EntityDescriptor')[0]?.getAttribute('entityID') ?? ''
  const endpoint = (name: string, binding: string) => {
    const all = find(doc, name)
    return (all.find(e => e.getAttribute('Binding')?.endsWith(binding)) ?? all[0])?.getAttribute('Location') ?? ''
  }
  const acs = endpoint('AssertionConsumerService', 'HTTP-POST')
  if (!entity || !acs) return null
  const keys = find(doc, 'KeyDescriptor')
  const key = keys.find(k => k.getAttribute('use') === 'signing') ?? keys.find(k => !k.getAttribute('use'))
  const body = (key && find(key, 'X509Certificate')[0]?.textContent || '').replace(/\s+/g, '')
  return {
    entity_id: entity, acs_url: acs, slo_url: endpoint('SingleLogoutService', 'HTTP-Redirect'),
    cert: body ? `-----BEGIN CERTIFICATE-----\n${body.match(/.{1,64}/g)!.join('\n')}\n-----END CERTIFICATE-----` : '',
  }
}

/** 목록에 표시하는 부가 정보 */
export function appSubtitle(a: SsoApp): string {
  const uri = a.config.redirect_uris?.[0]
  if (a.protocol === 'saml') return a.entity_id ?? ''
  try { return uri ? new URL(uri).host : a.client_id ?? '' } catch { return a.client_id ?? '' }
}

export interface OidcKey { kid: string; alg: string; state: 'active' | 'next' | 'retired'; created_at: string | null; rotate_at: string | null; remove_at: string | null }
export interface SigningKeys {
  oidc: OidcKey[]
  saml_available: boolean
  saml: { subject: string; not_after: string; fingerprint_sha256: string; pem: string } | null
}

/** YYYY-MM-DD. 값이 없으면 '—' */
export function ymd(iso: string | null | undefined): string {
  const d = iso ? new Date(iso) : null
  if (!d || Number.isNaN(d.getTime())) return '—'
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`
}
