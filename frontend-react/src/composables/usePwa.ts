/**
 * PWA — 설치 안내 + 푸시 구독.
 *
 * React: const { canInstall, isInstalled, pushSupported, pushSubscribed, init, promptInstall, subscribePush, ... } = usePwa()
 * 컴포넌트 외부: pwaStore.getState(), subscribePush()
 */
import { createStore, useStore } from 'zustand'
import { useShallow } from 'zustand/react/shallow'
import { $fetch } from '~/lib/api'
import { navigateTo } from '~/lib/router'

interface PwaState {
  canInstall: boolean
  isInstalled: boolean
  pushSupported: boolean
  pushSubscribed: boolean
}

export const pwaStore = createStore<PwaState>()(() => ({
  canInstall: false,
  isInstalled: false,
  pushSupported: false,
  pushSubscribed: false,
}))

let installPromptEvent: any = null

/** 푸시 알림 선택 시 서비스 워커(public/push-sw.js)가 전달하는 이동 주소 — 동일 출처 앱 경로만 허용한다 */
export function pushTargetPath(url: unknown): string | null {
  if (typeof url !== 'string' || !url.startsWith('/') || url.startsWith('//') || url.charCodeAt(1) === 92 /* 역슬래시 — 브라우저가 // 로 해석한다 */ || url.startsWith('/api/')) return null
  return url
}

let _inited = false

export function initPwa() {
  if (typeof window === 'undefined') return
  // App.tsx 와 대시보드 양쪽에서 호출한다 — 리스너는 1회만 등록
  if (_inited) return
  _inited = true

  // 푸시 알림 선택 시 서비스 워커가 열린 창에 이동을 요청한다 — 페이지를 다시 로드하지 않고 라우터로 이동한다
  try {
    navigator.serviceWorker?.addEventListener('message', (e: MessageEvent) => {
      const d = e.data as { type?: unknown; url?: unknown } | null
      if (!d || d.type !== 'jw:navigate') return
      const to = pushTargetPath(d.url)
      if (to) void navigateTo(to)
    })
  } catch { /* 서비스 워커 없음 */ }

  // Detect if already installed (standalone mode)
  pwaStore.setState({
    isInstalled: window.matchMedia('(display-mode: standalone)').matches
      || (navigator as unknown as { standalone?: boolean }).standalone === true,
  })

  // Listen for install prompt
  window.addEventListener('beforeinstallprompt', (e: Event) => {
    e.preventDefault()
    installPromptEvent = e
    pwaStore.setState({ canInstall: true })
  })

  // Detect successful install
  window.addEventListener('appinstalled', () => {
    installPromptEvent = null
    pwaStore.setState({ canInstall: false, isInstalled: true })
  })

  // Check push support
  pwaStore.setState({ pushSupported: 'PushManager' in window && 'serviceWorker' in navigator })
}

export async function promptInstall(): Promise<boolean> {
  if (!installPromptEvent) return false
  installPromptEvent.prompt()
  const { outcome } = await installPromptEvent.userChoice
  installPromptEvent = null
  pwaStore.setState({ canInstall: false })
  return outcome === 'accepted'
}

export async function subscribePush(): Promise<boolean> {
  if (!pwaStore.getState().pushSupported) return false
  try {
    const registration = await navigator.serviceWorker.ready

    // Get VAPID public key from server
    const { vapid_public_key } = await $fetch<{ vapid_public_key: string }>('/api/push/vapid-key')
    if (!vapid_public_key) return false

    const subscription = await registration.pushManager.subscribe({
      userVisibleOnly: true,
      applicationServerKey: urlBase64ToUint8Array(vapid_public_key),
    })

    // Send subscription to server
    await $fetch('/api/push/subscribe', { method: 'POST', body: subscription.toJSON() })

    pwaStore.setState({ pushSubscribed: true })
    return true
  } catch (e) {
    console.error('Push subscription failed:', e)
    return false
  }
}

export async function unsubscribePush(): Promise<boolean> {
  try {
    const registration = await navigator.serviceWorker.ready
    const subscription = await registration.pushManager.getSubscription()
    if (subscription) {
      await subscription.unsubscribe()
      await $fetch('/api/push/unsubscribe', { method: 'POST', body: subscription.toJSON() })
    }
    pwaStore.setState({ pushSubscribed: false })
    return true
  } catch (e) {
    console.error('Push unsubscribe failed:', e)
    return false
  }
}

/**
 * 로그아웃 직전에 호출한다 — 이 브라우저의 푸시 구독을 서버(로그인 상태가 유지되는 동안)와 브라우저 양쪽에서 해제한다.
 * 해제하지 않으면 로그아웃한 사용자의 알림(제목·본문)이 이 브라우저에 계속 표시된다(공용 PC).
 * 서비스 워커가 없거나 응답이 지연되어도 로그아웃이 지연되지 않도록 최대 2초만 대기하며, 실패는 무시한다.
 * 해제할 구독이 있었으면 true 를 반환한다 — 서버 로그아웃이 실패하면 호출자가 subscribePush 로 복원한다.
 */
export async function releasePushOnLogout(): Promise<boolean> {
  if (typeof navigator === 'undefined' || !('serviceWorker' in navigator)) return false
  let found = false
  const work = (async () => {
    const registration = await navigator.serviceWorker.getRegistration()
    const subscription = await registration?.pushManager?.getSubscription()
    if (!subscription) return
    found = true
    await $fetch('/api/push/unsubscribe', { method: 'POST', body: subscription.toJSON() }).catch(() => {})
    await subscription.unsubscribe().catch(() => false)
    pwaStore.setState({ pushSubscribed: false })
  })().catch(() => {})
  await Promise.race([work, new Promise<void>(r => setTimeout(r, 2000))])
  return found
}

export async function checkPushSubscription() {
  if (!pwaStore.getState().pushSupported) return
  try {
    const registration = await navigator.serviceWorker.ready
    const subscription = await registration.pushManager.getSubscription()
    pwaStore.setState({ pushSubscribed: !!subscription })
  } catch {
    pwaStore.setState({ pushSubscribed: false })
  }
}

export function usePwa() {
  const s = useStore(pwaStore, useShallow((x: PwaState) => x))
  return {
    ...s,
    init: initPwa,
    promptInstall,
    subscribePush,
    unsubscribePush,
    checkPushSubscription,
  }
}

function urlBase64ToUint8Array(base64String: string): Uint8Array<ArrayBuffer> {
  const padding = '='.repeat((4 - (base64String.length % 4)) % 4)
  const base64 = (base64String + padding).replace(/-/g, '+').replace(/_/g, '/')
  const rawData = atob(base64)
  const outputArray = new Uint8Array(new ArrayBuffer(rawData.length))
  for (let i = 0; i < rawData.length; ++i) outputArray[i] = rawData.charCodeAt(i)
  return outputArray
}
