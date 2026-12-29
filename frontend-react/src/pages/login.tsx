// 로그인. 모듈 셸(AuthShell)로 감싼다.
// 서버 오류 = 폼 상단 danger 타일, Caps Lock = 비밀번호 아래 warning 힌트, 보조 진입 = "또는" 아래.
// 2단계 인증 계정이면 동일 위치에서 2단계(LoginMfaStep: OTP 앱 코드 · Duo · 복구 코드)로 전환한다.
// /login?stepup=1&redirect=… 는 연동 앱이 요구한 재인증, ?duo_done=1 은 Duo 승인 후의 복귀, ?duo_error=… 는 Duo 의 실패이다.
// 외부 IdP 가 등록되어 있으면 버튼을 표시한다. ?pending=… 은 외부 IdP 로그인 후 2단계 인증이 남은 상태, ?idp_error=… 는 외부 IdP 의 실패,
// ?notice=… 는 외부 IdP 로그인 직후의 안내이다. 비밀번호 로그인이 차단되어 있으면 입력란을 비상 계정용으로 접어 둔다.
// 주의: 초록 "Git 바로가기" 버튼은 운영 결정으로 유지(사용자 요청) — 클래스 그대로.
import { useEffect, useRef, useState, type FormEvent } from 'react'
import { ExternalIdpButtons } from '~/components/auth/ExternalIdpButtons'
import { $fetch, errorStatus } from '~/lib/api'
import { hardNav } from '~/lib/hardNav'
import { navigateTo, useRoute } from '~/lib/router'
import { useHead } from '~/lib/head'
import { useI18n } from '~/i18n'
import { safeAfterLoginTarget } from '~/lib/safeRedirect'
import { useAuth, nativeLogin, type LoginResult } from '~/composables/useAuth'
import { readStepUpReturn } from '~/composables/useStepUp'
import { useSiteConfig } from '~/composables/useSiteConfig'
import { NuxtLink } from '~/components/NuxtLink'
import { AuthShell } from '~/components/auth/AuthShell'
import { AuthHeading } from '~/components/auth/AuthHeading'
import { AuthAlert } from '~/components/auth/AuthAlert'
import { AuthDivider } from '~/components/auth/AuthDivider'
import { LoginMfaStep } from '~/components/auth/LoginMfaStep'
import { StepUpInline } from '~/components/auth/StepUpModal'
import { duoErrorMessage, idpErrorMessage, lockedMessage, loginNoticeMessage, retryAfterSeconds, type Msg } from '~/components/auth/mfaMessages'
import { UiInput } from '~/components/ui/Input'
import { UiPasswordInput } from '~/components/ui/PasswordInput'
import { UiCheckbox } from '~/components/ui/Checkbox'
import { UiButton } from '~/components/ui/Button'
import { UiIcon } from '~/components/ui/Icon'

type AnyErr = any

