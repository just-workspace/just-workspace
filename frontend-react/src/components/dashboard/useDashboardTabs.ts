import { useCallback, useEffect, useRef, useState } from 'react'

/** undefined 는 요청 중, null 은 실패, 빈 배열은 조회 성공 후 항목 없음이다. */
export function useDashboardTabs<Tab extends string, Item>(
  tabs: readonly Tab[], limit: number, request: (tab: Tab, limit: number) => Promise<{ items: Item[] }>,
) {
  const [data, setData] = useState<Partial<Record<Tab, Item[] | null>>>({})
  const generation = useRef(0)
  const load = useCallback(async (targets: readonly Tab[]) => {
    const current = generation.current
    const results = await Promise.allSettled(targets.map(async tab => (await request(tab, limit)).items || []))
    if (current !== generation.current) return
    setData(prev => {
      const next = { ...prev }
      results.forEach((result, i) => {
        next[targets[i]] = result.status === 'fulfilled' ? result.value : null
      })
      return next
    })
  }, [limit, request])

  useEffect(() => {
    setData({})
    void load(tabs)
    // 행 수가 바뀌면 이전 요청이 늦게 도착해도 새 결과를 덮지 않는다.
    return () => { generation.current++ }
  }, [tabs, load])

  function retry(tab: Tab) {
    setData(prev => ({ ...prev, [tab]: undefined }))
    void load([tab])
  }
  const status = tabs.every(tab => data[tab] === null) ? 'error'
    : tabs.every(tab => data[tab]?.length === 0) ? 'empty'
      : tabs.some(tab => data[tab] != null) ? 'ready' : 'loading'
  return { data, retry, status } as const
}
