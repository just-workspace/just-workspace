// 단축키 입력 변환·표시, 퀵런처 접기·캡처 파일·연결 끊김 판정, 셸 이동 명령(/ai?c=)
import { describe, it, expect, vi } from 'vitest'
import { acceleratorKeys, captureAccelerator, codeToKey } from '~/utils/accelerator'
import { captureToFile, isUnreachable, shouldFold } from '~/utils/quickLauncher'
import { aiConversationFromPath, getDesktopBridge, routeShellPath } from '~/lib/desktopBridge'

const key = (over: Partial<Parameters<typeof captureAccelerator>[0]>) => ({
  key: '', code: '', ctrlKey: false, altKey: false, shiftKey: false, metaKey: false, ...over,
})

describe('captureAccelerator', () => {
  it('수식 키만 누르면 대기, 일반 키까지 누르면 완성', () => {
    expect(captureAccelerator(key({ key: 'Control', code: 'ControlLeft', ctrlKey: true }), 'win32')).toEqual({ state: 'partial', mods: ['Ctrl'] })
    expect(captureAccelerator(key({ key: ' ', code: 'Space', ctrlKey: true, shiftKey: true }), 'win32')).toEqual({ state: 'done', accelerator: 'Ctrl+Shift+Space' })
    // 한글 입력 중이어도 물리 키로
    expect(captureAccelerator(key({ key: 'ㅓ', code: 'KeyJ', ctrlKey: true, altKey: true }), 'win32')).toEqual({ state: 'done', accelerator: 'Ctrl+Alt+J' })
    expect(captureAccelerator(key({ key: 'k', code: 'KeyK', metaKey: true }), 'darwin')).toEqual({ state: 'done', accelerator: 'Command+K' })
    expect(captureAccelerator(key({ key: 'k', code: 'KeyK', metaKey: true }), 'win32')).toEqual({ state: 'done', accelerator: 'Super+K' })
  })
  it('Esc 취소 · Backspace 지우기 · 수식 키 없음·지원 안 하는 키는 거부', () => {
    expect(captureAccelerator(key({ key: 'Escape', code: 'Escape' }), 'win32')).toEqual({ state: 'cancel' })
    expect(captureAccelerator(key({ key: 'Backspace', code: 'Backspace' }), 'win32')).toEqual({ state: 'clear' })
    expect(captureAccelerator(key({ key: 'A', code: 'KeyA', shiftKey: true }), 'win32')).toEqual({ state: 'invalid', reason: 'needs-modifier' })
    expect(captureAccelerator(key({ key: 'F5', code: 'F5' }), 'win32')).toEqual({ state: 'invalid', reason: 'needs-modifier' })
    expect(captureAccelerator(key({ key: 'Unidentified', code: 'IntlRo', ctrlKey: true }), 'win32')).toEqual({ state: 'invalid', reason: 'unsupported-key' })
  })
  it('codeToKey', () => {
    expect(codeToKey('Digit7')).toBe('7')
    expect(codeToKey('Numpad3')).toBe('3')
    expect(codeToKey('F24')).toBe('F24')
    expect(codeToKey('F25')).toBeNull()
    expect(codeToKey('ArrowUp')).toBe('Up')
    expect(codeToKey('Slash')).toBe('/')
  })
  it('acceleratorKeys — 플랫폼별 표시', () => {
    expect(acceleratorKeys('CommandOrControl+Shift+Space', 'win32')).toEqual(['Ctrl', 'Shift', 'Space'])
    expect(acceleratorKeys('CommandOrControl+Alt+Up', 'darwin')).toEqual(['Cmd', 'Option', '↑'])
    expect(acceleratorKeys('Super+K', 'win32')).toEqual(['Win', 'K'])
    expect(acceleratorKeys(null, 'win32')).toEqual([])
  })
})

describe('퀵런처 도우미', () => {
  it('shouldFold — 6줄 초과(글 줄 수 또는 그려진 높이)', () => {
    expect(shouldFold('a\nb\nc\nd\ne\nf')).toBe(false)
    expect(shouldFold('a\nb\nc\nd\ne\nf\ng')).toBe(true)
    expect(shouldFold('한 줄짜리지만 길게 감김', 170)).toBe(true)
    expect(shouldFold('짧음', 140)).toBe(false)
    expect(shouldFold('')).toBe(false)
  })
  it('captureToFile — PNG 파일, 원래 버퍼와 분리', async () => {
    const png = new Uint8Array([137, 80, 78, 71])
    const f = captureToFile({ png, name: 'capture-x.png' })
    png[0] = 0
    expect(f.name).toBe('capture-x.png')
    expect(f.type).toBe('image/png')
    expect(new Uint8Array(await f.arrayBuffer())[0]).toBe(137)
  })
  it('isUnreachable — 응답 없음·502·503·504 만', () => {
    expect(isUnreachable(new TypeError('Failed to fetch'))).toBe(true)
    expect(isUnreachable({ statusCode: 502 })).toBe(true)
    expect(isUnreachable({ statusCode: 401 })).toBe(false)
    expect(isUnreachable({ statusCode: 500 })).toBe(false)
  })
})

describe('셸 연결', () => {
  it('getDesktopBridge', () => {
    expect(getDesktopBridge({})).toBeNull()
    expect(getDesktopBridge({ jwDesktop: {} as any })).toBeNull()
    const b = { getPrefs: () => Promise.resolve(null) } as any
    expect(getDesktopBridge({ jwDesktop: b })).toBe(b)
  })
  it('aiConversationFromPath', () => {
    expect(aiConversationFromPath('/ai?c=abc')).toBe('abc')
    expect(aiConversationFromPath('/ai?x=1&c=a%20b')).toBe('a b')
    expect(aiConversationFromPath('/ai')).toBeNull()
    expect(aiConversationFromPath('/aix?c=1')).toBeNull()
    expect(aiConversationFromPath('/chat?c=1')).toBeNull()
  })
  it('routeShellPath — AI 화면이 떠 있으면 대화 열기 이벤트, 아니면 이동', () => {
    const open = vi.fn()
    const nav = vi.fn()
    routeShellPath('/ai?c=c1', { aiMounted: () => true, openConversation: open, navigate: nav })
    expect(open).toHaveBeenCalledWith('c1')
    expect(nav).not.toHaveBeenCalled()
    routeShellPath('/ai?c=c1', { aiMounted: () => false, openConversation: open, navigate: nav })
    expect(nav).toHaveBeenCalledWith('/ai?c=c1')
    routeShellPath('/files?path=my', { aiMounted: () => true, openConversation: open, navigate: nav })
    expect(nav).toHaveBeenLastCalledWith('/files?path=my')
  })
})
