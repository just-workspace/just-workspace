/**
 * 원격 데스크톱 화면 러너(숨김 창, 전용 파티션) — LiveKit 방에 화면을 송출하고 데이터 채널을 메인으로 전달한다.
 * scripts/build-runner.mjs 가 livekit-client 와 함께 dist/renderer/remote-runner.js 하나로 번들한다.
 * 입력 검증·주입·속도 제한은 메인(src/main/remote)이 수행한다 — 여기서는 수신한 바이트와 송신자 정체성만 전달한다.
 */
import { LocalVideoTrack, Room, RoomEvent, Track, type Participant } from 'livekit-client';

declare global {
  interface Window {
    rd: {
      runner: {
        init(): Promise<{ ws_url: string; token: string; peer: string; peerDeadline: number; maxWidth: number; maxHeight: number; fps: number; forceFallback?: boolean } | null>
        input(payload: Uint8Array, from: string): void
        state(s: 'connected' | 'closed' | 'failed' | 'peer_present' | 'peer_absent', detail?: string): void
        onSend(fn: (payload: Uint8Array<ArrayBuffer>) => void): () => void
        onSwitch(fn: (request?: { seq: number; deadline: number }) => void): () => void
        onQuality(fn: (q: QualityParams) => void): () => void
        /** 현재 송출할 모니터의 캡처 소스 id(desktopCapturer) — 구 방식 캡처 폴백용 */
        source(picked?: boolean): Promise<string | null>
        /** 화면 소스 id 전체(다른 모니터 대체용) */
        sources(): Promise<string[]>
        /** 실제로 획득한 소스(다른 모니터로 대체된 경우 메인이 입력 좌표를 보정한다) */
        used(id: string | null, seq?: number): Promise<boolean>
        onStop(fn: () => void): () => void
        frame(): Promise<{ id: string; jpeg: Uint8Array } | null>
        mode(m: 'normal' | 'fallback', detail?: string): void
      }
    }
  }
}

const TOPIC = 'rd';

/** main/remote/quality.ts QualityParams 와 동일한 형태 */
interface QualityParams {
  mode: string;
  maxBitrate: number;
  fps: number;
  degradation: RTCDegradationPreference;
  hint: string;
  scale: number;
}

/**
 * 화면 캡처 — 세 단계로 시도한다.
 *  1) getDisplayMedia(메인의 setDisplayMediaRequestHandler 가 피커 없이 지정한 모니터)
 *  2) 구 방식 getUserMedia({chromeMediaSource:'desktop'}) + 해당 모니터의 소스 id — 캡처 경로가 달라
 *     1) 이 "NotReadableError: Could not start video source" 로 실패하는 PC(서로 다른 그래픽 칩에 연결된 모니터,
 *     일부 드라이버)에서 성공한다
 *  3) 2) 를 크기·fps 제약 없이 수행 — 제약 협상 자체가 실패하는 드라이버 대비. fps 는 이후 applyConstraints 로 조정한다
 * 세 단계 모두 실패하면 각 단계 오류를 연결해 예외를 발생시킨다(서버 감사 기록 client_detail 로 전달된다).
 */
async function capture(maxWidth: number, maxHeight: number, fps: number, support: boolean) {
  const errs: string[] = [];
  const name = (e: unknown) => (e instanceof Error ? `${e.name}: ${e.message}` : String(e));
  const done = (stream: MediaStream) => {
    const t = stream.getVideoTracks()[0];
    t.contentHint = 'detail'; // 글자 선명도 우선(화면 원격은 문서·UI 가 대부분)
    return t;
  };
  try {
    const track = done(await navigator.mediaDevices.getDisplayMedia({
      video: { width: { max: maxWidth }, height: { max: maxHeight }, frameRate: { ideal: fps, max: fps } },
      audio: false,
    }));
    // 메인 처리기가 실제 선택한 소스(첫 화면으로 대체된 경우 포함)를 읽는다.
    const id = await window.rd.runner.source(true).catch(() => null);
    return { track, id };
  } catch (e) { errs.push(`gdm ${name(e)}`); }

  const id = await window.rd.runner.source().catch(() => null);
  if (id) {
    const legacy = (mandatory: Record<string, unknown>) => navigator.mediaDevices.getUserMedia({
      audio: false,
      video: { mandatory: { chromeMediaSource: 'desktop', chromeMediaSourceId: id, ...mandatory } } as unknown as MediaTrackConstraints,
    });
    try {
      const t = done(await legacy({ maxWidth, maxHeight, maxFrameRate: fps }));
      console.warn('[runner] 예전 방식 캡처로 대체', errs.join(' / '));
      return { track: t, id };
    } catch (e) { errs.push(`legacy ${name(e)}`); }
    try {
      const t = done(await legacy({}));
      console.warn('[runner] 제약 없는 캡처로 대체', errs.join(' / '));
      return { track: t, id };
    } catch (e) { errs.push(`legacy-free ${name(e)}`); }
  } else {
    errs.push('no source');
  }
  // 4) 선택한 모니터를 끝내 캡처하지 못하면 다른 모니터로 대체 — 특정 모니터(다른 그래픽 칩·HDR)만 캡처되지 않는 PC 대비
  const others = (await window.rd.runner.sources().catch(() => [] as string[])).filter(x => x !== id);
  for (const other of others) {
    try {
      const t = done(await navigator.mediaDevices.getUserMedia({
        audio: false,
        video: { mandatory: { chromeMediaSource: 'desktop', chromeMediaSourceId: other } } as unknown as MediaTrackConstraints,
      }));
      console.warn('[runner] 다른 모니터로 대체', other, errs.join(' / '));
      return { track: t, id: other };
    } catch (e) { errs.push(`other ${name(e)}`); }
  }
  throw new Error(errs.join(' / ').replace(/NotReadableError: Could not start video source/g, 'NotReadable'));
}

