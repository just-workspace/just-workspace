/**
 * 로그인 2단계 — 아이디·비밀번호 확인 후의 단계.
 *
 *  · 수단 선택: 주 수단(Duo · OTP 앱 코드)이 둘 이상일 때만 표시한다. 하나이면 바로 그 수단으로 진행한다.
 *    복구 코드는 다른 수단을 사용할 수 없을 때의 대체 수단이다.
 *  · Duo: POST /api/auth/2fa/duo/start 가 반환한 주소로 전체 페이지를 이동한다.
 *  · OTP 앱 코드 · 복구 코드: POST /api/auth/2fa/verify. 틀리면 남은 시도 횟수, 잠기면 해제 시각을 표시한다.
 */
import { useEffect, useState, type FormEvent } from 'react'
import { $fetch, errorStatus } from '~/lib/api'
import { hardNav } from '~/lib/hardNav'
import { useI18n } from '~/i18n'
import { verify2fa, type LoginResult } from '~/composables/useAuth'
import { AuthHeading } from '~/components/auth/AuthHeading'
import { AuthAlert } from '~/components/auth/AuthAlert'
import { UiInput } from '~/components/ui/Input'
import { UiButton } from '~/components/ui/Button'
import { UiBadge } from '~/components/ui/Badge'
import { UiRadioCard } from '~/components/ui/RadioCard'
import { UiIcon } from '~/components/ui/Icon'
import { errorDetail, lockedMessage, remainingAttempts, retryAfterSeconds, wrongCodeMessage, type Msg } from '~/components/auth/mfaMessages'

export type MfaMethod = 'duo' | 'totp' | 'recovery'
const ORDER: MfaMethod[] = ['duo', 'totp', 'recovery']

/** 서버의 수단 목록을 표시 순서로 정렬한다. 목록이 없는 이전 버전의 서버는 OTP 앱 코드와 복구 코드를 허용한다 */
export function normalizeMethods(methods: string[] | undefined): MfaMethod[] {
  return methods?.length ? ORDER.filter(m => methods.includes(m)) : ['totp', 'recovery']
}

export interface LoginMfaStepProps {
  username: string
  login: LoginResult
  /** Duo 승인 후 서버가 이동시킬 주소 */
  duoRedirect: string
  /** 코드 확인 요청의 시작 — 세션이 생성되는 동안 화면이 먼저 이동하지 않게 한다 */
  onVerifying: (busy: boolean) => void
  onDone: (result: LoginResult) => void
  /** 처음부터 다시 로그인 */
  onBack: () => void
}

