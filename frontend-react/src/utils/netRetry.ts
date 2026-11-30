/**
 * 응답 없이 실패한 조회 요청을 짧은 대기 후 재전송한다.
 *
 * 모바일 브라우저는 탭 전환·화면 꺼짐·네트워크 전환 직후 진행 중인 요청을 중단한다.
 * 이때 ofetch 는 HTTP 상태가 없는 FetchError("<no response> Failed to fetch")를 발생시키고, 자체 재시도(GET 1회)는
 * 지연 없이 즉시 재전송하므로 동일한 이유로 다시 실패한다. 이러한 일시 실패를 오류 알림으로 표시하지 않도록
 * 지연을 두고 재시도하며, 그래도 실패하면 마지막 오류를 그대로 전달한다.
 *
 * - 대상: 응답이 없는 실패만(HTTP 상태 없음 또는 0). 4xx·5xx 응답은 즉시 전달한다.
 * - 호출부가 중단한 요청(AbortError)은 재전송하지 않는다.
 * - 부작용이 없는 조회(GET)에만 사용한다.
 */

/** 기본 재시도 지연(밀리초) — 0.8초 후 1회, 2초 후 1회 */
export const NO_RESPONSE_RETRY_DELAYS = [800, 2000] as const

function isAbort(e: unknown): boolean {
  const x = e as { name?: string; cause?: { name?: string } } | null
  return x?.name === 'AbortError' || x?.cause?.name === 'AbortError'
}

/** 응답 없이 실패했는지 — HTTP 상태가 없거나 0(네트워크 끊김·요청 중단). 호출부가 중단한 요청은 제외 */
export function isNoResponseError(e: unknown): boolean {
  if (!e || isAbort(e)) return false
  const x = e as { statusCode?: number; status?: number; response?: { status?: number } }
  const s = x.statusCode ?? x.status ?? x.response?.status
  return s === undefined || s === 0
}

/** fn 을 실행하고, 응답 없이 실패하면 delays 간격으로 재시도한다. 마지막 실패는 그대로 전달한다 */
export async function retryOnNoResponse<T>(fn: () => Promise<T>, delays: readonly number[] = NO_RESPONSE_RETRY_DELAYS): Promise<T> {
  for (let i = 0; ; i++) {
    try {
      return await fn()
    } catch (e) {
      if (i >= delays.length || !isNoResponseError(e)) throw e
      await new Promise(resolve => setTimeout(resolve, delays[i]))
    }
  }
}
