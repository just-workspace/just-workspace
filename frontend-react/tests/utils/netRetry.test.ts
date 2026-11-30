import { describe, it, expect, vi } from 'vitest'
import { isNoResponseError, retryOnNoResponse } from '~/utils/netRetry'

describe('isNoResponseError', () => {
  it('HTTP 상태가 없으면 응답 없음, 상태가 있으면 아니다', () => {
    expect(isNoResponseError(new TypeError('Failed to fetch'))).toBe(true)
    expect(isNoResponseError(Object.assign(new Error('x'), { statusCode: 0 }))).toBe(true)
    expect(isNoResponseError(Object.assign(new Error('x'), { statusCode: 500 }))).toBe(false)
    expect(isNoResponseError(Object.assign(new Error('x'), { status: 401 }))).toBe(false)
  })

  it('호출부가 멈춘 요청(AbortError)은 다시 보내지 않는다', () => {
    expect(isNoResponseError(Object.assign(new Error('aborted'), { name: 'AbortError' }))).toBe(false)
    expect(isNoResponseError(Object.assign(new Error('x'), { cause: { name: 'AbortError' } }))).toBe(false)
  })
})

describe('retryOnNoResponse', () => {
  it('응답 없이 실패하면 지연 뒤 다시 시도해 성공값을 돌려준다', async () => {
    const fn = vi.fn()
      .mockRejectedValueOnce(new TypeError('Failed to fetch'))
      .mockResolvedValueOnce('ok')
    await expect(retryOnNoResponse(fn, [1, 1])).resolves.toBe('ok')
    expect(fn).toHaveBeenCalledTimes(2)
  })

  it('지연 횟수만큼 다시 시도한 뒤에도 실패하면 마지막 오류를 던진다', async () => {
    const err = new TypeError('Failed to fetch')
    const fn = vi.fn().mockRejectedValue(err)
    await expect(retryOnNoResponse(fn, [1, 1])).rejects.toBe(err)
    expect(fn).toHaveBeenCalledTimes(3)
  })

  it('HTTP 오류 응답은 다시 시도하지 않는다', async () => {
    const err = Object.assign(new Error('500'), { statusCode: 500 })
    const fn = vi.fn().mockRejectedValue(err)
    await expect(retryOnNoResponse(fn, [1, 1])).rejects.toBe(err)
    expect(fn).toHaveBeenCalledTimes(1)
  })
})
