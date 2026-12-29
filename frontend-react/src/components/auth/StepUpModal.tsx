/**
 * 재인증(본인 확인).
 *
 * 하나의 흐름(useStepUpFlow)을 두 가지 형태로 표시한다.
 *  · StepUpModal — 보호 대상 API 가 거부되었을 때의 창(StepUpHost 가 하나만 렌더링한다)
 *  · StepUpInline — /login?stepup=1&redirect=…(연동 앱이 2단계 인증 세션을 요구할 때) 로그인 화면 안의 표시
 *
 * 첫 화면은 서버가 반환한 수단(/api/auth/stepup/status 의 methods)에 따라 결정한다.
 *  duo_push → 푸시 승인 대기 · duo → Duo 화면으로 이동 · totp → OTP 앱 코드 · password → 비밀번호 · idp → 외부 IdP 에 다시 로그인
 *  · recovery → 복구 코드
 */
import { useEffect, useRef, useState, type FormEvent, type ReactNode } from 'react'
import { $fetch, errorStatus, type StepUpRequest } from '~/lib/api'
import { hardNav } from '~/lib/hardNav'
import { useI18n } from '~/i18n'
import { useAuth } from '~/composables/useAuth'
import { addToast } from '~/composables/useToast'
import {
  canResume, clearPendingStepUp, finishStepUp, installStepUp, resumePendingStepUp, savePendingStepUp, stepUpReturnTo, useStepUpState,
  type StepUpReturn, type StepUpStatus,
} from '~/composables/useStepUp'
import { AuthHeading } from '~/components/auth/AuthHeading'
import { AuthAlert } from '~/components/auth/AuthAlert'
import { UiModal } from '~/components/ui/Modal'
import { UiButton } from '~/components/ui/Button'
import { UiInput } from '~/components/ui/Input'
import { UiPasswordInput } from '~/components/ui/PasswordInput'
import { UiIcon } from '~/components/ui/Icon'
import { UiSkeleton } from '~/components/ui/Skeleton'
import {
  errorDetail, lockedMessage, remainingAttempts, retryAfterSeconds, stepUpErrorMessage, wrongCodeMessage, type CodeKind, type Msg,
} from '~/components/auth/mfaMessages'

/** 푸시 승인을 기다리는 시간(초). Duo 의 푸시는 60초 후 만료된다 */
export const PUSH_WAIT_S = 90
const POLL_MS = 2000

type View = 'loading' | 'loadError' | 'locked' | 'none' | 'push' | 'pushWait' | 'pushTimeout' | 'redirect' | 'password' | 'idp' | CodeKind

export function firstStepUpView(methods: string[]): View {
  if (methods.includes('duo_push')) return 'push'
  if (methods.includes('duo')) return 'redirect'
  for (const m of ['totp', 'password', 'idp', 'recovery'] as const) if (methods.includes(m)) return m
  return 'none'
}

export interface StepUpFlowProps {
  /** 거부된 원래 요청(다른 화면으로 이동할 때 보관한다) */
  request?: StepUpRequest | null
  /** Duo 화면에서 돌아온 주소의 실패 사유 */
  initialError?: StepUpReturn | null
  onDone: () => void
  onCancel: () => void
}

interface Alternative { key: View; label: string; desc?: string; icon: string }

