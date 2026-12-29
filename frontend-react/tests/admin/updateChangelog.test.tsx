// 관리 › 시스템 › 업데이트의 변경 내용 서식 — 변경 기록 절(마크다운)을 제목·목록·굵게·코드로 표시하고, HTML 은 해석하지 않는다.
import { describe, it, expect } from 'vitest'
import { render } from '@testing-library/react'
import { parseChangelog, parseChangelogInline } from '~/composables/useSystemUpdate'
import { ChangelogCard } from '~/components/admin/update/NotesView'

const SECTION = [
  '1.0.0 의 결함 수정.',
  '',
  '### 수정',
  '',
  '- **파일**: 첫 문서 생성이 `404` 로 실패하던 문제를 수정하였다.',
  '  이어지는 줄은 같은 항목에 붙는다.',
  '  - 하위 항목',
  '- [문서](docs/releases.md) 참조',
  '',
  '1. 첫째',
  '2. 둘째',
  '',
  '```',
  'jw status',
  '```',
].join('\n')

describe('parseChangelog', () => {
  it('문단 · 제목 · 목록(이어지는 줄·하위 단계) · 번호 목록 · 코드 블록', () => {
    const b = parseChangelog(SECTION)
    expect(b.map(x => x.kind)).toEqual(['para', 'heading', 'list', 'list', 'code'])
    expect(b[1]).toEqual({ kind: 'heading', level: 3, inline: [{ t: 'text', v: '수정' }] })
    const list = b[2] as Extract<(typeof b)[number], { kind: 'list' }>
    expect(list.ordered).toBe(false)
    expect(list.items.map(i => i.depth)).toEqual([0, 1, 0])
    expect(list.items[0].inline).toEqual([
      { t: 'strong', v: '파일' },
      { t: 'text', v: ': 첫 문서 생성이 ' },
      { t: 'code', v: '404' },
      { t: 'text', v: ' 로 실패하던 문제를 수정하였다. 이어지는 줄은 같은 항목에 붙는다.' },
    ])
    expect(list.items[2].inline).toEqual([{ t: 'text', v: '문서 참조' }])     // 링크는 글자만
    expect((b[3] as any).ordered).toBe(true)
    expect(b[4]).toEqual({ kind: 'code', text: 'jw status' })
  })

  it('빈 내용 · 줄바꿈 CRLF', () => {
    expect(parseChangelog(null)).toEqual([])
    expect(parseChangelog('\n\n')).toEqual([])
    expect(parseChangelog('- a\r\n- b\r\n').length).toBe(1)
  })

  it('HTML 은 글자로 남는다', () => {
    expect(parseChangelogInline('<img src=x onerror=alert(1)> **굵게**')).toEqual([
      { t: 'text', v: '<img src=x onerror=alert(1)> ' },
      { t: 'strong', v: '굵게' },
    ])
  })
})

describe('ChangelogCard', () => {
  it('제목·목록·굵게·코드를 요소로 렌더링한다', () => {
    const { getByTestId } = render(<ChangelogCard text={SECTION} />)
    const card = getByTestId('update-changelog')
    expect(card.querySelector('h3')?.textContent).toBe('수정')
    expect(card.querySelectorAll('ul > li')).toHaveLength(3)
    expect(card.querySelectorAll('ol > li')).toHaveLength(2)
    expect(card.querySelector('li strong')?.textContent).toBe('파일')
    expect(card.querySelector('li code')?.textContent).toBe('404')
    expect(card.querySelector('pre')?.textContent).toBe('jw status')
    expect(card.querySelector('a')).toBeNull()
  })

  it('원문의 HTML 태그를 요소로 만들지 않는다', () => {
    const { getByTestId } = render(<ChangelogCard text={'- <script>alert(1)</script><img src=x onerror="alert(1)"> 수정'} />)
    const card = getByTestId('update-changelog')
    expect(card.querySelector('script')).toBeNull()
    expect(card.querySelector('img')).toBeNull()
    expect(card.querySelector('li')?.textContent).toBe('<script>alert(1)</script><img src=x onerror="alert(1)"> 수정')
  })

  it('내용이 없으면 렌더링하지 않는다', () => {
    const { container } = render(<ChangelogCard text={'  \n'} />)
    expect(container.innerHTML).toBe('')
  })
})
