// 무손실 세션 재생 그래프 — 사람별 음량·나만 음소거(피어 이득), 선택한 스피커(setSinkId·<audio> 대체 경로), 재접속 welcome 뒤 옛 피어 정리.
// 가짜 AudioContext 로 그래프만 본다(소리·장치는 실기기 확인 대상).
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { LosslessSession } from '~/lib/lossless/session'
import { LosslessVoiceTransport } from '~/lib/lossless/adapter'
import type { LosslessEvent } from '~/lib/lossless/types'

class FakeNode {
  connected: unknown[] = []
  connect(n: unknown) { this.connected.push(n); return n }
  disconnect() { this.connected = [] }
}
class FakeGain extends FakeNode { gain = { value: 1 } }
class FakeDest extends FakeNode { stream = typeof MediaStream !== 'undefined' ? new MediaStream() : ({} as MediaStream) }
const contexts: FakeCtx[] = []
class FakeCtx {
  sampleRate: number
  state = 'running'
  baseLatency = 0
  outputLatency = 0
  destination = new FakeNode()
  audioWorklet = { addModule: async () => {} }
  sinkCalls: string[] = []
  constructor(o?: { sampleRate?: number }) { this.sampleRate = o?.sampleRate ?? 48000; contexts.push(this) }
  createGain() { return new FakeGain() }
  createMediaStreamDestination() { return new FakeDest() }
  async resume() {}
  async close() {}
}
class FakeWorkletNode extends FakeNode {
  port = { postMessage: vi.fn(), onmessage: null as unknown }
}

function stub(withCtxSink: boolean) {
  contexts.length = 0
  const Ctx = withCtxSink
    ? class extends FakeCtx { async setSinkId(id: string) { this.sinkCalls.push(id) } }
    : FakeCtx
  vi.stubGlobal('AudioContext', Ctx)
  vi.stubGlobal('AudioWorkletNode', FakeWorkletNode)
}

const tr = (kind: 'websocket' | 'webtransport' = 'websocket') => ({ kind, close: vi.fn(), sendReliable: vi.fn(), sendUnreliable: vi.fn(), maxDatagram: 1200 })
type Internals = {
  onWelcome(t: unknown, m: unknown): void
  createPlayback(peer: number, fmt: unknown): { gain: FakeGain; ctx: FakeCtx }
  playbacks: Map<number, { gain: FakeGain | null; ctx: FakeCtx | null }>
}
const fmt = { codec: 'pcm_s24', sampleRate: 48000, channels: 2, bits: 24, frameMs: 10, fec: true }

/** 재생 하나를 만들고 컨텍스트가 뜰 때까지 기다린다 */
async function addPeer(s: LosslessSession, peer: number) {
  const i = s as unknown as Internals
  const pb = i.createPlayback(peer, fmt)
  i.playbacks.set(peer, pb)
  await vi.waitFor(() => expect(i.playbacks.get(peer)?.gain).toBeTruthy())
  return i.playbacks.get(peer)! as { gain: FakeGain; ctx: FakeCtx }
}

afterEach(() => { vi.unstubAllGlobals() })

describe('LosslessSession — 피어 이득', () => {
  beforeEach(() => stub(true))

  it('사람별 음량·나만 음소거가 그 피어 재생에만 걸리고, 듣기 끔과 합쳐진다', async () => {
    const s = new LosslessSession()
    s.setPeerGain(2, 1.5)               // 재생이 생기기 전에 정한 값
    const a = await addPeer(s, 2)
    const b = await addPeer(s, 3)
    expect(a.gain.gain.value).toBe(1.5)
    expect(b.gain.gain.value).toBe(1)
    s.setPeerGain(3, 0)                 // 나만 음소거
    expect(b.gain.gain.value).toBe(0)
    s.setDeafened(true)
    expect(a.gain.gain.value).toBe(0)
    s.setDeafened(false)
    expect(a.gain.gain.value).toBe(1.5)
    expect(b.gain.gain.value).toBe(0)
    s.setPeerGain(2, 9)
    expect(s.peerGain(2)).toBe(2)
    // 1 이 아닌 피어는 비트퍼펙트로 치지 않는다
    expect(s.getStats().peers[3].bitExactPlayback).toBe(false)
  })
})