function useStepUpFlow({ request = null, initialError = null, onDone }: StepUpFlowProps, inline: boolean) {
  const { t } = useI18n()
  const [status, setStatus] = useState<StepUpStatus | null>(null)
  const [view, setView] = useState<View>('loading')
  const [msg, setMsg] = useState<Msg | null>(initialError ? stepUpErrorMessage(t, initialError.reason, initialError.remaining) : null)
  const [value, setValue] = useState('')
  const [fieldError, setFieldError] = useState('')
  const [busy, setBusy] = useState(false)
  const [lockSeconds, setLockSeconds] = useState<number | null>(null)
  const pollRef = useRef<ReturnType<typeof setInterval> | undefined>(undefined)

  const stopPolling = () => clearInterval(pollRef.current)
  useEffect(() => stopPolling, [])

  function show(v: View, m: Msg | null = null) {
    stopPolling()
    setValue(''); setFieldError(''); setMsg(m); setView(v)
  }

  async function load() {
    show('loading', msg)
    try {
      const s = await $fetch<StepUpStatus>('/api/auth/stepup/status')
      setStatus(s)
      if (inline && s.fresh && !initialError) onDone()
      else if (request?.locked || s.locked_seconds > 0) { setLockSeconds(s.locked_seconds || null); show('locked') }
      else setView(firstStepUpView(s.methods))
    } catch { setView('loadError') }
  }
  useEffect(() => {
    void load()
    // 마운트 시 1회
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  /** 공통 실패 처리. 401 은 호출부가 수단에 맞는 문구를 표시한다 */
  async function fail(e: unknown, wrong: (left: number | null) => Msg) {
    const code = errorStatus(e)
    const left = remainingAttempts(e)
    if (code === 429 && retryAfterSeconds(e)) { setLockSeconds(retryAfterSeconds(e)); show('locked') }
    else if (code === 401 && left === 0) {
      // 마지막 실패의 응답에는 잠금 시간이 없으므로 상태를 다시 조회한다
      const s = await $fetch<StepUpStatus>('/api/auth/stepup/status').catch(() => null)
      setLockSeconds(s?.locked_seconds || null)
      show('locked')
    }
    else if (code === 401 && left != null) setMsg(wrong(left))
    else setMsg({ tone: 'danger', title: errorDetail(e) || t('auth.stepup.failed') })
  }

  async function submit(url: string, body: Record<string, string>, wrong: (left: number | null) => Msg) {
    setBusy(true); setFieldError(''); setMsg(null)
    try { await $fetch(url, { method: 'POST', body }); onDone() }
    catch (e) { await fail(e, wrong) }
    finally { setBusy(false) }
  }

  function submitField() {
    if (busy || !value) return
    if (view === 'password') {
      void submit('/api/auth/stepup/password', { password: value }, left => ({
        tone: 'danger', title: t('auth.stepup.passwordWrong'), body: left == null ? undefined : t('auth.mfa.remaining', { n: left }),
      }))
      return
    }
    const kind = view as CodeKind
    const code = kind === 'recovery' ? value.trim() : value.replace(/\s/g, '')
    if (kind === 'recovery' && code.replace(/[^a-z0-9]/gi, '').length !== 8) setFieldError(t('authScreens.twoFactor.recoveryFormat'))
    else if (kind === 'totp' && !/^\d{6}$/.test(code)) setFieldError(t('authScreens.twoFactor.format'))
    else if (kind === 'duoPasscode' && !/^\d{6,12}$/.test(code)) setFieldError(t('auth.stepup.duoPasscodeFormat'))
    else void submit(kind === 'duoPasscode' ? '/api/auth/stepup/duo/passcode' : '/api/auth/stepup/totp', { code }, left => wrongCodeMessage(t, left, kind))
  }

  async function sendPush() {
    setBusy(true); setMsg(null)
    try {
      const { txid } = await $fetch<{ txid: string }>('/api/auth/stepup/duo/push', { method: 'POST' })
      show('pushWait')
      const deadline = Date.now() + PUSH_WAIT_S * 1000
      let inFlight = false
      pollRef.current = setInterval(() => {
        if (Date.now() > deadline) { show('pushTimeout'); return }
        if (inFlight) return
        inFlight = true
        $fetch<{ state: string; remaining_attempts?: number }>(`/api/auth/stepup/duo/push/${encodeURIComponent(txid)}`)
          .then((r) => {
            if (r.state === 'allow') { stopPolling(); onDone() }
            else if (r.state === 'timeout') show('pushTimeout')
            else if (r.state === 'denied') show('push', stepUpErrorMessage(t, 'denied', r.remaining_attempts ?? null))
          })
          .catch((e) => {
            if (errorStatus(e) === 400) show('pushTimeout')
            else if (errorStatus(e) === 429 && retryAfterSeconds(e)) { setLockSeconds(retryAfterSeconds(e)); show('locked') }
          })
          .finally(() => { inFlight = false })
      }, POLL_MS)
    } catch (e) { await fail(e, () => ({ tone: 'danger', title: t('auth.stepup.failed') })) }
    finally { setBusy(false) }
  }

  async function leave(url: string, body: Record<string, string>, failed: string) {
    setBusy(true); setMsg(null)
    try {
      const { auth_url } = await $fetch<{ auth_url: string }>(url, { method: 'POST', body: { return_to: stepUpReturnTo(), ...body } })
      if (inline) clearPendingStepUp()
      else savePendingStepUp(request)
      hardNav.go(auth_url)
    } catch (e) {
      setBusy(false)
      await fail(e, () => ({ tone: 'danger', title: failed }))
    }
  }

  const methods = status?.methods ?? []
  const ALTERNATIVES: (Alternative | false)[] = [
    methods.includes('duo_push') && { key: 'push', icon: 'bell', label: t('auth.stepup.useDuoPush') },
    methods.includes('duo_push') && { key: 'duoPasscode', icon: 'hash', label: t('auth.stepup.useDuoPasscode'), desc: t('auth.stepup.useDuoPasscodeDesc') },
    methods.includes('duo') && { key: 'redirect', icon: 'external-link', label: t('auth.stepup.useDuoPrompt'), desc: t('auth.stepup.useDuoPromptDesc') },
    methods.includes('totp') && { key: 'totp', icon: 'smartphone', label: t('auth.stepup.useTotp'), desc: t('auth.mfa.totpDesc') },
    methods.includes('recovery') && { key: 'recovery', icon: 'lock', label: t('auth.stepup.useRecovery'), desc: t('auth.stepup.useRecoveryDesc') },
  ]
  const current: View = view === 'pushWait' || view === 'pushTimeout' ? 'push' : view
  const alternatives = ['loading', 'loadError', 'locked', 'none'].includes(view) ? []
    : ALTERNATIVES.filter((a): a is Alternative => !!a && a.key !== current)

  const intro = (text?: string) => text && <p className="text-[13px] leading-relaxed text-muted-foreground [word-break:keep-all]">{text}</p>
  const field = (input: ReactNode) => <form noValidate onSubmit={(e: FormEvent) => { e.preventDefault(); submitField() }}>{input}<button type="submit" className="hidden" /></form>
  const alert = msg && <AuthAlert tone={msg.tone} title={msg.title} description={msg.body} />
  const codeField = (label: string, props: { placeholder: string; maxLength: number }) => field(
    <UiInput
      key={view}
      label={label}
      modelValue={value}
      onUpdateModelValue={(v) => { setValue(v); setFieldError('') }}
      mono
      error={fieldError}
      inputMode={view === 'recovery' ? undefined : 'numeric'}
      autocomplete={view === 'totp' ? 'one-time-code' : 'off'}
      data-autofocus
      {...props}
    />,
  )

  let title = t('auth.stepup.title')
  let content: ReactNode = null
  let cta: { label: string; icon?: string; onClick: () => void; disabled?: boolean } | null = null
  const confirm = { label: t('common.confirm'), onClick: submitField, disabled: busy || !value }

  switch (view) {
    case 'loading':
      content = <UiSkeleton preset="text" rows={2} />
      break
    case 'loadError':
      content = <AuthAlert tone="danger" title={t('auth.stepup.loadError')} />
      cta = { label: t('common.retry'), icon: 'refresh', onClick: () => void load() }
      break
    case 'locked': {
      const m = lockedMessage(t, lockSeconds, 'stepup')
      title = m.title
      content = intro(m.body)
      break
    }
    case 'none':
      content = intro(status?.duo_down ? t('auth.stepup.noMethodDuoDown') : t('auth.stepup.noMethod'))
      break
    case 'push':
      content = <>{intro(t('auth.stepup.duoIntro'))}{alert}</>
      cta = { label: t('auth.stepup.duoCta'), onClick: () => void sendPush(), disabled: busy }
      break
    case 'pushWait':
      title = t('auth.stepup.duoWaitTitle')
      content = (
        <>
          {intro(t('auth.stepup.duoWaitBody'))}
          <div role="status" className="flex items-center gap-2.5 rounded-md border border-border bg-muted/40 px-3 py-2.5 text-[13px]">
            <UiIcon name="loader" className="h-4 w-4 shrink-0 animate-spin text-primary" />{t('auth.stepup.waiting')}
          </div>
        </>
      )
      break
    case 'pushTimeout':
      title = t('auth.stepup.timeoutTitle')
      content = intro(t('auth.stepup.timeoutBody'))
      cta = { label: t('auth.stepup.resend'), icon: 'refresh', onClick: () => void sendPush(), disabled: busy }
      break
    case 'redirect':
      title = t('auth.stepup.redirectTitle')
      content = <>{intro(inline || canResume(request) ? t('auth.stepup.redirectBody') : t('auth.stepup.redirectBodyManual'))}{alert}</>
      cta = { label: t('auth.stepup.redirectCta'), icon: 'external-link', onClick: () => void leave('/api/auth/stepup/duo/start', {}, t('auth.mfa.duoStartFailed')), disabled: busy }
      break
    case 'idp': {
      const [first, ...others] = status?.idps ?? []
      const go = (id: string) => void leave('/api/auth/stepup/idp', { provider_id: id }, t('auth.idp.unavailable'))
      content = (
        <>
          {intro(inline || canResume(request) ? t('auth.stepup.idpIntro') : t('auth.stepup.idpIntroManual'))}
          {others.map(p => <UiButton key={p.id} variant="outline" size="sm" icon="external-link" disabled={busy} onClick={() => go(p.id)}>{t('auth.stepup.idpCta', { name: p.name })}</UiButton>)}
          {alert}
        </>
      )
      if (first) cta = { label: t('auth.stepup.idpCta', { name: first.name }), icon: 'external-link', onClick: () => go(first.id), disabled: busy }
      break
    }
    case 'password':
      content = (
        <>
          {intro(t('auth.stepup.passwordIntro'))}
          {field(<UiPasswordInput label={t('auth.password')} modelValue={value} onUpdateModelValue={setValue} autocomplete="current-password" autofocus />)}
          {alert}
        </>
      )
      cta = confirm
      break
    case 'totp':
      content = <>{intro(t('auth.stepup.totpIntro'))}{codeField(t('auth.mfa.totpName'), { placeholder: '000000', maxLength: 7 })}{alert}</>
      cta = confirm
      break
    case 'duoPasscode':
      content = <>{intro(t('auth.stepup.useDuoPasscodeDesc'))}{codeField(t('auth.stepup.duoPasscodeLabel'), { placeholder: '000000', maxLength: 14 })}{alert}</>
      cta = confirm
      break
    case 'recovery':
      content = <>{intro(t('auth.stepup.recoveryIntro'))}{codeField(t('authScreens.twoFactor.recoveryCode'), { placeholder: 'xxxx-xxxx', maxLength: 12 })}{alert}</>
      cta = confirm
      break
  }
  const closing = view === 'locked' || view === 'none'
  return { title, content, cta, alternatives, choose: (v: View) => show(v), cancelLabel: closing ? t('common.close') : t('common.cancel') }
}

type Flow = ReturnType<typeof useStepUpFlow>

/** 다른 확인 방법의 목록 */
function Alternatives({ flow }: { flow: Flow }) {
  const { t } = useI18n()
  if (!flow.alternatives.length) return null
  return (
    <div className="flex flex-col gap-1.5 border-t border-border pt-3">
      <span className="text-xs font-semibold text-muted-foreground">{t('auth.stepup.otherWays')}</span>
      {flow.alternatives.map(a => (
        <button
          key={a.key}
          type="button"
          onClick={() => flow.choose(a.key)}
          className="flex w-full min-w-0 items-center gap-3 rounded-lg border border-border bg-card px-3 py-2.5 text-left transition-colors hover:border-primary/60 hover:bg-accent focus-visible:outline-hidden focus-visible:ring-2 focus-visible:ring-ring"
        >
          <UiIcon name={a.icon} className="h-4 w-4 shrink-0 text-primary" />
          <span className="flex min-w-0 flex-1 flex-col">
            <span className="text-[13px] font-semibold text-foreground">{a.label}</span>
            {a.desc && <span className="text-xs text-muted-foreground [word-break:keep-all]">{a.desc}</span>}
          </span>
        </button>
      ))}
    </div>
  )
}

export function StepUpModal(props: StepUpFlowProps) {
  const f = useStepUpFlow(props, false)
  return (
    <UiModal
      size="480"
      persistent
      ariaLabel={f.title}
      titleSlot={(
        <span className="flex min-w-0 items-center gap-2">
          <UiIcon name="shield" className="h-5 w-5 shrink-0 text-primary" />
          <span className="truncate">{f.title}</span>
        </span>
      )}
      onClose={props.onCancel}
      footer={(
        <>
          <UiButton variant="ghost" size="sm" onClick={props.onCancel}>{f.cancelLabel}</UiButton>
          {f.cta && <UiButton size="sm" icon={f.cta.icon} disabled={f.cta.disabled} onClick={f.cta.onClick}>{f.cta.label}</UiButton>}
        </>
      )}
    >
      <div className="flex min-w-0 flex-col gap-3">
        {f.content}
        <Alternatives flow={f} />
      </div>
    </UiModal>
  )
}

/** 로그인 화면 안의 표시(/login?stepup=1) */
export function StepUpInline(props: StepUpFlowProps) {
  const f = useStepUpFlow(props, true)
  return (
    <>
      <AuthHeading title={f.title} />
      <div className="flex flex-col gap-3">{f.content}</div>
      <div className="flex flex-col gap-2">
        {f.cta && <UiButton size="lg" className="w-full font-semibold" icon={f.cta.icon} disabled={f.cta.disabled} onClick={f.cta.onClick}>{f.cta.label}</UiButton>}
        <UiButton variant="ghost" size="lg" className="w-full" onClick={props.onCancel}>{f.cancelLabel}</UiButton>
      </div>
      <Alternatives flow={f} />
    </>
  )
}

/** 앱 루트에 하나 — $fetch 의 처리기를 등록하고 창을 렌더링한다. Duo 화면에서 돌아온 요청을 이어서 처리한다. */
export function StepUpHost() {
  const { t } = useI18n()
  const { user } = useAuth()
  const { open, request, initialError } = useStepUpState()
  useEffect(() => installStepUp(), [])

  const resumed = useRef(false)
  useEffect(() => {
    // 로그인 화면(/login?stepup=1)은 자체 흐름을 사용한다
    if (!user || resumed.current || window.location.pathname === '/login') return
    resumed.current = true
    void resumePendingStepUp().then((r) => {
      if (r === 'resumed') addToast('success', t('auth.stepup.resumed'))
      else if (r === 'verified') addToast('info', t('auth.stepup.runAgain'))
      else if (r === 'failed') addToast('error', t('auth.stepup.resumeFailed'))
    })
  }, [user, t])

  if (!open) return null
  return <StepUpModal request={request} initialError={initialError} onDone={() => finishStepUp(true)} onCancel={() => finishStepUp(false)} />
}