export function LoginMfaStep({ username, login, duoRedirect, onVerifying, onDone, onBack }: LoginMfaStepProps) {
  const { t } = useI18n()
  const methods = normalizeMethods(login.methods)
  const primary = methods.filter(m => m !== 'recovery')
  const [view, setView] = useState<MfaMethod | 'choose'>(primary.length > 1 ? 'choose' : primary[0] ?? 'recovery')
  const [pick, setPick] = useState<MfaMethod>(methods.find(m => m === login.default) ?? methods[0])
  const [code, setCode] = useState('')
  const [codeError, setCodeError] = useState('')
  const [msg, setMsg] = useState<Msg | null>(null)
  const [locked, setLocked] = useState(false)
  const [busy, setBusy] = useState(false)
  const [duoUrl, setDuoUrl] = useState('')

  function show(next: MfaMethod | 'choose') {
    setCode(''); setCodeError(''); setMsg(null); setDuoUrl('')
    setView(next)
  }

  function fail(e: unknown) {
    const status = errorStatus(e)
    const left = remainingAttempts(e)
    if (status === 429 && retryAfterSeconds(e)) { setLocked(true); setMsg(lockedMessage(t, retryAfterSeconds(e), 'login')) }
    else if (left === 0) { setLocked(true); setMsg(lockedMessage(t, null, 'login')) }
    else if (left != null) setMsg(wrongCodeMessage(t, left, view === 'recovery' ? 'recovery' : 'totp'))
    else if (status === 401) setMsg({ tone: 'info', title: t('auth.mfa.tokenExpired'), body: t('auth.mfa.duoExpiredBody') })
    else if (status === 503) setMsg({ tone: 'danger', title: t('auth.mfa.duoDown'), body: methods.includes('recovery') ? t('auth.mfa.duoDownRecovery') : t('auth.mfa.duoDownBody') })
    else setMsg({ tone: 'danger', title: errorDetail(e) || (view === 'duo' ? t('auth.mfa.duoStartFailed') : t('authScreens.twoFactor.failed')), body: t('auth.mfa.retryHint') })
  }

  async function startDuo() {
    setBusy(true); setMsg(null)
    try {
      const { auth_url } = await $fetch<{ auth_url: string }>('/api/auth/2fa/duo/start', { method: 'POST', body: { temp_token: login.temp_token, redirect: duoRedirect } })
      setDuoUrl(auth_url)
      hardNav.go(auth_url)
    } catch (e) { fail(e) }
    finally { setBusy(false) }
  }
  useEffect(() => {
    if (view === 'duo') void startDuo()
    // 화면에 진입할 때 한 번 시작한다
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [view])

  async function submitCode(ev: FormEvent) {
    ev.preventDefault()
    if (locked || busy) return
    const c = view === 'recovery' ? code.trim() : code.replace(/\s/g, '')
    if (view === 'recovery' && c.replace(/[^a-z0-9]/gi, '').length !== 8) { setCodeError(t('authScreens.twoFactor.recoveryFormat')); return }
    if (view === 'totp' && !/^\d{6}$/.test(c)) { setCodeError(t('authScreens.twoFactor.format')); return }
    setBusy(true); setCodeError(''); setMsg(null)
    onVerifying(true)
    try { onDone(await verify2fa(login.temp_token!, c)) }
    catch (e) { fail(e) }
    finally { setBusy(false); onVerifying(false) }
  }

  const NAMES: Record<MfaMethod, { name: string; desc: string; cta: string }> = {
    duo: { name: 'Duo', desc: t('auth.mfa.duoDesc'), cta: t('auth.mfa.duoNext') },
    totp: { name: t('auth.mfa.totpName'), desc: t('auth.mfa.totpDesc'), cta: t('auth.mfa.totpNext') },
    recovery: { name: t('authScreens.twoFactor.recoveryCode'), desc: t('auth.mfa.recoveryDesc'), cta: t('auth.mfa.totpNext') },
  }
  const heading = view === 'choose' ? t('auth.mfa.chooseTitle') : view === 'duo' ? t('auth.mfa.duoTitle') : NAMES[view].name
  const linkCls = 'font-semibold text-primary hover:underline'

  // 주 수단이 둘 이상이면 선택 화면으로, 하나이면 그 수단과 복구 코드 사이를 전환한다
  let other: { label: string; to: MfaMethod | 'choose' } | null = null
  if (!locked && view !== 'choose') {
    if (primary.length > 1) other = { label: t('auth.mfa.otherMethod'), to: 'choose' }
    else if (view !== 'recovery' && methods.includes('recovery')) other = { label: view === 'totp' ? t('authScreens.twoFactor.useRecovery') : t('auth.mfa.useRecovery'), to: 'recovery' }
    else if (view === 'recovery' && primary[0]) other = { label: primary[0] === 'totp' ? t('authScreens.twoFactor.useApp') : t('auth.mfa.duoNext'), to: primary[0] }
  }

  return (
    <>
      <AuthHeading title={heading} subtitle={t('auth.mfa.subUser', { u: username })} />
      {msg && <AuthAlert tone={msg.tone} title={msg.title} description={msg.body} />}

      {view === 'choose' && (
        <div className="flex flex-col gap-3">
          <div role="radiogroup" aria-label={t('auth.mfa.methodGroup')} className="flex flex-col gap-2">
            {methods.map(m => (
              <UiRadioCard
                key={m}
                layout="row"
                value={m}
                title={NAMES[m].name}
                description={NAMES[m].desc}
                modelValue={pick}
                onUpdateModelValue={v => setPick(v as MfaMethod)}
                metaSlot={login.default === m ? <UiBadge tone="neutral" tint size={18}>{t('auth.mfa.defaultBadge')}</UiBadge> : undefined}
              />
            ))}
          </div>
          <UiButton type="button" size="lg" className="w-full font-semibold" onClick={() => show(pick)}>{NAMES[pick].cta}</UiButton>
        </div>
      )}

      {view === 'duo' && (busy || duoUrl) && (
        <div role="status" className="flex flex-col items-center gap-3.5 py-2 text-center">
          <UiIcon name="loader" className="h-6 w-6 animate-spin text-primary" />
          <p className="text-[13.5px] leading-relaxed">{t('auth.mfa.toDuo')}</p>
          {duoUrl && <a href={duoUrl} className={`text-[12.5px] ${linkCls}`}>{t('auth.mfa.toDuoManual')}</a>}
        </div>
      )}
      {view === 'duo' && !busy && !duoUrl && !locked && (
        <UiButton type="button" size="lg" className="w-full font-semibold" onClick={() => void startDuo()}>{t('common.retry')}</UiButton>
      )}

      {(view === 'totp' || view === 'recovery') && (
        <form className="flex flex-col gap-[18px]" noValidate onSubmit={(e) => { void submitCode(e) }}>
          <UiInput
            key={view}
            id="otp"
            modelValue={code}
            onUpdateModelValue={(v) => { setCode(v); setCodeError('') }}
            size="lg"
            mono
            error={codeError}
            disabled={locked}
            autoFocus
            {...(view === 'recovery'
              ? { label: t('authScreens.twoFactor.recoveryCode'), hint: t('authScreens.twoFactor.recoveryHint'), autocomplete: 'off', autoCapitalize: 'none', spellCheck: 'false' as const, maxLength: 12, placeholder: 'xxxx-xxxx' }
              : { label: t('authScreens.twoFactor.code'), autocomplete: 'one-time-code', inputMode: 'numeric' as const, maxLength: 6, placeholder: '000000' })}
          />
          <UiButton type="submit" size="lg" className="w-full font-semibold" disabled={busy || locked}>
            {busy ? t('authScreens.login.submitting') : t('authScreens.twoFactor.submit')}
          </UiButton>
        </form>
      )}

      <p className="flex flex-wrap items-center gap-x-4 gap-y-1 text-[13px] text-muted-foreground">
        {other && <button type="button" className={linkCls} onClick={() => show(other!.to)}>{other.label}</button>}
        <button type="button" className={linkCls} onClick={onBack}>{t('authScreens.twoFactor.back')}</button>
      </p>
    </>
  )
}
