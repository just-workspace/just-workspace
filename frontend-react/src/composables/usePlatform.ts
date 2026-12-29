/**
 * 모듈·플러그인 목록(활성/비활성).
 *
 * React: const { modules, loaded, enabledModules, fetchModules, isModuleEnabled, toggleModule } = usePlatform()
 * 컴포넌트 외부: platformStore.getState(), isModuleEnabled(id)
 */
import { createStore, useStore } from 'zustand'
import { useMemo } from 'react'
import { $fetch } from '~/lib/api'
import { authStore } from '~/composables/useAuth'

export interface PlatformModule {
  id: string
  name: string
  icon: string
  route: string
  type: string
  requires: string[]
  enabled: boolean
  category?: string
  // 플러그인 전용. manifest 의 "fullscreen": true — 셸이 모바일 하단 탭바를 숨긴다.
  fullscreen?: boolean
  // 플러그인 전용. manifest 의 "order"(정수, 작을수록 위) — 없으면 null(폴더 이름순으로 후순위). 서버 목록에 해당 순서가 이미 적용되어 있다.
  order?: number | null
  [k: string]: unknown
}

export const platformStore = createStore<{ modules: PlatformModule[]; loaded: boolean }>()(() => ({
  modules: [],
  loaded: false,
}))

// 목록은 사용자마다 다르다(관리자 여부·그룹 제한). 사용자가 변경되면 세대를 증가시켜, 이전 사용자 기준의 응답이
// 뒤늦게 도착해도 저장하지 않는다.
let _generation = 0
let _inflight: { gen: number; p: Promise<void> } | null = null

/**
 * 모듈 목록을 다시 조회한다. 레이아웃과 라우트 가드가 동시에 호출해도 요청은 하나다.
 * 실패하면 콘솔에 기록하고 오류를 다시 발생시킨다 — 호출하는 쪽이 안내한다(레이아웃의 경고 띠·토스트).
 */
export function fetchModules(): Promise<void> {
  const gen = _generation
  if (_inflight && _inflight.gen === gen) return _inflight.p
  const entry: { gen: number; p: Promise<void> } = { gen, p: Promise.resolve() }
  _inflight = entry
  entry.p = (async () => {
    try {
      const data = await $fetch<{ modules: PlatformModule[] }>('/api/platform/modules')
      if (gen !== _generation) return
      // 목록이 아닌 응답(프록시 오류 화면 등)은 수신한 것으로 간주하지 않는다 — "목록에 없으면 꺼짐" 판정으로 전체가 비활성화되는 것을 방지
      if (!Array.isArray(data?.modules)) throw new Error('unexpected /api/platform/modules response')
      platformStore.setState({ modules: data.modules, loaded: true })
    } catch (e) {
      console.error('fetchModules error:', e)
      throw e
    } finally {
      if (_inflight === entry) _inflight = null
    }
  })()
  return entry.p
}

/** 모듈 목록을 비운다 — 다음 이동 시 새 사용자 기준으로 다시 조회한다 */
export function resetModules() {
  _generation++
  _inflight = null
  platformStore.setState({ modules: [], loaded: false })
}

// 로그아웃 후 같은 탭에서 다른 사용자가 로그인하면(전체 재로드 없음) 이전 사용자의 목록이 남는다 — 사용자 id 가 변경되면 비운다
let _lastUserId: string | null = authStore.getState().user?.id ?? null
authStore.subscribe((st) => {
  const id = st.user?.id ?? null
  if (id === _lastUserId) return
  _lastUserId = id
  resetModules()
})

/**
 * 모듈(또는 플러그인) id 의 활성화 여부 — 레일·가드·대시보드·명령 팔레트가 모두 이 판정을 사용한다.
 *
 * - 목록 수신 전(loaded=false)에는 판정을 보류한다(활성으로 간주) — 로딩 중 화면 차단·깜빡임 방지.
 * - 목록 수신 후에는 **목록에 없는 id 는 비활성**이다. 서버는 설치되지 않은 구역의 모듈을 목록에서 제외한다.
 */
export function moduleEnabledIn(modules: PlatformModule[], loaded: boolean, id: string): boolean {
  if (!loaded) return true
  return modules.find(m => m.id === id)?.enabled ?? false
}

export function isModuleEnabled(id: string): boolean {
  const { modules, loaded } = platformStore.getState()
  return moduleEnabledIn(modules, loaded, id)
}

export async function toggleModule(id: string, enabled: boolean) {
  try {
    await $fetch(`/api/admin/modules/${id}`, { method: 'PATCH', body: { enabled } })
    platformStore.setState({
      modules: platformStore.getState().modules.map(m => (m.id === id ? { ...m, enabled } : m)),
    })
  } catch (e) {
    console.error('toggleModule error:', e)
    throw e
  }
}

export function usePlatform() {
  const modules = useStore(platformStore, s => s.modules)
  const loaded = useStore(platformStore, s => s.loaded)
  const enabledModules = useMemo(() => modules.filter(m => m.enabled), [modules])
  // 렌더 중 판정하는 함수 — 구독한 modules 기준(목록 변경 시 컴포넌트가 재렌더링되도록)
  const isEnabled = useMemo(() => (id: string) => moduleEnabledIn(modules, loaded, id), [modules, loaded])
  return { modules, loaded, enabledModules, fetchModules, isModuleEnabled: isEnabled, toggleModule }
}