/** 저화질 대체 캡처 — 초당 장수와 영상 캡처 재시도 간격 */
const FALLBACK_FPS = 5;
const RETRY_NORMAL_MS = 30_000;

/**
 * 영상 캡처가 전부 실패할 때의 대체 경로 — 메인이 찍어 주는 정지 화면(desktopCapturer 미리보기)을 캔버스에 그려
 * 캔버스 스트림을 트랙으로 전송한다. 끊기지 않고 화면을 보며 조작할 수 있게 하는 것이 목적이라 화질·fps 는 낮다.
 * 사례: 전원이 꺼진 외부 모니터가 연결된 노트북 — 영상 캡처 4단계 모두 NotReadable, 미리보기는 정상.
 */
class FallbackCapture {
  private readonly canvas = document.createElement('canvas');
  private readonly ctx: CanvasRenderingContext2D;
  readonly track: MediaStreamTrack;
  private stopped = false;
  id: string | null = null;

  private constructor() {
    const ctx = this.canvas.getContext('2d', { alpha: false });
    if (!ctx) throw new Error('canvas 2d unavailable');
    this.ctx = ctx;
    this.track = this.canvas.captureStream(FALLBACK_FPS).getVideoTracks()[0];
    this.track.contentHint = 'detail';
  }

  /** 첫 장이 그려져야 성공으로 판정한다(미리보기도 비면 대체 불가) */
  static async start(): Promise<FallbackCapture> {
    const fc = new FallbackCapture();
    if (!await fc.draw()) { fc.stop(); throw new Error('fallback frame empty'); }
    void fc.loop();
    return fc;
  }

  private async draw(): Promise<boolean> {
    const f = await window.rd.runner.frame().catch(() => null);
    if (!f || this.stopped) return false;
    const bmp = await createImageBitmap(new Blob([f.jpeg as Uint8Array<ArrayBuffer>], { type: 'image/jpeg' })).catch(() => null);
    if (!bmp) return false;
    if (this.canvas.width !== bmp.width || this.canvas.height !== bmp.height) {
      this.canvas.width = bmp.width;
      this.canvas.height = bmp.height;
    }
    this.ctx.drawImage(bmp, 0, 0);
    bmp.close();
    this.id = f.id;
    return true;
  }

  private async loop(): Promise<void> {
    const gap = 1000 / FALLBACK_FPS;
    while (!this.stopped) {
      const t0 = performance.now();
      await this.draw();
      await new Promise(r => setTimeout(r, Math.max(10, gap - (performance.now() - t0))));
    }
  }

  stop(): void {
    this.stopped = true;
    this.track.stop();
  }
}

