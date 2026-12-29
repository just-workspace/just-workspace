// t('키') 의 정적 키가 ko·en 사전에 모두 있는지 확인한다(감사 #96).
// 키가 사전에 없으면 영어 화면에 한국어 기본 문구나 키 이름이 표시된다. 소스를 TypeScript 구문 트리로 읽어 수집한다.
// 템플릿 문자열로 조합하는 동적 키는 대상이 아니다.
import { describe, it, expect } from 'vitest'
import { readdirSync, readFileSync } from 'node:fs'
import { join } from 'node:path'
import ts from 'typescript'
import ko from '~/i18n/locales/ko.json'
import en from '~/i18n/locales/en.json'

const SRC = join(__dirname, '..', '..', 'src')
const KEY = /^[a-zA-Z][\w-]*(\.[\w-]+)+$/

function keysIn(file: string): string[] {
  const text = readFileSync(file, 'utf8')
  if (!text.includes('t(')) return []
  const sf = ts.createSourceFile(file, text, ts.ScriptTarget.Latest, true, file.endsWith('x') ? ts.ScriptKind.TSX : ts.ScriptKind.TS)
  const out: string[] = []
  const add = (n?: ts.Node) => {
    if (!n) return
    if (ts.isConditionalExpression(n)) { add(n.whenTrue); add(n.whenFalse) }
    else if (ts.isStringLiteralLike(n) && KEY.test(n.text)) out.push(n.text)
  }
  const visit = (n: ts.Node) => {
    if (ts.isCallExpression(n)) {
      const f = n.expression
      if ((ts.isIdentifier(f) && f.text === 't') || (ts.isPropertyAccessExpression(f) && f.name.text === 't' && f.expression.getText(sf) === 'i18n')) add(n.arguments[0])
    }
    ts.forEachChild(n, visit)
  }
  visit(sf)
  return out
}

function collect(dir: string, out = new Map<string, string>()) {
  for (const e of readdirSync(dir, { withFileTypes: true })) {
    const p = join(dir, e.name)
    if (e.isDirectory()) { if (e.name !== 'installer-app') collect(p, out) }     // 설치 마법사는 별도 사전을 사용한다
    else if (/\.tsx?$/.test(e.name)) for (const k of keysIn(p)) out.set(k, p.slice(SRC.length + 1))
  }
  return out
}

const lookup = (dict: unknown, key: string) => key.split('.').reduce<any>((c, p) => (c && typeof c === 'object' ? c[p] : undefined), dict)

describe('번역 키', () => {
  it('소스의 정적 키가 ko 와 en 에 모두 있다', () => {
    const keys = collect(SRC)
    expect(keys.size).toBeGreaterThan(3000)
    const missing = [...keys].flatMap(([k, file]) => ([['ko', ko], ['en', en]] as const)
      .filter(([, d]) => typeof lookup(d, k) !== 'string').map(([lang]) => `${lang} ${k} (${file})`))
    expect(missing).toEqual([])
  }, 60_000)
})
