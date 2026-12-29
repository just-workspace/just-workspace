// 설정 › 데스크톱 앱 — 데스크톱 앱 안에서만 보인다(내비 desktopOnly). 값은 이 기기에만 저장된다
// (앱 사용자 데이터 폴더, apps/desktop/src/main/quick/prefs.ts) — 서버에 올리지 않는다.
//  ① 단축키 목록: 퀵런처 열기 · 캡처해서 물어보기 · 최근 대화 열기 — [바꾸기]를 누르면 키 받기(Esc 취소 · Backspace 지우기).
//     받는 동안 앱이 전역 단축키를 해제해 유지한다(OS 가 먼저 가져가지 않게). 등록에 실패하면 "다른 앱이 이 단축키를 사용하고 있습니다".
//  ② 캡처 기본 방식(화면 전체 / 창 / 영역) · ③ 긴 작업이 종료되면 데스크톱 알림(30초 넘은 작업만).
import { useEffect, useRef, useState } from 'react'
import { useI18n } from '~/i18n'
import { useHead } from '~/lib/head'
import { useSiteConfig } from '~/composables/useSiteConfig'
import { getDesktopBridge, type DesktopCaptureMode, type DesktopPrefsView, type DesktopShortcutAction } from '~/lib/desktopBridge'
import { acceleratorKeys, captureAccelerator } from '~/utils/accelerator'
import { UiCard } from '~/components/ui/Card'
import { UiCardHeader } from '~/components/ui/CardHeader'
import { UiCardTitle } from '~/components/ui/CardTitle'
import { UiKeycap } from '~/components/ui/Keycap'
import { UiButton } from '~/components/ui/Button'
import { UiSegment } from '~/components/ui/Segment'
import { UiSwitch } from '~/components/ui/Switch'
import { SettingsHeader } from '~/components/settings/SettingsHeader'
import { SettingsSavedMark } from '~/components/settings/SettingsSavedMark'
import { isDesktopShellNow } from '~/composables/useDesktopShell'

type RowNote = { kind: 'error'; text: string } | null

