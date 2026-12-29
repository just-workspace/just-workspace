/**
 * 메일 작성 본문 에디터 (하단 툴바 · 인라인 답장 Aa).
 *  toolbar="desktop" : 본문 위 40 줄 — 굵게·기울임·밑줄 | 글머리·번호 | 링크·인용·코드·이미지 (32 버튼)
 *  toolbar="mobile"  : 본문 아래 48 줄 — Aa · B · I · 글머리 · 링크 … toolbarEnd(서명)
 *  toolbar="none"    : 툴바 없음(인라인 답장 — Aa 로 desktop 툴바 표시)
 * v-model:html / v-model:text → html·onUpdateHtml / text·onUpdateText (편집기는 값을 출력만 하며, 입력 값은 initialContent 로 전달).
 * ref: { focus, setContent, getBody }
 * TipTap v3: setContent(content, { emitUpdate }) 시그니처. 플레이스홀더는 @tiptap/extensions.
 */
import { useEffect, useImperativeHandle, useRef, type ReactNode, type Ref } from 'react'
import { useEditor, EditorContent, type Editor } from '@tiptap/react'
import StarterKit from '@tiptap/starter-kit'
import Image from '@tiptap/extension-image'
import { Placeholder } from '@tiptap/extensions'
import { useI18n } from '~/i18n'
// class 를 단순 연결(tailwind-merge 를 사용하는 cn 은 leading-[1.35]+text-xl 같은 조합을 제거함)
import { clsx as cx } from 'clsx'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { UiEditorToolbar, type EditorToolKey } from '~/components/ui/EditorToolbar'
import './MailComposeEditor.css'

// 메일 서식 도구('|' = 구분선) — 공용 UiEditorToolbar
const TOOLS: Array<EditorToolKey | '|'> = ['bold', 'italic', 'underline', '|', 'bullet', 'ordered', '|', 'link', 'quote', 'code', 'image']
const MOBILE_TOOLS: EditorToolKey[] = ['bold', 'italic', 'bullet', 'link']

export interface MailComposeEditorHandle {
  /** 본문 끝에 포커스 */
  focus: () => void
  /** 본문 전체 교체(update 이벤트 발생) */
  setContent: (v: string) => void
  /** 상태 갱신을 기다리지 않고 저장·발송할 본문을 읽는다 */
  getBody: () => { bodyHtml: string | null; bodyText: string } | undefined
}

export interface MailComposeEditorProps {
  /** 초기 내용(HTML). 비동기로 지연 도착한 경우 입력된 내용이 없을 때만 적용 */
  initialContent?: string
  /** desktop(기본) · mobile · none */
  toolbar?: 'desktop' | 'mobile' | 'none'
  /** 빈 본문 안내 */
  placeholder?: string
  /** 본문 글자 크기·줄 간격(데스크톱 14/1.7, 모바일 15/1.65) */
  bodyClass?: string
  /** 본문 HTML 변경(비어 있으면 null) */
  onUpdateHtml?: (v: string | null) => void
  /** 본문 텍스트 변경 */
  onUpdateText?: (v: string) => void
  /** 본문 아래 표시 요소(서명·첨부·오류) — 모바일 하단 툴바보다 위 */
  below?: ReactNode
  /** 모바일 툴바 오른쪽 끝 */
  toolbarEnd?: ReactNode
  /** 루트에 추가할 클래스 */
  className?: string
  /** { focus, setContent, getBody } */
  ref?: Ref<MailComposeEditorHandle | null>
}

