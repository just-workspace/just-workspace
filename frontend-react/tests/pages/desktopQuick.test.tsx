// 데스크톱 퀵런처(/desktop/quick)·설정 › 데스크톱 앱(/settings/desktop) — window.jwDesktop·$fetch·스트림은 가짜.
import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, waitFor, fireEvent, act } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'

const api = vi.hoisted(() => ({
  calls: [] as { url: string; opts?: any }[],
  conversations: [] as any[],
  statusFails: 0,
  vision: true,
}))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string, opts?: any) => {
    api.calls.push({ url, opts })
    const method = opts?.method || 'GET'
    if (url === '/api/ai/status') {
      if (api.statusFails > 0) { api.statusFails--; throw new TypeError('Failed to fetch') }
      return { configured: true, model: 'quick-model', vision: api.vision }
    }
    if (url === '/api/ai/conversations' && method === 'GET') return { conversations: api.conversations, temporary: [] }
    if (url === '/api/ai/conversations' && method === 'POST') return { id: 'qc1', title: '새 대화' }
    return {}
  }
  const $fetch = Object.assign(fake, { raw: fake, native: fetch, create: () => fake })
  return { ...real, $fetch }
})

const uploads = vi.hoisted(() => [] as File[])
vi.mock('~/utils/aiUpload', () => ({
  aiUploadAttachment: vi.fn(async (file: File) => {
    uploads.push(file)
    return { id: `att${uploads.length}`, name: file.name, size: file.size, kind: 'image', status: 'ready' }
  }),
}))

const { default: QuickPage } = await import('~/pages/desktop/quick')
const { default: DesktopSettingsPage } = await import('~/pages/settings/desktop')
const { resetAiStreams } = await import('~/composables/useAiStreams')

function sseResponse(chunks: string[]) {
  const enc = new TextEncoder()
  let i = 0
  const body = new ReadableStream<Uint8Array>({
    pull(ctl) {
      if (i < chunks.length) ctl.enqueue(enc.encode(chunks[i++]))
      else ctl.close()
    },
  })
  return new Response(body, { status: 200, headers: { 'Content-Type': 'text/event-stream' } })
}
const ev = (name: string, data: unknown) => `event: ${name}\ndata: ${JSON.stringify(data)}\n\n`

function renderAt(el: React.ReactElement, path: string) {
  const router = createMemoryRouter([{ path: '*', element: el }], { initialEntries: [path] })
  return render(<RouterProvider router={router} />)
}

function prefsView(over: Partial<any> = {}) {
  return {
    platform: 'win32',
    shortcuts: [
      { action: 'launcher', accelerator: 'CommandOrControl+Shift+Space', status: 'ok' },
      { action: 'capture', accelerator: null, status: 'off' },
      { action: 'recent', accelerator: 'Ctrl+Shift+V', status: 'conflict' },
    ],
    captureMode: 'region',
    longTaskNotify: true,
    screenPermission: 'granted',
    ...over,
  }
}

function fakeBridge() {
  let show: ((p: any) => void) | null = null
  const b = {
    apiVersion: 1,
    platform: 'win32',
    isLauncher: true,
    getPrefs: vi.fn(async () => prefsView()),
    setShortcut: vi.fn(async (_a: string, acc: string | null) => ({ ok: true, prefs: prefsView({ shortcuts: [
      { action: 'launcher', accelerator: acc, status: acc ? 'ok' : 'off' },
      { action: 'capture', accelerator: null, status: 'off' },
      { action: 'recent', accelerator: 'Ctrl+Shift+V', status: 'conflict' },
    ] }) })),
    setPrefs: vi.fn(async (p: any) => prefsView(p)),
    suspendShortcuts: vi.fn(async () => prefsView()),
    capture: vi.fn(async () => ({ ok: true, mode: 'region', width: 820, height: 460, png: new Uint8Array([137, 80, 78, 71]), name: 'capture-1.png' })),
    openScreenPermission: vi.fn(async () => {}),
    closeLauncher: vi.fn(),
    retry: vi.fn(),
    resizeLauncher: vi.fn(),
    openInApp: vi.fn(),
    onLauncherShow: vi.fn((fn: any) => { show = fn; return () => { show = null } }),
  }
  return { b, show: (p: any) => show?.(p) }
}

beforeEach(() => {
  api.calls = []
  api.conversations = [{ id: 'r1', title: 'VPN 장애 보고서 초안' }, { id: 'r2', title: '정기점검 회의 일정' }, { id: 'r3', title: '셋째' }]
  api.statusFails = 0
  api.vision = true
  uploads.length = 0
  resetAiStreams()
})
afterEach(() => {
  delete (window as any).jwDesktop
  vi.unstubAllGlobals()
})