async function main() {
  const cfg = await window.rd.runner.init();
  if (!cfg) { window.rd.runner.state('failed'); return; }
  const room = new Room({ adaptiveStream: false, dynacast: false });
  let local: LocalVideoTrack | null = null;
  const support = !!cfg.peerDeadline;
  let peerTimer: ReturnType<typeof setTimeout> | undefined;
  const waitForPeer = (ms: number) => {
    clearTimeout(peerTimer);
    peerTimer = setTimeout(() => window.rd.runner.state('closed', 'peer_left'), Math.max(0, ms));
  };
  const peerPresent = () => {
    clearTimeout(peerTimer);
    window.rd.runner.state('peer_present');
  };
  if (support) {
    waitForPeer(cfg.peerDeadline - Date.now());
    room.on(RoomEvent.ParticipantConnected, p => {
      if (p.identity === cfg.peer) peerPresent();
    });
    room.on(RoomEvent.ParticipantDisconnected, p => {
      if (p.identity !== cfg.peer) return;
      window.rd.runner.state('peer_absent');
      waitForPeer(60_000);
    });
  }

  const takeScreen = async () => {
    const pending = capture(cfg.maxWidth, cfg.maxHeight, cfg.fps, support);
    if (!support) return pending;
    let timer: ReturnType<typeof setTimeout> | undefined;
    const timeout = new Promise<never>((_, reject) => {
      timer = setTimeout(() => {
        void pending.then(({ track }) => track.stop(), () => {});
        reject(new Error('capture timeout'));
      }, 30_000);
    });
    try { return await Promise.race([pending, timeout]); }
    finally { clearTimeout(timer); }
  };
  /** 현재 적용된 화질 — 모니터 변경으로 트랙을 교체한 경우에도 재적용한다 */
  let quality: QualityParams | null = null;
  /** 저화질 대체 캡처 중이면 그 객체 — 주기적으로 영상 캡처를 다시 시도해 되면 원래 화질로 돌아간다 */
  let fallback: FallbackCapture | null = null;
  let retryTimer: ReturnType<typeof setTimeout> | undefined;
  let stopped = false;
  const scheduleRetry = () => {
    clearTimeout(retryTimer);
    retryTimer = setTimeout(() => { void retryNormal(); }, RETRY_NORMAL_MS);
  };
  const retryNormal = async (): Promise<void> => {
    if (stopped || !fallback) return;
    if (switching || !local) { scheduleRetry(); return; }
    switching = true;
    try {
      const { track, id } = await capture(cfg.maxWidth, cfg.maxHeight, cfg.fps, support);
      if (stopped || !local || !fallback) { track.stop(); return; }
      await local.replaceTrack(track);
      fallback.stop();
      fallback = null;
      await window.rd.runner.used(id).catch(() => false);
      window.rd.runner.mode('normal');
      console.info('[runner] 영상 캡처 복구');
      if (quality) void applyQuality(quality);
    } catch {
      scheduleRetry();
    } finally {
      switching = false;
    }
  };

  /*
   * 연결을 끊지 않고 인코더 설정만 변경한다(RTCRtpSender.setParameters). 캡처 fps 는 트랙 제약으로 조정한다
   * (60 fps 는 캡처 단계부터 60 이어야 한다). dynacast·adaptiveStream 을 비활성화했으므로 LiveKit 이 이 값을 덮어쓰지 않는다.
   */
  async function applyQuality(q: QualityParams): Promise<void> {
    quality = q;
    const tr = local;
    if (!tr) return;
    const mt = tr.mediaStreamTrack;
    try { mt.contentHint = q.hint; } catch { /* noop */ }
    try { await mt.applyConstraints({ frameRate: { ideal: q.fps, max: q.fps } }); } catch (e) { console.warn('[runner] fps 제약 실패', String(e)); }
    const sender = tr.sender;
    if (!sender) return;
    try {
      const p = sender.getParameters();
      if (!p.encodings || p.encodings.length === 0) p.encodings = [{}];
      p.encodings[0].maxBitrate = q.maxBitrate;
      p.encodings[0].maxFramerate = q.fps;
      p.encodings[0].scaleResolutionDownBy = q.scale;
      p.degradationPreference = q.degradation;
      await sender.setParameters(p);
      console.info(`[runner] 화질 ${q.mode} ${q.maxBitrate / 1e6}Mbps ${q.fps}fps ÷${q.scale} ${q.degradation}`);
    } catch (e) {
      console.warn('[runner] 화질 적용 실패', String(e));
    }
  }
  window.rd.runner.onQuality((q) => { void applyQuality(q); });

  room.on(RoomEvent.DataReceived, (payload: Uint8Array, participant?: Participant, _k?: unknown, topic?: string) => {
    if (topic !== TOPIC || !participant || participant.identity !== cfg.peer) return;
    window.rd.runner.input(payload, participant.identity);
  });
  room.on(RoomEvent.Disconnected, () => {
    clearTimeout(peerTimer);
    window.rd.runner.state('closed');
  });

  window.rd.runner.onSend((payload) => {
    void room.localParticipant.publishData(payload, { reliable: true, topic: TOPIC, destinationIdentities: [cfg.peer] }).catch(() => {});
  });
  let switching = false;
  window.rd.runner.onSwitch(async (request) => {
    if (request && (switching || !local)) {
      await window.rd.runner.used(null, request.seq);
      return;
    }
    if (fallback) {
      // 대체 캡처는 메인이 선택한 모니터를 매 장 찍으므로 트랙을 바꿀 필요가 없다 — 교체 요청만 승인한다
      if (request) {
        const id = await window.rd.runner.source().catch(() => null);
        await window.rd.runner.used(id, request.seq).catch(() => false);
      }
      return;
    }
    switching = true;
    let next: MediaStreamTrack | undefined;
    try {
      const { track, id } = await takeScreen();
      next = track;
      if (!local || (request && (!id || Date.now() >= request.deadline))) {
        if (request) await window.rd.runner.used(null, request.seq);
        return;
      }
      const old = local.mediaStreamTrack;
      await local.replaceTrack(track);
      // 교체 중 제한 시간이 지나면 메인이 거절한다. 그때까지 이전 트랙은 살려 유지한다.
      if (request && !await window.rd.runner.used(id, request.seq)) {
        await local.replaceTrack(old);
        return;
      }
      next = undefined;
      old.stop();
      if (quality) void applyQuality(quality);
    } catch (e) {
      if (request) await window.rd.runner.used(null, request.seq).catch(() => {});
      console.warn('[runner] 모니터 바꾸기 실패', e);
    } finally {
      next?.stop();
      switching = false;
    }
  });
  window.rd.runner.onStop(() => {
    stopped = true;
    clearTimeout(peerTimer);
    clearTimeout(retryTimer);
    fallback?.stop();
    local?.stop();
    void room.disconnect();
  });

  const errText = (step: string, e: unknown) => `${step}: ${e instanceof Error ? `${e.name}: ${e.message}` : String(e)}`;
  // 단계마다 실패 사유를 기록한다 — 숨김 창이므로 기록이 없으면 "승인했는데 바로 끊김"만 확인된다(서버 감사 기록에도 전달된다)
  let step = 'connect';
  try {
    await room.connect(cfg.ws_url, cfg.token, { autoSubscribe: true, peerConnectionTimeout: 30_000, websocketTimeout: 30_000 });
    if (support && room.remoteParticipants.has(cfg.peer)) peerPresent();
    step = 'capture';
    let shot: { track: MediaStreamTrack; id: string | null };
    try {
      if (cfg.forceFallback) throw new Error('forced fallback');
      shot = await takeScreen();
    } catch (e) {
      // 영상 캡처가 전부 실패 — 끊지 않고 저화질 대체 캡처로 잇는다. 대체도 실패하면 원래 오류로 실패 처리한다.
      const why = e instanceof Error ? e.message : String(e);
      if (why === 'capture timeout') throw e;
      try {
        fallback = await FallbackCapture.start();
      } catch (fe) {
        throw new Error(`${why} / fallback ${fe instanceof Error ? fe.message : String(fe)}`);
      }
      console.warn('[runner] 저화질 대체 캡처로 연결', why);
      window.rd.runner.mode('fallback', why);
      shot = { track: fallback.track, id: fallback.id };
      scheduleRetry();
    }
    const { track, id } = shot;
    local = new LocalVideoTrack(track, undefined, false);
    await window.rd.runner.used(id).catch(() => false);
    step = 'publish';
    const opts = {
      source: Track.Source.ScreenShare,
      simulcast: false,
      videoEncoding: { maxBitrate: 12_000_000, maxFramerate: cfg.fps },
      degradationPreference: 'maintain-resolution' as const,
    };
    try {
      // H.264 우선 — 대부분의 PC 에 하드웨어 인코더(Intel QSV·NVIDIA NVENC·AMD AMF)가 있어 CPU 부담 없이 고해상도·고 fps 송출이 가능하다.
      await room.localParticipant.publishTrack(local, { ...opts, videoCodec: 'h264' });
    } catch (e) {
      // 이 PC 에서 H.264 송출이 불가하면(인코더 없음·드라이버) VP8 로 재시도 — 화질보다 연결을 우선한다
      console.warn('[runner] H.264 송출 실패, VP8 로 재시도', errText('publish', e));
      step = 'publish-vp8';
      await room.localParticipant.publishTrack(local, { ...opts, videoCodec: 'vp8' });
    }
    window.rd.runner.state('connected');
  } catch (e) {
    clearTimeout(peerTimer);
    const msg = e instanceof Error && e.message === 'capture timeout' ? e.message : errText(step, e);
    console.warn('[runner] 연결 실패', msg);
    window.rd.runner.state('failed', msg);
  }
}

void main();