export default function SettingsDesktopPage() {
  const { t } = useI18n()
  const { appName } = useSiteConfig()
  useHead({ title: `${t('desktopApp.settings.title')} | ${appName}` })
  const bridge = getDesktopBridge()
  const [prefs, setPrefs] = useState<DesktopPrefsView | null>(null)
  const [loadFailed, setLoadFailed] = useState(false)
  const [editing, setEditing] = useState<DesktopShortcutAction | null>(null)
  const [partial, setPartial] = useState<string[]>([])
  const [notes, setNotes] = useState<Partial<Record<DesktopShortcutAction, RowNote>>>({})
  const [saved, setSaved] = useState(false)
  const savedTimer = useRef<ReturnType<typeof setTimeout> | null>(null)

  function flash() {
    setSaved(true)
    if (savedTimer.current) clearTimeout(savedTimer.current)
    savedTimer.current = setTimeout(() => setSaved(false), 2000)
  }

  useEffect(() => {
    if (!bridge) return
    bridge.getPrefs().then((p) => { if (p) setPrefs(p); else setLoadFailed(true) }).catch(() => setLoadFailed(true))
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [])

  // 화면을 떠나면 받던 중이라도 단축키를 되돌린다
  useEffect(() => () => { if (bridge) void bridge.suspendShortcuts(false) }, [bridge])

  async function startEdit(a: DesktopShortcutAction) {
    if (!bridge) return
    setEditing(a)
    setPartial([])
    setNotes(n => ({ ...n, [a]: null }))
    const p = await bridge.suspendShortcuts(true)
    if (p) setPrefs(p)
  }

  async function cancelEdit() {
    setEditing(null)
    setPartial([])
    const p = await bridge?.suspendShortcuts(false)
    if (p) setPrefs(p)
  }

  async function commit(a: DesktopShortcutAction, acc: string | null) {
    if (!bridge) return
    const r = await bridge.setShortcut(a, acc)
    setEditing(null)
    setPartial([])
    if (!r) return
    setPrefs(r.prefs)
    if (!r.ok) {
      setNotes(n => ({ ...n, [a]: { kind: 'error', text: t(r.error === 'duplicate' ? 'desktopApp.settings.duplicate' : 'desktopApp.settings.invalid') } }))
      await bridge.suspendShortcuts(false)
      return
    }
    flash()
  }

  // 키 받기 — 이 화면 어디서 눌러도
  useEffect(() => {
    if (!editing || !prefs) return
    const platform = prefs.platform
    const onDown = (e: KeyboardEvent) => {
      e.preventDefault()
      e.stopPropagation()
      const r = captureAccelerator(e, platform)
      if (r.state === 'partial') { setPartial(acceleratorKeys(r.mods.join('+'), platform)); setNotes(n => ({ ...n, [editing]: null })) }
      else if (r.state === 'cancel') void cancelEdit()
      else if (r.state === 'clear') void commit(editing, null)
      else if (r.state === 'done') void commit(editing, r.accelerator)
      else setNotes(n => ({ ...n, [editing]: { kind: 'error', text: t(r.reason === 'needs-modifier' ? 'desktopApp.settings.needsModifier' : 'desktopApp.settings.unsupportedKey') } }))
    }
    const onUp = (e: KeyboardEvent) => {
      if (!e.ctrlKey && !e.altKey && !e.shiftKey && !e.metaKey) setPartial([])
    }
    window.addEventListener('keydown', onDown, true)
    window.addEventListener('keyup', onUp, true)
    return () => { window.removeEventListener('keydown', onDown, true); window.removeEventListener('keyup', onUp, true) }
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [editing, prefs?.platform])

  async function patch(p: { captureMode?: DesktopCaptureMode; longTaskNotify?: boolean }) {
    const next = await bridge?.setPrefs(p)
    if (next) { setPrefs(next); flash() }
  }

  const header = <SettingsHeader title={t('desktopApp.settings.title')} subtitle={t('desktopApp.settings.subtitle')} />

  if (!bridge || loadFailed) {
    return (
      <>
        {header}
        <UiCard className="p-5 text-sm text-muted-foreground">
          {!isDesktopShellNow() ? t('desktopApp.settings.notInApp') : loadFailed ? t('desktopApp.settings.loadFailed') : t('desktopApp.settings.updateApp')}
        </UiCard>
      </>
    )
  }
  if (!prefs) return header

  const modes = [
    { value: 'screen', label: t('desktopApp.settings.modes.screen') },
    { value: 'window', label: t('desktopApp.settings.modes.window') },
    { value: 'region', label: t('desktopApp.settings.modes.region') },
  ]

  return (
    <>
      {header}
      <UiCard className="overflow-hidden p-0">
        <UiCardHeader className="border-b border-border">
          <div className="flex items-center gap-3">
            <UiCardTitle className="flex-1">{t('desktopApp.settings.shortcutsTitle')}</UiCardTitle>
            {saved && <SettingsSavedMark />}
          </div>
        </UiCardHeader>
        {prefs.available === false && (
          <p className="m-0 border-b border-border px-5 py-3 text-[12.5px] text-muted-foreground">{t('desktopApp.settings.aiUnavailable')}</p>
        )}
        <ul className="m-0 list-none p-0">
          {prefs.shortcuts.map((s) => {
            const on = editing === s.action
            const note = notes[s.action]
            const conflict = s.status === 'conflict'
            const keys = acceleratorKeys(s.accelerator, prefs.platform)
            return (
              <li key={s.action} data-action={s.action} className={`flex flex-wrap items-center gap-3 border-b border-border px-5 py-3.5 ${on ? 'bg-primary/[0.06]' : ''}`}>
                <span className="flex min-w-[260px] flex-1 flex-col">
                  <span className="text-sm">{t(`desktopApp.settings.action.${s.action}.title`)}</span>
                  {on && note ? (
                    <span role="alert" className="text-[12.5px] text-danger">{note.text} <span className="text-muted-foreground">{t('desktopApp.settings.escCancel')}</span></span>
                  ) : on ? (
                    <span className="text-[12.5px] text-primary">{t('desktopApp.settings.pressKeys')} <span className="text-muted-foreground">{t('desktopApp.settings.escCancel')}</span></span>
                  ) : note ? (
                    <span role="alert" className="text-[12.5px] text-danger">{note.text}</span>
                  ) : conflict ? (
                    <span role="alert" className="text-[12.5px] text-danger">{t('desktopApp.settings.conflict')}</span>
                  ) : (
                    <span className="text-[12.5px] text-muted-foreground">{t(`desktopApp.settings.action.${s.action}.desc`)}</span>
                  )}
                </span>
                {on ? (
                  <span className="inline-flex h-7 items-center rounded-[6px] border border-dashed border-primary px-2.5 font-mono text-xs text-primary">
                    {partial.length ? `${partial.join(' + ')} + …` : '…'}
                  </span>
                ) : keys.length ? (
                  <span className="inline-flex gap-1">{keys.map((k, i) => <UiKeycap key={i}>{k}</UiKeycap>)}</span>
                ) : (
                  <span className="text-xs text-muted-foreground">{t('desktopApp.settings.none')}</span>
                )}
                {on
                  ? <UiButton variant="ghost" size="xs" onClick={() => void cancelEdit()}>{t('desktopApp.settings.cancel')}</UiButton>
                  : <UiButton variant="outline" size="xs" disabled={!!editing} onClick={() => void startEdit(s.action)}>{t('desktopApp.settings.change')}</UiButton>}
              </li>
            )
          })}
          <li className="flex flex-wrap items-center gap-4 border-b border-border px-5 py-3.5">
            <span className="min-w-[260px] flex-1 text-sm">{t('desktopApp.settings.captureMode')}</span>
            <UiSegment ariaLabel={t('desktopApp.settings.captureMode')} items={modes} modelValue={prefs.captureMode} size="sm"
              onUpdateModelValue={v => void patch({ captureMode: v as DesktopCaptureMode })} />
          </li>
          {prefs.screenPermission === 'denied' && (
            <li className="flex flex-wrap items-center gap-3 border-b border-border px-5 py-3 text-[12.5px] text-danger">
              <span className="flex-1">{t('desktopApp.settings.permissionDenied')}</span>
              <UiButton variant="outline" size="xs" onClick={() => void bridge.openScreenPermission()}>{t('desktopApp.settings.openPermission')}</UiButton>
            </li>
          )}
          <li className="px-5 py-4">
            <UiSwitch
              label={t('desktopApp.settings.longTask')}
              description={t('desktopApp.settings.longTaskDesc')}
              modelValue={prefs.longTaskNotify}
              onUpdateModelValue={v => void patch({ longTaskNotify: v })}
            />
          </li>
        </ul>
      </UiCard>
    </>
  )
}