describe('퀵런처 /desktop/quick', () => {
  it('브라우저(다리 없음)면 안내만', async () => {
    renderAt(<QuickPage />, '/desktop/quick')
    expect(await screen.findByText('데스크톱 앱에서만 사용하는 화면입니다.')).toBeTruthy()
  })

  it('처음 열면 최근 대화 두 개, 누르면 앱에서 그 대화', async () => {
    const { b } = fakeBridge()
    ;(window as any).jwDesktop = b
    renderAt(<QuickPage />, '/desktop/quick')
    const first = await screen.findByRole('button', { name: 'VPN 장애 보고서 초안' })
    expect(screen.getByText('정기점검 회의 일정')).toBeTruthy()
    expect(screen.queryByText('셋째')).toBeNull()
    fireEvent.click(first)
    expect(b.openInApp).toHaveBeenCalledWith('/ai?c=r1')
    // 바닥 줄 — AI 생성 · 모델
    expect(await screen.findByText('quick-model')).toBeTruthy()
    expect(b.resizeLauncher).toHaveBeenCalled()
  })

  it('캡처는 보내기 전까지 올리지 않고, Enter 로 보낼 때 첨부·답 길이와 함께 보낸다 · 6줄 넘으면 접기', async () => {
    const { b } = fakeBridge()
    ;(window as any).jwDesktop = b
    const long = Array.from({ length: 9 }, (_, i) => `${i + 1}. 단계`).join('\n')
    const fetchMock = vi.fn(async () => sseResponse([
      ev('meta', { message_id: 'a1', model: 'quick-model', parent_id: 'q1' }),
      ev('token', { text: long }),
      ev('done', { message_id: 'a1', status: 'complete' }),
    ]))
    vi.stubGlobal('fetch', fetchMock)
    renderAt(<QuickPage />, '/desktop/quick')
    fireEvent.click(await screen.findByRole('button', { name: '화면 캡처 첨부' }))
    expect(await screen.findByText('820×460')).toBeTruthy()
    expect(screen.getByText('영역 캡처')).toBeTruthy()
    expect(uploads.length).toBe(0)
    expect(screen.getByText('보내기 전에는 서버로 전송하지 않습니다.')).toBeTruthy()

    fireEvent.click(screen.getByRole('radio', { name: '긴 답' }))
    const input = screen.getByLabelText('AI에게 물어보기')
    fireEvent.change(input, { target: { value: '이 오류 뭐야? 어떻게 고쳐' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(fetchMock).toHaveBeenCalled())
    expect(uploads.length).toBe(1)
    expect(uploads[0].type).toBe('image/png')
    const [url, init] = fetchMock.mock.calls[0] as unknown as [string, RequestInit]
    expect(url).toBe('/api/ai/conversations/qc1/chat')
    expect(JSON.parse(String(init.body))).toEqual({ content: '이 오류 뭐야? 어떻게 고쳐', answer_length: 'long', attachment_ids: ['att1'] })
    const more = await screen.findByRole('button', { name: /앱에서 계속 보기/ })
    fireEvent.click(more)
    expect(b.openInApp).toHaveBeenCalledWith('/ai?c=qc1')
  })

  it('서버에 못 닿으면 보내지 않고 "질문은 보내지 않았습니다" + 다시 연결', async () => {
    const { b } = fakeBridge()
    ;(window as any).jwDesktop = b
    const fetchMock = vi.fn()
    vi.stubGlobal('fetch', fetchMock)
    renderAt(<QuickPage />, '/desktop/quick')
    await screen.findByText('quick-model')
    api.statusFails = 1
    const input = screen.getByLabelText('AI에게 물어보기')
    fireEvent.change(input, { target: { value: '질문' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(await screen.findByText('워크스페이스 서버에 연결할 수 없습니다. 질문은 보내지 않았습니다.')).toBeTruthy()
    expect(fetchMock).not.toHaveBeenCalled()
    expect(api.calls.some(c => c.url === '/api/ai/conversations' && c.opts?.method === 'POST')).toBe(false)
    expect((input as HTMLInputElement).value).toBe('질문')
    fireEvent.click(screen.getByRole('button', { name: '다시 연결' }))
    await waitFor(() => expect(screen.queryByText('워크스페이스 서버에 연결할 수 없습니다. 질문은 보내지 않았습니다.')).toBeNull())
  })

  it('Esc 는 비우고 닫는다 · Ctrl+Enter(빈 입력)는 앱에서 AI 화면 · 캡처 단축키로 뜨면 그 이미지를 붙인다', async () => {
    const { b, show } = fakeBridge()
    ;(window as any).jwDesktop = b
    renderAt(<QuickPage />, '/desktop/quick')
    await screen.findByText('quick-model')
    const input = screen.getByLabelText('AI에게 물어보기')
    fireEvent.keyDown(input, { key: 'Enter', ctrlKey: true })
    expect(b.openInApp).toHaveBeenCalledWith('/ai')
    act(() => show({ reason: 'capture', capture: { ok: true, mode: 'window', width: 1280, height: 800, png: new Uint8Array([1]), name: 'c.png' } }))
    expect(await screen.findByText('창 캡처')).toBeTruthy()
    fireEvent.change(input, { target: { value: '메모' } })
    fireEvent.keyDown(input, { key: 'Escape' })
    expect(b.closeLauncher).toHaveBeenCalled()
    expect((input as HTMLInputElement).value).toBe('')
    expect(screen.queryByText('창 캡처')).toBeNull()
    // 권한 거부
    act(() => show({ reason: 'capture', capture: { ok: false, reason: 'denied' } }))
    expect(await screen.findByText('화면 기록 권한이 없어 캡처하지 못했습니다.')).toBeTruthy()
  })

  it('이미지를 못 읽는 모델이면 캡처를 보내지 않는다', async () => {
    const { b } = fakeBridge()
    ;(window as any).jwDesktop = b
    api.vision = false
    vi.stubGlobal('fetch', vi.fn())
    renderAt(<QuickPage />, '/desktop/quick')
    fireEvent.click(await screen.findByRole('button', { name: '화면 캡처 첨부' }))
    await screen.findByText('820×460')
    const input = screen.getByLabelText('AI에게 물어보기')
    fireEvent.change(input, { target: { value: '봐 줘' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(await screen.findByText('이 모델은 이미지를 처리할 수 없습니다.')).toBeTruthy()
    expect(uploads.length).toBe(0)
  })
})

describe('설정 › 데스크톱 앱 /settings/desktop', () => {
  it('앱 밖이면 안내', async () => {
    renderAt(<DesktopSettingsPage />, '/settings/desktop')
    expect(await screen.findByText('단축키·캡처·알림은 데스크톱 앱에서 이 화면을 열어 설정합니다.')).toBeTruthy()
  })

  it('목록·충돌 표시·바꾸기(키 받기 → 저장)·Esc 취소·캡처 방식·긴 작업 스위치', async () => {
    const { b } = fakeBridge()
    ;(window as any).jwDesktop = b
    renderAt(<DesktopSettingsPage />, '/settings/desktop')
    expect(await screen.findByText('퀵런처 열기')).toBeTruthy()
    expect(screen.getByText('다른 앱에서 이 단축키를 사용하고 있습니다. 변경을 눌러 다른 조합을 지정하십시오.')).toBeTruthy()
    expect(screen.getByText('사용 안 함')).toBeTruthy()
    expect(screen.getAllByText('Space').length).toBe(1)

    const change = screen.getAllByRole('button', { name: '변경' })
    fireEvent.click(change[0])
    await waitFor(() => expect(b.suspendShortcuts).toHaveBeenCalledWith(true))
    expect(screen.getByText('새 단축키를 누르십시오…')).toBeTruthy()
    // 수식 키만 — 대기 표시
    fireEvent.keyDown(window, { key: 'Control', code: 'ControlLeft', ctrlKey: true })
    expect(screen.getByText('Ctrl + …')).toBeTruthy()
    // Shift 만으로는 안 된다
    fireEvent.keyDown(window, { key: 'A', code: 'KeyA', shiftKey: true })
    expect(screen.getByText('Ctrl·Alt 등의 보조 키와 함께 누르십시오.')).toBeTruthy()
    fireEvent.keyDown(window, { key: 'j', code: 'KeyJ', ctrlKey: true, altKey: true })
    await waitFor(() => expect(b.setShortcut).toHaveBeenCalledWith('launcher', 'Ctrl+Alt+J'))
    expect(await screen.findByText('J')).toBeTruthy()

    // Esc 는 취소(저장 안 함)
    fireEvent.click(screen.getAllByRole('button', { name: '변경' })[1])
    await screen.findByText('새 단축키를 누르십시오…')
    fireEvent.keyDown(window, { key: 'Escape', code: 'Escape' })
    await waitFor(() => expect(b.suspendShortcuts).toHaveBeenLastCalledWith(false))
    expect(b.setShortcut).toHaveBeenCalledTimes(1)

    fireEvent.click(screen.getByRole('radio', { name: '창' }))
    await waitFor(() => expect(b.setPrefs).toHaveBeenCalledWith({ captureMode: 'window' }))
    fireEvent.click(screen.getByRole('switch', { name: /긴 작업이 끝나면 데스크톱 알림/ }))
    await waitFor(() => expect(b.setPrefs).toHaveBeenCalledWith({ longTaskNotify: false }))
  })

  it('이 서버에서 AI 를 사용할 수 없으면 단축키를 적용하지 않았음을 표시한다', async () => {
    const { b } = fakeBridge()
    b.getPrefs.mockResolvedValue(prefsView({ available: false }))
    ;(window as any).jwDesktop = b
    renderAt(<DesktopSettingsPage />, '/settings/desktop')
    expect(await screen.findByText(/AI 를 사용할 수 없어 퀵런처 단축키를 적용하지 않았습니다/)).toBeTruthy()
  })
})
