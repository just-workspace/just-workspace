// 위키 공동 편집 — 연결이 끊긴 동안 입력한 내용은 재접속 시 본인 상태 전체를 1회 전송해야 상대에게 전달된다.
// (기존에는 재접속 시 상대 상태만 요청하여, 끊긴 동안의 본인 편집이 전달되지 않고 이후 편집도 상대 측에서 보류되었다)
import { afterEach, describe, it, expect, vi, beforeEach } from 'vitest'
import { render, act } from '@testing-library/react'
import { createRef } from 'react'
import * as Y from 'yjs'

const api = vi.hoisted(() => ({ calls: [] as string[], status: 0 }))

vi.mock('~/lib/api', async (orig) => {
  const real = await orig<typeof import('~/lib/api')>()
  const fake = async (url: string) => {
    api.calls.push(url)
    if (api.status) throw Object.assign(new Error('x'), { statusCode: api.status })
    return {}
  }
  const $fetch = Object.assign(fake, { raw: fake, native: fetch, create: () => fake })
  return { ...real, $fetch }
})

const { WikiCollabEditor, SYNC_WAIT_MS } = await import('~/components/wiki/WikiCollabEditor')
type Handle = import('~/components/wiki/WikiCollabEditor').WikiCollabEditorHandle
const { authStore } = await import('~/composables/useAuth')

const MSG_UPDATE = 0
const MSG_SYNC_REQUEST = 1

/** 전송한 프레임을 수집하는 소켓 — drop() 으로 서버 측 연결 종료를 모의한다(편집기가 3초 뒤 재접속) */
class RecSocket {
  static all: RecSocket[] = []
  static OPEN = 1
  readyState = 0
  binaryType = ''
  sent: Uint8Array[] = []
  onopen: null | (() => void) = null
  onclose: null | ((ev?: { code: number }) => void) = null
  static reject = false
  onmessage: null | ((ev: { data: ArrayBuffer }) => void) = null
  private listeners: Record<string, Array<() => void>> = {}
  constructor(public url: string) {
    RecSocket.all.push(this)
    setTimeout(() => {
      if (RecSocket.reject) { this.drop(1006); return }
      if (this.readyState === 0) { this.readyState = 1; this.onopen?.() }
    }, 0)
  }
  addEventListener(type: string, fn: () => void) { (this.listeners[type] ||= []).push(fn) }
  send(data: Uint8Array) { this.sent.push(data.slice()) }
  drop(code?: number) {
    this.readyState = 3
    for (const fn of this.listeners.close || []) fn()
    this.onclose?.(code ? { code } : undefined)
  }
  close() {
    this.readyState = 3
    for (const fn of this.listeners.close || []) fn()
    this.onclose = null
  }
}

const wait = async (ms: number) => { await act(async () => { await new Promise(r => setTimeout(r, ms)) }) }

beforeEach(() => {
  RecSocket.all = []
  RecSocket.reject = false
  api.calls = []; api.status = 0
  vi.stubGlobal('WebSocket', RecSocket)
  authStore.setState({ user: { id: 'u1', username: 'kim', display_name: '김서연' } as any })
})

describe('WikiCollabEditor 재접속', () => {
  it('끊긴 사이의 편집을 재접속 때 MSG_UPDATE(전체 상태)로 보낸다 — 빈 문서에 적용하면 그 글이 들어 있다', async () => {
    const ref = createRef<Handle>()
    render(<WikiCollabEditor ref={ref} pageId="p1" initialContent="<p>저장본</p>" readonly={false} />)
    await wait(SYNC_WAIT_MS + 100)   // 단독 → 저장본으로 시드, 편집 가능
    const first = RecSocket.all[0]
    expect(first.sent.some(f => f[0] === MSG_SYNC_REQUEST)).toBe(true)
    // 첫 접속(본문 준비 전)에는 전송할 상태 없음
    expect(first.sent.some(f => f[0] === MSG_UPDATE)).toBe(false)

    // 서버가 연결 종료 → 끊긴 동안 입력
    await act(async () => { first.drop() })
    await act(async () => { ref.current!.editor!.commands.insertContent('끊긴 사이 입력') })
    expect(first.sent.some(f => f[0] === MSG_UPDATE)).toBe(false)   // 닫힌 소켓으로는 전송되지 않음

    await wait(3200)   // 3초 뒤 재접속
    const second = RecSocket.all[1]
    expect(second).toBeTruthy()
    expect(second.sent[0][0]).toBe(MSG_SYNC_REQUEST)
    const full = second.sent.find(f => f[0] === MSG_UPDATE)
    expect(full).toBeTruthy()

    // 상대(빈 문서)가 해당 프레임 하나만 수신해도 저장본 + 끊긴 동안의 입력이 전부 반영된다. 2회 수신해도 결과 동일(멱등)
    const peer = new Y.Doc()
    Y.applyUpdate(peer, full!.subarray(1))
    const once = peer.getXmlFragment('default').toString()
    expect(once).toContain('저장본')
    expect(once).toContain('끊긴 사이 입력')
    Y.applyUpdate(peer, full!.subarray(1))
    expect(peer.getXmlFragment('default').toString()).toBe(once)
  }, 15_000)
})

describe('WikiCollabEditor — 세션이 폐기된 뒤의 재접속(감사 #45)', () => {
  const mount = async () => {
    vi.useFakeTimers()
    render(<WikiCollabEditor pageId="p1" initialContent="<p>저장본</p>" readonly={false} />)
    await act(async () => { await vi.advanceTimersByTimeAsync(10) })
  }
  const pass = async (ms: number) => { await act(async () => { await vi.advanceTimersByTimeAsync(ms) }) }
  afterEach(() => { vi.useRealTimers() })

  it('4001 로 종료되고 세션이 없으면 재접속하지 않는다', async () => {
    await mount()
    api.status = 401
    await act(async () => { RecSocket.all[0].drop(4001) })
    await pass(60_000)
    expect(RecSocket.all.length).toBe(1)
    expect(api.calls).toEqual(['/api/auth/me'])
  })

  it('세션이 유효해도 4001 이 반복되면 두 번까지만 재접속한다', async () => {
    await mount()
    for (let i = 0; i < 3; i++) {
      await act(async () => { RecSocket.all[RecSocket.all.length - 1].drop(4001) })
      await pass(6000)
    }
    await pass(60_000)
    expect(RecSocket.all.length).toBe(3)
  })

  it('접속 자체가 거부되면(닫힘 코드 1006) 세션을 확인하여 만료이면 중지한다', async () => {
    await mount()
    api.status = 401
    RecSocket.reject = true
    await act(async () => { RecSocket.all[0].drop(1006) })
    await pass(120_000)
    expect(RecSocket.all.length).toBe(3)          // 최초 + 거부 2회
    expect(api.calls).toEqual(['/api/auth/me'])
  })

  it('서버 재시작으로 확인할 수 없으면 간격을 늘려 계속 시도하고, 복구되면 연결한다', async () => {
    await mount()
    api.status = 502
    RecSocket.reject = true
    await act(async () => { RecSocket.all[0].drop(1006) })
    await pass(120_000)
    const tried = RecSocket.all.length
    expect(tried).toBeGreaterThan(3)
    expect(tried).toBeLessThan(10)
    api.status = 0
    RecSocket.reject = false
    await pass(40_000)
    expect(RecSocket.all[RecSocket.all.length - 1].readyState).toBe(1)
  })
})
