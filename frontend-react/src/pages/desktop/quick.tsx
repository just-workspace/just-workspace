// 데스크톱 퀵런처 — 데스크톱 앱의 항상 위 작은 창(apps/desktop/src/main/windows/launcher.ts)이 이 화면을 표시한다.
//  - 입력 한 줄 + [화면 캡처 첨부]·[파일 첨부] + 답 길이(짧은 답/긴 답) → 내장 AI 와 같은 API(/api/ai/conversations/{id}/chat)로 보내 스트림을 받는다.
//  - 답이 6줄을 넘으면 접고 [앱에서 이어 보기](본문 창에서 그 대화). Enter 보내기 · Ctrl+Enter 앱에서 열기 · Esc 닫기.
//  - 캡처·파일은 [보내기] 전까지 이 컴퓨터에만 있다 — 전송할 때 처음 /api/ai/attachments 로 올린다.
//  - 처음 열면 최근 대화 한 줄, 서버에 못 닿으면 "질문은 보내지 않았습니다" + [다시 연결].
//  창 바깥(window.jwDesktop)이 없으면(브라우저) 안내만 보인다.
import { useCallback, useEffect, useLayoutEffect, useRef, useState, type KeyboardEvent } from 'react'
import { useStore } from 'zustand'
import { useI18n } from '~/i18n'
import { useHead } from '~/lib/head'
import { $fetch } from '~/lib/api'
import { getDesktopBridge, type DesktopCaptureResult } from '~/lib/desktopBridge'
import { aiStreamStore, setAiView, startAiRun, type AiRunMsg } from '~/composables/useAiStreams'
import { aiUploadAttachment } from '~/utils/aiUpload'
import { captureModeKey, captureToFile, FOLDED_PX, isUnreachable, shouldFold } from '~/utils/quickLauncher'
import { AiMessage } from '~/components/ai/AiMessage'
import { UiIcon } from '~/components/ui/Icon'
import { UiIconButton } from '~/components/ui/IconButton'
import { UiSegment } from '~/components/ui/Segment'
import { UiKeycap } from '~/components/ui/Keycap'
import { UiButton } from '~/components/ui/Button'
import { UiStatusDot } from '~/components/ui/StatusDot'

interface AiStatusLite { configured?: boolean; vision?: boolean; model?: string }
interface Staged { key: string; file: File; kind: 'capture' | 'file'; label: string; size?: string }
type Len = 'short' | 'long'

const LEN_KEY = 'jw.quick.len'
function readLen(): Len {
  try { return localStorage.getItem(LEN_KEY) === 'long' ? 'long' : 'short' } catch { return 'short' }
}

let seq = 0