describe('LosslessSession — 스피커', () => {
  it('AudioContext.setSinkId 가 있으면 컨텍스트에 장치를 건다(처음·바꿀 때·기본으로 되돌릴 때)', async () => {
    stub(true)
    const s = new LosslessSession({ sinkId: 'spk-1' })
    const pb = await addPeer(s, 2)
    expect(pb.ctx.sinkCalls).toEqual(['spk-1'])
    expect(pb.gain.connected[0]).toBe(pb.ctx.destination)
    await s.setSinkId('spk-2')
    await s.setSinkId('')
    expect(pb.ctx.sinkCalls).toEqual(['spk-1', 'spk-2', ''])
  })

  it('AudioContext.setSinkId 가 없으면 <audio> 로 돌려 장치를 건다 · 기본 장치면 원래 경로', async () => {
    stub(false)
    const elSinks: string[] = []
    const proto = HTMLMediaElement.prototype as unknown as { setSinkId?: (id: string) => Promise<void> }
    const desc = Object.getOwnPropertyDescriptor(proto, 'setSinkId')
    proto.setSinkId = async function (id: string) { elSinks.push(id) }
    const play = vi.spyOn(HTMLMediaElement.prototype, 'play').mockImplementation(async () => {})
    try {
      const s = new LosslessSession()
      const pb = await addPeer(s, 2)
      expect(pb.gain.connected[0]).toBe(pb.ctx.destination)
      await s.setSinkId('spk-9')
      expect(elSinks).toEqual(['spk-9'])
      expect(pb.gain.connected[0]).toBeInstanceOf(FakeDest)
      await s.setSinkId('')
      expect(pb.gain.connected[0]).toBe(pb.ctx.destination)
    } finally {
      play.mockRestore()
      if (desc) Object.defineProperty(proto, 'setSinkId', desc); else delete proto.setSinkId
    }
  })

  it('둘 다 없으면 기본 장치 그대로(오류 없음)', async () => {
    stub(false)
    const proto = HTMLMediaElement.prototype as unknown as Record<string, unknown>
    const desc = Object.getOwnPropertyDescriptor(proto, 'setSinkId')
    if (desc) delete proto.setSinkId
    try {
      const s = new LosslessSession()
      const pb = await addPeer(s, 2)
      await s.setSinkId('spk-1')
      expect(pb.gain.connected[0]).toBe(pb.ctx.destination)
    } finally {
      if (desc) Object.defineProperty(proto, 'setSinkId', desc)
    }
  })
})

describe('LosslessSession — 재접속 welcome', () => {
  beforeEach(() => stub(true))

  it('새 목록에 없는 피어는 재생·음량을 지우고 peer_left 를 낸다', async () => {
    const s = new LosslessSession()
    const ev: LosslessEvent[] = []
    s.on((e) => ev.push(e))
    const i = s as unknown as Internals
    i.onWelcome(tr(), { peer: 1, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }, { peer: 3, uid: 'u3', identity: 'lk-3', transport: 'websocket' }] })
    await addPeer(s, 2)
    await addPeer(s, 3)
    s.setPeerGain(3, 0)
    ev.length = 0
    i.onWelcome(tr('webtransport'), { peer: 9, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }] })
    expect([...i.playbacks.keys()]).toEqual([2])
    expect(s.peerGain(3)).toBe(1)
    expect(s.getPeers().map((p) => p.peer)).toEqual([2])
    expect(ev.filter((e) => e.type === 'peer_left').map((e) => (e as { peer: number }).peer)).toEqual([3])
    expect(ev.at(-1)?.type).toBe('connected')
  })
})

describe('LosslessVoiceTransport — 중계 피어 음량·재접속 짝', () => {
  beforeEach(() => stub(true))

  function fakeLiveKit() {
    const muted: Array<[string, boolean]> = []
    const gains: Array<[string, number]> = []
    const inner = {
      on: () => () => {},
      peers: () => [],
      setParticipantAudioMuted: (id: string, m: boolean) => { muted.push([id, m]) },
      setParticipantGain: (id: string, g: number) => { gains.push([id, g]) },
    }
    return { inner: inner as unknown as ConstructorParameters<typeof LosslessVoiceTransport>[1], muted, gains }
  }

  it('사람별 음량은 짝지은 릴레이 피어 재생에도 간다 · 재접속 뒤 빠진 사람은 LiveKit 트랙을 되살린다', async () => {
    const lk = fakeLiveKit()
    const t = new LosslessVoiceTransport({}, lk.inner)
    const s = new LosslessSession()
    t.session = s
    const onRelay = (ev: LosslessEvent) => (t as unknown as { onRelayEvent(e: LosslessEvent): void }).onRelayEvent(ev)
    t.setParticipantGain('lk-2', 0.5)
    onRelay({ type: 'connected', transport: 'websocket', peerId: 1, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }, { peer: 3, uid: 'u3', identity: 'lk-3', transport: 'websocket' }] })
    expect(s.peerGain(2)).toBe(0.5)
    expect(lk.muted).toContainEqual(['lk-3', true])
    t.setParticipantGain('lk-3', 0)
    expect(s.peerGain(3)).toBe(0)
    expect(lk.gains.at(-1)).toEqual(['lk-3', 0])
    // 스피커를 바꾸면 세션을 유지한 채 중계 재생 장치만 바꾼다
    ;(lk.inner as unknown as { setSend: () => Promise<void> }).setSend = async () => {}
    const sink = vi.spyOn(s, 'setSinkId')
    const base = { tier: 'lossless' as const, musicBitrate: 256_000, krisp: false }
    ;(t as unknown as { cfg: unknown }).cfg = { ...base, speakerDeviceId: 'spk-a' }
    await t.setSend({ ...base, speakerDeviceId: 'spk-b' } as typeof base)
    expect(sink).toHaveBeenCalledWith('spk-b')
    expect(t.session).toBe(s)
    // 재접속: 3 은 끊긴 사이 나갔다
    onRelay({ type: 'connected', transport: 'webtransport', peerId: 7, room: 'voice-c1', peers: [{ peer: 2, uid: 'u2', identity: 'lk-2', transport: 'websocket' }] })
    expect(lk.muted.at(-1)).toEqual(['lk-3', false])
  })
})
