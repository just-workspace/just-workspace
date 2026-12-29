// AI 답변 본문의 마크다운 이미지 ![alt](src) 처리.
// 모델 출력은 도구 결과(외부 메일·웹 등)에 포함된 지시를 따를 수 있다. 외부 주소의 이미지를 <img> 로 렌더링하면 즉시
// 브라우저가 GET 요청을 전송하여, URL 에 포함된 데이터가 사용자 조작 없이 유출된다.
// 자체 출처의 경로도 모두 허용해서는 안 된다. 자체 출처에는 리다이렉트로 응답하는 경로가 있고(예: /oauth/authorize 는
// 등록된 클라이언트의 redirect_uri 로 state 를 포함하여 302 응답한다) <img> 는 리다이렉트를 따르므로 같은 유출이 성립한다.
// 따라서 리다이렉트하지 않는 것을 확인한 이미지 경로(경로 정확히 일치)와 data:image/ 만 이미지로 렌더링하고,
// 그 외의 주소는 사용자가 눌러야 열리는 링크로 표시한다.

const DATA_IMAGE_RE = /^data:image\/(png|jpe?g|gif|webp|avif|bmp);base64,[A-Za-z0-9+/=\s]+$/i

/**
 * 자동 로드를 허용하는 자체 출처 이미지 경로(쿼리만 다를 수 있다).
 * 경로를 추가할 때는 해당 경로가 어떤 입력에도 리다이렉트하지 않고 부수 효과가 없는지 먼저 확인한다.
 */
export const AI_IMAGE_PATHS: ReadonlySet<string> = new Set([
  '/api/files/preview', // 파일 미리보기(이미지는 축소본 jpeg, svg 는 sandbox 헤더)
  '/api/files/download', // 파일 원본
])

// 경로를 바꾸는 점 구간(., .., %2e 조합) — 브라우저가 정규화하면 다른 경로가 된다
const DOT_SEGMENT_RE = /(^|\/)(\.|%2e){1,2}(\/|\?|#|$)/i
const BASE = 'https://self.invalid'

/** AI 답변에서 자동 로드를 허용하는 이미지 주소인지 판정한다. */
export function isSafeAiImageSrc(src: string | null | undefined): boolean {
  const s = (src ?? '').trim()
  if (!s) return false
  if (DATA_IMAGE_RE.test(s)) return true
  // 프로토콜 상대(//host)·역슬래시 우회(/\host)는 외부 출처가 된다
  if (!s.startsWith('/') || s.startsWith('//') || s.startsWith('/\\')) return false
  // 제어 문자·공백을 삽입한 우회 차단
  // eslint-disable-next-line no-control-regex
  if (/[\u0000-\u001f\s\\]/.test(s)) return false
  if (DOT_SEGMENT_RE.test(s)) return false
  let u: URL
  try {
    u = new URL(s, BASE)
  } catch {
    return false
  }
  if (u.origin !== BASE) return false
  return AI_IMAGE_PATHS.has(u.pathname)
}

export function aiImagePlugin(md: any) {
  const defaultImage = md.renderer.rules.image
  md.renderer.rules.image = (tokens: any[], idx: number, options: any, env: any, self: any) => {
    const tok = tokens[idx]
    const src = String(tok.attrGet('src') ?? '')
    if (isSafeAiImageSrc(src)) {
      return defaultImage ? defaultImage(tokens, idx, options, env, self) : self.renderToken(tokens, idx, options)
    }
    const alt = self.renderInlineAsText(tok.children || [], options, env) || src
    const href = md.validateLink(src) ? md.normalizeLink(src) : ''
    const text = md.utils.escapeHtml(alt)
    if (!href) return `<span class="ai-img-blocked">${text}</span>`
    return `<a class="ai-img-blocked" href="${md.utils.escapeHtml(href)}" target="_blank" rel="noopener noreferrer nofollow">${text}</a>`
  }
}

/** DOMPurify 결과에서 자동 로드되는 외부 리소스를 한 번 더 제거한다(이미지 규칙 이외의 경로 대비). */
export function stripUnsafeAiMedia(html: string): string {
  if (typeof document === 'undefined' || !html.includes('<')) return html
  const tpl = document.createElement('template')
  tpl.innerHTML = html
  tpl.content.querySelectorAll('img').forEach((img) => {
    if (!isSafeAiImageSrc(img.getAttribute('src'))) img.remove()
    else img.removeAttribute('srcset')
  })
  tpl.content.querySelectorAll('video,audio,source,picture,iframe,object,embed').forEach(el => el.remove())
  return tpl.innerHTML
}