/** 메일 작성 본문 편집기(TipTap) */
export function MailComposeEditor({
  initialContent, toolbar = 'desktop', placeholder = '', bodyClass = 'text-[14px] leading-[1.7]',
  onUpdateHtml, onUpdateText, below, toolbarEnd, className, ref,
}: MailComposeEditorProps) {
  const { t } = useI18n()
  const L = useRef({ placeholder, onUpdateHtml, onUpdateText })
  L.current = { placeholder, onUpdateHtml, onUpdateText }

  const editor = useEditor({
    extensions: [
      // v3 StarterKit = 밑줄·링크 포함(별도 추가 시 중복 등록 경고 발생). 편집 중에는 클릭으로 링크를 열지 않음
      StarterKit.configure({ link: { openOnClick: false } }),
      Image.configure({ inline: true, allowBase64: true }),
      Placeholder.configure({ placeholder: () => L.current.placeholder }),
    ],
    content: initialContent || '',
    onUpdate: ({ editor: e }) => publishBody(e),
  }, [])

  // 문서가 그대로면 TipTap 이 지원하지 않는 표·서식까지 원문 그대로 보존한다.
  const original = useRef({ html: initialContent, doc: editor?.state.doc })
  function readBody(e: Editor) {
    const { html, doc } = original.current
    return {
      bodyHtml: html && doc === e.state.doc ? html : e.isEmpty ? null : e.getHTML(),
      bodyText: e.getText({ blockSeparator: '\n' }),
    }
  }
  function publishBody(e: Editor) {
    const body = readBody(e)
    L.current.onUpdateHtml?.(body.bodyHtml)
    L.current.onUpdateText?.(body.bodyText)
  }

  // 생성 시에는 onUpdate 가 오지 않는다. 늦게 온 초기값은 빈 편집기에만 넣는다.
  useEffect(() => {
    if (!editor || !initialContent) return
    if (initialContent !== original.current.html) {
      if (!editor.isEmpty) return
      editor.commands.setContent(initialContent, { emitUpdate: false })
    }
    original.current = { html: initialContent, doc: editor.state.doc }
    publishBody(editor)
  }, [initialContent, editor])

  function run(fn: (c: any) => any) { const c = editor?.chain().focus(); if (c) fn(c).run() }

  function insertImage() {
    const input = document.createElement('input')
    input.type = 'file'
    input.accept = 'image/*'
    input.onchange = async () => {
      const file = input.files?.[0]
      if (!file) return
      try {
        const formData = new FormData()
        formData.append('file', file)
        const result = await $fetch<{ url: string }>('/api/mail/upload-inline', { method: 'POST', body: formData })
        run(c => c.setImage({ src: result.url, alt: file.name }))
      } catch (e: any) {
        addToast('error', e?.data?.detail || t('mail.editor.imageUploadFailed'))
      }
    }
    input.click()
  }

  const LABELS = { code: t('mail.editor.code'), image: t('mail.editor.image') }

  useImperativeHandle(ref, () => ({
    focus: () => { editor?.commands.focus('end') },
    setContent: (v: string) => { editor?.commands.setContent(v, { emitUpdate: true }) },
    getBody: () => editor ? readBody(editor) : undefined,
  }), [editor])

  // 언마운트 시 편집기 해제는 @tiptap/react useEditor 가 수행

  return (
    <div className={cx('flex min-h-0 flex-col', className ?? '')}>
      {/* 데스크톱 서식 툴바 40 */}
      {toolbar === 'desktop' && (
        <UiEditorToolbar
          editor={editor}
          tools={TOOLS}
          labels={LABELS}
          align="start"
          className="border-b border-border"
          onImage={insertImage}
        />
      )}

      <EditorContent
        editor={editor}
        className={cx('mail-compose-editor min-h-0 flex-1 overflow-y-auto [&_.ProseMirror]:min-h-full [&_.ProseMirror]:outline-hidden', bodyClass)}
      />
      {/* 본문 아래 표시 요소(서명·첨부·오류) — 모바일 하단 툴바보다 위 */}
      {below}

      {/* 모바일 하단 툴바 48 (Aa · B · I · 글머리 · 링크 … 서명, Aa 로 나머지 서식 한 줄 추가 표시) */}
      {toolbar === 'mobile' && (
        <UiEditorToolbar
          editor={editor}
          variant="mobile"
          tools={TOOLS}
          mobileTools={MOBILE_TOOLS}
          labels={LABELS}
          letterMarks
          onImage={insertImage}
          end={toolbarEnd}
        />
      )}
    </div>
  )
}

export default MailComposeEditor