export default function DesktopQuickPage() {
  const { t } = useI18n()
  useHead({ title: t('desktopApp.quick.title') })
  const bridge = getDesktopBridge()
  const cardRef = useRef<HTMLDivElement | null>(null)
  const inputRef = useRef<HTMLInputElement | null>(null)
  const fileRef = useRef<HTMLInputElement | null>(null)
  const answerRef = useRef<HTMLDivElement | null>(null)

  const [input, setInput] = useState('')
  const [staged, setStaged] = useState<Staged[]>([])
  const [len, setLen] = useState<Len>(readLen)
  const [status, setStatus] = useState<AiStatusLite | null>(null)
  const [offline, setOffline] = useState(false)
  const [reconnecting, setReconnecting] = useState(false)
  const [recent, setRecent] = useState<Array<{ id: string; title: string }>>([])
  const [convId, setConvId] = useState<string | null>(null)
  const [question, setQuestion] = useState('')
  const [answer, setAnswer] = useState<AiRunMsg | null>(null)
  const [sending, setSending] = useState(false)
  const [error, setError] = useState('')
  const [captureIssue, setCaptureIssue] = useState<'denied' | 'failed' | null>(null)
  const [answerPx, setAnswerPx] = useState(0)

  // 받는 중인 답(전역 저장소) — 종료되면 저장소에서 빠지므로 변경될 때마다 마지막 모습을 남겨 유지한다.
  // 그리기를 거치지 않고 저장소를 바로 구독한다(짧은 답은 한 번 그리기 전에 끝나 저장소에서 빠질 수 있다)
  const convRef = useRef<string | null>(null)
  useEffect(() => aiStreamStore.subscribe((s) => {
    const id = convRef.current
    const r = id ? Object.values(s.runs).find(x => x.convId === id) : undefined
    if (r) setAnswer(r.msg)
  }), [])
  const streaming = useStore(aiStreamStore, s => !!convId && Object.values(s.runs).some(r => r.convId === convId && r.active))

  // 투명 창 — 카드 바깥은 비친다
  useEffect(() => {
    const els = [document.documentElement, document.body]
    const prev = els.map(e => e.style.background)
    for (const e of els) e.style.background = 'transparent'
    return () => { els.forEach((e, i) => { e.style.background = prev[i] }) }
  }, [])

  // 이 창에 표시 중인 대화 — 완료 토스트("AI 답변이 완료됐습니다")를 이 창에 표시하지 않는다
  useEffect(() => { setAiView(true, convId) }, [convId])
  useEffect(() => () => setAiView(false, null), [])

  const loadStatus = useCallback(async (): Promise<AiStatusLite | null> => {
    try {
      const st = await $fetch<AiStatusLite>('/api/ai/status', { credentials: 'include' })
      setStatus(st)
      setOffline(false)
      return st
    } catch (e) {
      if (isUnreachable(e)) setOffline(true)
      return null
    }
  }, [])

  const loadRecent = useCallback(async () => {
    try {
      const r = await $fetch<{ conversations: Array<{ id: string; title: string }> }>('/api/ai/conversations', { credentials: 'include' })
      setRecent((r.conversations || []).slice(0, 2).map(c => ({ id: c.id, title: c.title })))
    } catch { /* 최근 줄 없이 */ }
  }, [])

  useEffect(() => { void loadStatus(); void loadRecent() }, [loadStatus, loadRecent])

  // 카드 높이 → 창 높이(그림자 여백 48)
  useLayoutEffect(() => {
    const el = cardRef.current
    if (!el || !bridge) return
    const report = () => bridge.resizeLauncher(Math.ceil(el.getBoundingClientRect().height) + 48)
    report()
    if (typeof ResizeObserver === 'undefined') return
    const ro = new ResizeObserver(report)
    ro.observe(el)
    return () => ro.disconnect()
  }, [bridge])

  // 답 높이(접기 판정)
  useLayoutEffect(() => {
    const el = answerRef.current
    if (!el) return
    setAnswerPx(el.scrollHeight)
  }, [answer?.content])

  const addCapture = useCallback((c: DesktopCaptureResult | undefined) => {
    if (!c) return
    if (c.ok) {
      setCaptureIssue(null)
      setStaged(l => [...l.filter(x => x.kind !== 'capture'), {
        key: `c${++seq}`, file: captureToFile(c), kind: 'capture', label: t(captureModeKey(c.mode)), size: `${c.width}×${c.height}`,
      }])
    } else if (c.reason === 'denied' || c.reason === 'failed') setCaptureIssue(c.reason)
    inputRef.current?.focus()
  }, [t])

  // 창이 뜰 때마다 — 입력에 포커스, 캡처 단축키면 캡처한 것을 연결한다, 처음 상태면 최근 줄을 새로
  useEffect(() => {
    if (!bridge) return
    return bridge.onLauncherShow((p) => {
      inputRef.current?.focus()
      if (p.reason === 'capture') addCapture(p.capture)
      if (!answer && !question) void loadRecent()
      if (offline) void loadStatus()
    })
  }, [bridge, addCapture, answer, question, offline, loadRecent, loadStatus])

  function reset() {
    convRef.current = null
    setInput(''); setStaged([]); setConvId(null); setQuestion(''); setAnswer(null); setError(''); setCaptureIssue(null)
  }

  function close() {
    reset()
    bridge?.closeLauncher()
  }

  async function capture() {
    if (!bridge) return
    addCapture(await bridge.capture())
  }

  function addFiles(files: FileList | null) {
    if (!files?.length) return
    setStaged(l => [...l, ...Array.from(files).slice(0, 10).map(f => ({ key: `f${++seq}`, file: f, kind: 'file' as const, label: f.name }))])
  }

  function openInApp(id = convId) {
    bridge?.openInApp(id ? `/ai?c=${encodeURIComponent(id)}` : '/ai')
  }

  async function reconnect() {
    setReconnecting(true)
    const st = await loadStatus()
    setReconnecting(false)
    if (st) { void loadRecent(); inputRef.current?.focus() }
  }

  /** 보내기. thenOpen = Ctrl+Enter(전송한 뒤 그 대화를 앱에서 연다) */
  async function send(thenOpen = false) {
    const text = input.trim()
    if (!text && !staged.length) { if (thenOpen) openInApp(); return }
    if (sending || streaming) return
    setError('')
    setSending(true)
    try {
      // 연결 확인을 먼저 — 못 닿으면 아무것도 올리지 않고 입력을 그대로 유지한다(catch 에서 연결 끊김 표시)
      const st = await $fetch<AiStatusLite>('/api/ai/status', { credentials: 'include' })
      setStatus(st)
      setOffline(false)
      if (!st.configured) { setError(t('desktopApp.quick.notConfigured')); return }
      if (staged.some(s => s.file.type.startsWith('image/')) && st.vision === false) { setError(t('desktopApp.quick.noVision')); return }

      let cid = convId
      if (!cid) {
        const c = await $fetch<{ id: string }>('/api/ai/conversations', { method: 'POST', credentials: 'include', body: { title: t('ai.untitled') } })
        cid = c.id
        convRef.current = cid
        setConvId(cid)
      }
      const ids: string[] = []
      for (const s of staged) {
        const a = await aiUploadAttachment(s.file, cid, () => {})
        if (!a.id || a.status !== 'ready') { setError(t('desktopApp.quick.uploadFailed', { name: s.label })); return }
        ids.push(a.id)
      }
      const now = new Date().toISOString()
      const asst: AiRunMsg = {
        role: 'assistant', content: '', streaming: true, tools: [], steps: [], citations: [],
        model: st.model || undefined, ai_generated: true, created_at: now, started_at: now,
      }
      setQuestion(text)
      setAnswer(asst)
      setInput('')
      setStaged([])
      const body: Record<string, unknown> = { content: text, answer_length: len }
      if (ids.length) body.attachment_ids = ids
      const p = startAiRun({ convId: cid, url: `/api/ai/conversations/${cid}/chat`, body, msg: asst })
      setSending(false)
      if (thenOpen) {
        // 질문이 서버에 저장된 뒤(답 id 를 받으면) 연다 — 본문 창의 AI 화면이 이어 받는다
        const opened = { v: false }
        const open = () => { if (!opened.v) { opened.v = true; openInApp(cid) } }
        const off = aiStreamStore.subscribe(s => { if (Object.values(s.runs).some(r => r.convId === cid && r.msgId)) { off(); open() } })
        void p.finally(() => { off(); open() })
      }
      await p
    } catch (e: any) {
      if (isUnreachable(e)) setOffline(true)
      else setError(t('desktopApp.quick.sendFailed', { msg: e?.data?.detail || e?.message || String(e) }))
    } finally {
      setSending(false)
    }
  }

  function onKey(e: KeyboardEvent<HTMLInputElement>) {
    if (e.nativeEvent.isComposing) return
    if (e.key === 'Enter') {
      e.preventDefault()
      void send(e.ctrlKey || e.metaKey)
    } else if (e.key === 'Escape') {
      e.preventDefault()
      close()
    }
  }

  // 입력창 밖에서 누른 Esc 도 닫기
  useEffect(() => {
    const on = (e: globalThis.KeyboardEvent) => { if (e.key === 'Escape' && !e.defaultPrevented) close() }
    window.addEventListener('keydown', on)
    return () => window.removeEventListener('keydown', on)
  })

  if (!bridge) {
    return (
      <div className="flex min-h-dvh items-center justify-center p-6">
        <p className="text-sm text-muted-foreground">{t('desktopApp.quick.desktopOnly')}</p>
      </div>
    )
  }

  const content = answer?.content || ''
  const folded = !!answer && shouldFold(content, answerPx)
  const model = answer?.model || status?.model || ''
  const lens = [{ value: 'short', label: t('desktopApp.quick.short') }, { value: 'long', label: t('desktopApp.quick.long') }]
  const showRecent = !answer && !question && recent.length > 0 && !offline

  return (
    <div className="p-6">
      <div
        ref={cardRef}
        role="dialog"
        aria-label={t('desktopApp.quick.dialogLabel')}
        className="w-[680px] overflow-hidden rounded-[16px] border border-border bg-popover text-foreground shadow-[0_24px_64px_rgb(0_0_0/0.5)]"
      >
        {/* 입력 줄 */}
        <div className="flex items-center gap-3 px-4 py-3.5">
          <UiIcon name="sparkles" size={20} className="shrink-0 text-primary" />
          <label htmlFor="ql-input" className="sr-only">{t('desktopApp.quick.inputLabel')}</label>
          <input
            id="ql-input"
            ref={inputRef}
            autoFocus
            value={input}
            onChange={e => setInput(e.target.value)}
            onKeyDown={onKey}
            placeholder={t('desktopApp.quick.placeholder')}
            disabled={offline}
            className="min-w-0 flex-1 border-0 bg-transparent text-[17px] text-foreground outline-none placeholder:text-muted-foreground"
          />
          <UiIconButton label={t('desktopApp.quick.attachCapture')} icon="scan" size="md" variant="ghost" onClick={() => void capture()} disabled={offline} />
          <UiIconButton label={t('desktopApp.quick.attachFile')} icon="paperclip" size="md" variant="ghost" onClick={() => fileRef.current?.click()} disabled={offline} />
          <input ref={fileRef} type="file" multiple hidden onChange={(e) => { addFiles(e.target.files); e.target.value = '' }} />
        </div>

        {/* 첨부 칩 + 답 길이 */}
        <div className="flex flex-wrap items-center gap-2 px-4 pb-3">
          {staged.map(s => (
            <span key={s.key} className="inline-flex h-7 items-center gap-1.5 rounded-[8px] border border-border pl-2 text-xs">
              <UiIcon name={s.kind === 'capture' ? 'image' : 'paperclip'} size={14} className="text-primary" />
              <span className="max-w-[220px] truncate">{s.label}</span>
              {s.size && <span className="font-mono">{s.size}</span>}
              <UiIconButton label={t('desktopApp.quick.removeAttachment')} icon="close" size="sm" variant="ghost" className="h-6 w-6" onClick={() => setStaged(l => l.filter(x => x.key !== s.key))} />
            </span>
          ))}
          {staged.length > 0 && <span className="text-[11.5px] text-muted-foreground">{t('desktopApp.quick.localOnly')}</span>}
          <span className="flex-1" />
          <UiSegment ariaLabel={t('desktopApp.quick.lengthLabel')} items={lens} modelValue={len} size="sm"
            onUpdateModelValue={(v) => { const n: Len = v === 'long' ? 'long' : 'short'; setLen(n); try { localStorage.setItem(LEN_KEY, n) } catch { /* 저장 안 돼도 이번엔 사용한다 */ } }} />
        </div>

        {/* 서버에 못 닿음 */}
        {offline && (
          <div role="alert" className="flex items-center gap-2.5 border-t border-border px-4 py-3">
            <UiStatusDot status="down" label={t('desktopApp.quick.disconnected')} />
            <span className="flex-1 text-[13px]">{t('desktopApp.quick.offline')}</span>
            <UiButton variant="outline" size="xs" icon="refresh" disabled={reconnecting} onClick={() => void reconnect()}>
              {reconnecting ? t('desktopApp.quick.reconnecting') : t('desktopApp.quick.reconnect')}
            </UiButton>
          </div>
        )}

        {/* 캡처 문제 · 오류 */}
        {captureIssue && (
          <div role="alert" className="flex items-center gap-2.5 border-t border-border px-4 py-2.5 text-[13px]">
            <UiIcon name="alert-circle" size={16} className="shrink-0 text-danger" />
            <span className="flex-1">{t(captureIssue === 'denied' ? 'desktopApp.quick.captureDenied' : 'desktopApp.quick.captureFailed')}</span>
            {captureIssue === 'denied' && bridge.platform === 'darwin' && (
              <UiButton variant="outline" size="xs" onClick={() => void bridge.openScreenPermission()}>{t('desktopApp.quick.openPermission')}</UiButton>
            )}
          </div>
        )}
        {error && <p role="alert" className="m-0 border-t border-border px-4 py-2.5 text-[13px] text-danger">{error}</p>}

        {/* 처음 열었을 때 — 최근 대화 */}
        {showRecent && (
          <div className="border-t border-border px-4 py-2.5 text-xs text-muted-foreground">
            {t('desktopApp.quick.recent')}{' '}
            {recent.map((c, i) => (
              <span key={c.id}>
                {i > 0 && ' · '}
                <button type="button" className="hover:text-foreground hover:underline" onClick={() => openInApp(c.id)}>{c.title}</button>
              </span>
            ))}
          </div>
        )}

        {/* 답 */}
        {answer && (
          <div className="flex flex-col gap-2.5 border-t border-border px-[18px] py-3.5 text-[14.5px] leading-6">
            {question && <p className="m-0 truncate text-xs text-muted-foreground">{question}</p>}
            <div className="relative overflow-hidden" style={folded ? { maxHeight: FOLDED_PX } : undefined}>
              <div ref={answerRef}>
                {content
                  ? <AiMessage content={content} streaming={streaming} />
                  : answer.error ? null : <p className="m-0 text-muted-foreground">{t('desktopApp.quick.thinking')}</p>}
              </div>
              {folded && <div aria-hidden="true" className="pointer-events-none absolute inset-x-0 bottom-0 h-14 bg-gradient-to-b from-transparent to-popover" />}
            </div>
            {answer.error && <p role="alert" className="m-0 text-[13px] text-danger">{answer.error}</p>}
            {folded && convId && (
              <UiButton size="sm" iconRight="external-link" className="self-start" onClick={() => openInApp()}>{t('desktopApp.quick.continueInApp')}</UiButton>
            )}
          </div>
        )}

        {/* 바닥 줄 */}
        <div className="flex items-center gap-3 border-t border-border px-4 py-2.5 text-xs text-muted-foreground">
          <span className="inline-flex items-center gap-1.5">
            <UiIcon name="sparkles" size={14} />
            {t('desktopApp.quick.aiGenerated')}{model && <> · <span className="font-mono">{model}</span></>}
          </span>
          <span className="flex-1" />
          <span><UiKeycap>Enter</UiKeycap> {t('desktopApp.quick.send')}</span>
          <span><UiKeycap>{bridge.platform === 'darwin' ? 'Cmd' : 'Ctrl'}</UiKeycap>+<UiKeycap>Enter</UiKeycap> {t('desktopApp.quick.openInApp')}</span>
          <span><UiKeycap>Esc</UiKeycap> {t('desktopApp.quick.close')}</span>
        </div>
      </div>
    </div>
  )
}
