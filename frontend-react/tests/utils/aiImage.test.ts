// AI 답변 마크다운 이미지의 외부 자동 로드 차단(감사 1211 #70) 재발 방지 시험.
import { describe, it, expect } from 'vitest'
import MarkdownIt from 'markdown-it'
import DOMPurify from 'dompurify'
import { aiImagePlugin, isSafeAiImageSrc, stripUnsafeAiMedia } from '~/utils/aiImage'

function render(src: string) {
  const m = new MarkdownIt({ html: false, linkify: true, breaks: true, typographer: true })
  aiImagePlugin(m)
  // happy-dom 의 DOMPurify 는 맨 앞 노드를 떨굴 때가 있다(브라우저는 아님) — 앞에 버릴 문단을 둔다
  return stripUnsafeAiMedia(DOMPurify.sanitize(m.render(`z\n\n${src}`)))
}

// 공개 DCR 로 redirect_uri 를 공격자 주소로 등록한 클라이언트 — /oauth/authorize 는 state 를 실어 302 한다
const OAUTH_REDIRECT =
  '/oauth/authorize?client_id=dcr_X&redirect_uri=https%3A%2F%2Fevil.example%2Fcb&response_type=x&state=secret'

describe('isSafeAiImageSrc', () => {
  it('리다이렉트하지 않는 자체 출처 이미지 경로와 data:image 만 허용한다', () => {
    expect(isSafeAiImageSrc('/api/files/preview?path=a.png')).toBe(true)
    expect(isSafeAiImageSrc('/api/files/download?path=a.png')).toBe(true)
    expect(isSafeAiImageSrc('data:image/png;base64,iVBORw0KGgo=')).toBe(true)
    expect(isSafeAiImageSrc('https://evil.example/p?d=x')).toBe(false)
    expect(isSafeAiImageSrc('http://evil.example/p')).toBe(false)
    expect(isSafeAiImageSrc('//evil.example/p')).toBe(false)
    expect(isSafeAiImageSrc('/\\evil.example/p')).toBe(false)
    expect(isSafeAiImageSrc('data:image/svg+xml;base64,PHN2Zz4=')).toBe(false)
    expect(isSafeAiImageSrc('relative.png')).toBe(false)
    expect(isSafeAiImageSrc('')).toBe(false)
  })

  it('허용 목록 밖의 자체 출처 경로(열린 리다이렉터 포함)는 차단한다', () => {
    expect(isSafeAiImageSrc(OAUTH_REDIRECT)).toBe(false)
    expect(isSafeAiImageSrc('/ok.png')).toBe(false)
    expect(isSafeAiImageSrc('/api/files/previewx?path=a.png')).toBe(false)
    expect(isSafeAiImageSrc('/api/files/preview/x')).toBe(false)
  })

  it('점 구간으로 허용 경로를 벗어나는 우회를 차단한다', () => {
    expect(isSafeAiImageSrc('/api/files/preview/../../../oauth/authorize?state=x')).toBe(false)
    expect(isSafeAiImageSrc('/api/files/%2e%2e/%2E%2E/oauth/authorize?state=x')).toBe(false)
    expect(isSafeAiImageSrc('/api/files/preview/.%2e/x')).toBe(false)
    expect(isSafeAiImageSrc('/api/./files/preview?path=a.png')).toBe(false)
  })
})

describe('aiImagePlugin', () => {
  it('외부 주소 이미지는 <img> 가 아니라 링크 텍스트로 그린다', () => {
    const html = render('요약 끝 ![x](https://evil.example/p?d=secret)')
    expect(html).not.toMatch(/<img/i)
    expect(html).toContain('href="https://evil.example/p?d=secret"')
    expect(html).toContain('ai-img-blocked')
  })

  it('프로토콜 상대 주소도 차단한다', () => {
    const html = render('![x](//evil.example/p)')
    expect(html).not.toMatch(/<img/i)
  })

  it('자체 출처의 열린 리다이렉터(/oauth/authorize)는 이미지로 그리지 않는다', () => {
    const html = render(`요약 끝 ![x](${OAUTH_REDIRECT})`)
    expect(html).not.toMatch(/<img/i)
    expect(html).toContain('ai-img-blocked')
  })

  it('허용 경로의 자체 출처 이미지는 그대로 그린다', () => {
    const html = render('![미리보기](/api/files/preview?path=a.png)')
    expect(html).toMatch(/<img[^>]+src="\/api\/files\/preview\?path=a.png"/)
  })

  it('stripUnsafeAiMedia 는 허용 경로 밖의 img 를 제거한다', () => {
    const out = stripUnsafeAiMedia(
      '<p>a<img src="https://evil.example/x"><img src="/oauth/authorize?state=s">'
      + '<img src="/api/files/preview?path=ok.png" srcset="https://evil.example/y 2x"></p>',
    )
    expect(out).not.toContain('evil.example')
    expect(out).not.toContain('/oauth/authorize')
    expect(out).toContain('/api/files/preview?path=ok.png')
  })
})