export default function Page() {
  const { t } = useI18n()
  const { user } = useAuth()
  const { appName, registrationMode, giteaUrl, config } = useSiteConfig()
  const route = useRoute()

  useHead({ title: `${t('authScreens.login.title')} | ${appName}` })

  const cfg = (k: string) => (config?.[k] ?? '').trim()
  const subtitle = cfg('auth.subtitle') || t('authScreens.login.subtitle')
  const secondaryLabel = cfg('auth.secondary_label')
  const secondaryHref = cfg('auth.secondary_href')
  const signupEnabled = cfg('auth.signup_enabled') !== 'false'
  const footerNote = cfg('auth.footer_note')
  const footerLinks = cfg('brand.footer_links').split(',').map(s => s.trim()).filter(Boolean)

  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [rememberMe, setRememberMe] = useState(false)
  const [error, setError] = useState('')
  // 이메일 미인증으로 차단된 경우에만 재발송 버튼을 표시한다
  const [needsVerify, setNeedsVerify] = useState(false)
  const [resending, setResending] = useState(false)
  const [resentMsg, setResentMsg] = useState('')
  const [submitting, setSubmitting] = useState(false)

  // 2단계 인증이 필요한 로그인 응답(임시 토큰·사용할 수 있는 수단)
  const [mfa, setMfa] = useState<LoginResult | null>(null)
  // 화면 위쪽의 안내(Duo 의 실패, 연속 실패의 잠금)
  const [flash, setFlash] = useState<Msg | null>(null)
  // 로그인 직후 한 번 표시하는 안내(Duo 장애 통과 · 비상 계정) — 확인해야 이동한다
  const [notice, setNotice] = useState<Msg | null>(null)
  // 외부 IdP 와 비밀번호 로그인의 차단 여부. 조회하지 못하면 등록된 IdP 가 없는 것과 같이 표시한다
  const [idps, setIdps] = useState<{ id: string; name: string }[]>([])
  const [passwordOff, setPasswordOff] = useState(false)
  const [showPassword, setShowPassword] = useState(false)
  useEffect(() => {
    $fetch<{ idps?: { id: string; name: string }[]; local_login_disabled?: boolean }>('/api/auth/login-options')
      .then((o) => { setIdps(o?.idps ?? []); setPasswordOff(!!o?.local_login_disabled) }).catch(() => {})
  }, [])

  // 로그인 요청을 처리하는 동안에는 사용자 정보가 먼저 갱신되어도 이동하지 않는다(안내를 표시해야 할 수 있다)
  const loggingIn = useRef(false)

  // 로그인 후 이동 대상(쿼리 redirect, 없으면 대시보드)
  const redirectTo = safeAfterLoginTarget(route.query.redirect)

  function goAfterLogin() {
    const dest = redirectTo
    // /oauth/·/rbi-login·/sso/ 는 앱 화면이 아닌 서버 경로(격리 브라우저 SSO 홉 — app/rbi/site.py, SAML IdP — sso/) — 전체 페이지 이동
    if (dest.startsWith('https://') || dest.startsWith('/oauth/') || dest.startsWith('/sso/') || dest === '/rbi-login' || dest.startsWith('/rbi-login?')) {
      hardNav.go(dest)
    } else {
      void navigateTo(dest)
    }
  }

  // 이미 로그인 상태이면 이동(최초 실행 시에도 확인).
  // force=1 은 OIDC prompt=login·max_age 재인증 요청이다 — 로그인 상태여도 다시 입력받는다(성공 시 handleSubmit 이 이동).
  const forceLogin = route.query.force === '1'
  const stepUpMode = route.query.stepup === '1'
  const duoDone = route.query.duo_done === '1'
  const [stepUpError] = useState(() => (stepUpMode ? readStepUpReturn() : null))
  const pendingHandle = typeof route.query.pending === 'string' ? route.query.pending : ''
  const [afterIdp] = useState(() => (typeof route.query.notice === 'string' ? loginNoticeMessage(t, route.query.notice) : null))
  useEffect(() => {
    if (user && afterIdp) setNotice(afterIdp)
    else if (user && !forceLogin && !stepUpMode && !loggingIn.current) goAfterLogin()
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [user])

  // Duo·외부 IdP 에서 돌아온 결과 — 새로 고침해도 다시 처리하지 않도록 주소에서 삭제한다
  useEffect(() => {
    const { duo_error: duoError, idp_error: idpError } = route.query
    if (typeof duoError === 'string' && duoError) {
      const left = Number.parseInt(String(route.query.remaining ?? ''), 10)
      setFlash(duoErrorMessage(t, duoError, Number.isNaN(left) ? null : left))
    } else if (typeof idpError === 'string' && idpError) setFlash(idpErrorMessage(t, idpError))
    else if (pendingHandle) {
      $fetch<LoginResult>(`/api/auth/idp/pending/${encodeURIComponent(pendingHandle)}`)
        .then(setMfa).catch(() => setFlash(idpErrorMessage(t, 'state')))
    } else return
    const sp = new URLSearchParams(window.location.search)
    for (const k of ['duo_error', 'remaining', 'idp_error', 'pending']) sp.delete(k)
    window.history.replaceState(window.history.state, '', window.location.pathname + (sp.size ? `?${sp}` : ''))
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  function finish(result: LoginResult) {
    const n = loginNoticeMessage(t, result.notice || '')
    if (n) setNotice(n)
    else goAfterLogin()
  }

  function describeError(e: AnyErr): string {
    const detail = e?.data?.detail || ''
    const statusCode = e?.statusCode || e?.status || 0
    if (typeof detail === 'string' && detail) return detail
    if (statusCode === 401) return t('auth.invalidCredentials')
    if (statusCode === 502) return t('auth.authServerUnavailable')
    return t('auth.loginError')
  }

  async function handleSubmit(ev: FormEvent) {
    ev.preventDefault()
    if (!username.trim() || !password) {
      setError(t('auth.enterCredentials'))
      return
    }
    setSubmitting(true)
    setError('')
    setNeedsVerify(false)
    setResentMsg('')
    setFlash(null)
    loggingIn.current = true
    try {
      const res = await nativeLogin(username.trim(), password, rememberMe)
      if (res.requires_2fa && res.temp_token) setMfa(res)
      else finish(res)
    } catch (e: AnyErr) {
      if (errorStatus(e) === 429 && retryAfterSeconds(e)) { setFlash(lockedMessage(t, retryAfterSeconds(e), 'login')); return }
      if (e?.data?.code === 'duo_unavailable') { setFlash({ tone: 'danger', title: t('auth.mfa.duoDown'), body: t('auth.mfa.duoDownBody') }); return }
      if (e?.data?.code === 'email_unverified') setNeedsVerify(true)
      setError(describeError(e))
    } finally {
      setSubmitting(false)
      loggingIn.current = false
    }
  }

  function backToPassword() {
    setMfa(null)
    setError('')
    setPassword('')
  }

  async function resendVerification() {
    if (resending) return
    setResending(true)
    setResentMsg('')
    try {
      const r = await $fetch<{ message: string }>('/api/auth/resend-verification', {
        method: 'POST',
        body: { username: username.trim() },
      })
      setResentMsg(r.message)
      setError('')
    } catch (e: AnyErr) {
      setError(e?.data?.detail || t('auth.resendFailed'))
    } finally {
      setResending(false)
    }
  }

  return (
    <AuthShell>
      {stepUpMode ? (
        user ? (
          <StepUpInline initialError={stepUpError} onDone={() => hardNav.go(redirectTo)} onCancel={() => { void navigateTo('/') }} />
        ) : (
          <>
            <AuthHeading title={t('auth.stepup.title')} />
            <AuthAlert tone="info" title={t('auth.stepup.needLogin')} />
            <UiButton size="lg" className="w-full font-semibold" onClick={() => hardNav.go(`/login?redirect=${encodeURIComponent(redirectTo)}`)}>{t('authScreens.login.submit')}</UiButton>
          </>
        )
      ) : notice ? (
        <>
          <AuthHeading title={t('auth.mfa.loggedIn')} />
          <AuthAlert tone={notice.tone} title={notice.title} description={notice.body} />
          <UiButton size="lg" className="w-full font-semibold" autoFocus onClick={goAfterLogin}>{t('auth.mfa.continue')}</UiButton>
        </>
      ) : duoDone && user ? (
        <>
          <AuthHeading title={t('auth.mfa.finishing')} />
          <p role="status" className="text-[13.5px] leading-relaxed text-muted-foreground">{t('auth.mfa.checkingDuo')}</p>
        </>
      ) : mfa ? (
        <LoginMfaStep
          username={username.trim() || (idps.length === 1 ? idps[0].name : t('admin.security.tabIdp'))}
          login={mfa}
          duoRedirect={`/login?duo_done=1${redirectTo === '/' ? '' : `&redirect=${encodeURIComponent(redirectTo)}`}`}
          onVerifying={(busy) => { loggingIn.current = busy }}
          onDone={finish}
          onBack={backToPassword}
        />
      ) : (
        /* 아이디·비밀번호 */
        <>
          <AuthHeading title={t('authScreens.login.title')} subtitle={subtitle} />

          {flash && <AuthAlert tone={flash.tone} title={flash.title} description={flash.body} />}
          {error && (
            <AuthAlert
              tone="danger"
              title={error}
              action={needsVerify && !resentMsg ? (
                /* 이메일 미인증으로 차단된 경우에만 표시 — 사용자가 직접 복구할 수 있도록 함 */
                <button
                  type="button"
                  className="mt-1 block font-semibold text-primary hover:underline disabled:opacity-50"
                  disabled={resending}
                  onClick={() => { void resendVerification() }}
                >{resending ? t('auth.resending') : t('auth.resendVerification')}</button>
              ) : undefined}
            />
          )}
          {resentMsg && <AuthAlert tone="success" title={resentMsg} />}

          <ExternalIdpButtons idps={idps} redirect={redirectTo} remember={rememberMe} reauth={forceLogin} />
          {passwordOff && !showPassword ? (
            <button type="button" className="self-start text-xs font-semibold text-muted-foreground hover:text-foreground hover:underline" onClick={() => setShowPassword(true)}>{t('auth.idp.useBreakGlass')}</button>
          ) : <>
          {passwordOff ? <AuthAlert tone="warning" title={t('auth.idp.breakGlassOnly')} description={t('auth.idp.breakGlassOnlyBody')} />
            : idps.length > 0 && <AuthDivider label={t('authScreens.login.or')} />}
          <form className="flex flex-col gap-[18px]" noValidate onSubmit={(e) => { void handleSubmit(e) }}>
            <UiInput
              id="username"
              modelValue={username}
              onUpdateModelValue={setUsername}
              size="lg"
              label={t('authScreens.login.identifier')}
              autocomplete="username"
              placeholder={t('auth.usernameOrEmailPlaceholder')}
              autoFocus
            />

            <div className="flex flex-col gap-1.5">
              <div className="flex items-center justify-between">
                <label htmlFor="password" className="text-xs font-semibold text-muted-foreground">{t('auth.password')}</label>
                <NuxtLink to="/forgot-password" className="text-xs font-semibold text-primary hover:underline">{t('authScreens.login.forgot')}</NuxtLink>
              </div>
              <UiPasswordInput
                id="password"
                modelValue={password}
                onUpdateModelValue={setPassword}
                size="lg"
                autocomplete="current-password"
                placeholder={t('auth.passwordPlaceholder')}
                capsLockHint={t('authScreens.login.capsLock')}
              />
            </div>

            <UiCheckbox modelValue={rememberMe} onUpdateModelValue={setRememberMe} id="rememberMe" label={t('authScreens.login.remember')} className="-my-2.5 self-start" />

            <UiButton type="submit" size="lg" className="w-full font-semibold" disabled={submitting}>
              {submitting && <UiIcon name="refresh" className="mr-2 h-4 w-4 animate-spin" />}
              {submitting ? t('authScreens.login.submitting') : t('authScreens.login.submit')}
            </UiButton>
          </form>
          </>}

          <AuthDivider label={t('authScreens.login.or')} />

          <div className="flex flex-col gap-2">
            {/* 비회원용 Git(Gitea) 바로가기 — 시그니처 초록(운영 결정으로 유지) */}
            <a
              href={giteaUrl || '/git/'}
              className="flex h-11 w-full items-center justify-center gap-2 rounded-md bg-success px-4 text-sm font-semibold text-white shadow-xs transition-colors hover:bg-success/90 focus:outline-hidden focus-visible:ring-2 focus-visible:ring-success/50"
            >
              <UiIcon name="git-branch" className="h-4 w-4" />
              {t('auth.gitShortcut')}
            </a>

            {secondaryLabel && secondaryHref && (
              <a
                href={secondaryHref}
                className="flex h-11 w-full items-center justify-center gap-2 rounded-md border border-border bg-card text-sm font-medium text-foreground transition-colors hover:bg-accent focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
              >
                {secondaryLabel}
              </a>
            )}
          </div>

          {registrationMode !== 'closed' && signupEnabled && !passwordOff && (
            <p className="text-[13px] text-muted-foreground">
              {t('authScreens.login.noAccount')}{' '}
              <NuxtLink to="/register" className="font-semibold text-primary hover:underline">{t('authScreens.login.signUp')}</NuxtLink>
            </p>
          )}
        </>
      )}

      {(footerNote || footerLinks.length > 0) && (
        <div className="flex flex-col gap-2 border-t border-border pt-4">
          {footerNote && <p className="text-xs text-muted-foreground">{footerNote}</p>}
          {footerLinks.length > 0 && (
            <div className="flex flex-wrap items-center gap-x-3 gap-y-1 text-xs text-muted-foreground lg:hidden">
              {footerLinks.map(l => <span key={l}>{l}</span>)}
            </div>
          )}
        </div>
      )}
    </AuthShell>
  )
}
