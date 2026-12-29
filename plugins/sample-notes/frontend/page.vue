<script setup lang="ts">
import { ref, computed, watch, onMounted, onBeforeUnmount, inject } from 'vue'

const api = inject<any>('pluginApi')
const user = api.user
const $fetch = api.$fetch

const TITLE_MAX = 255
// 임시 보관본 보존 기한. 본문이 브라우저에 평문으로 남으므로 기한이 지나면 폐기한다
const DRAFT_TTL_MS = 7 * 24 * 60 * 60 * 1000

interface NoteItem {
  id: string
  title: string
  content: string
  created_at: string
  updated_at: string
}

const notes = ref<NoteItem[]>([])
const loading = ref(false)
const loaded = ref(false)
const loadError = ref('')
const saving = ref(false)
const error = ref('')
const notice = ref('')
const selectedId = ref<string | null>(null)
const editTitle = ref('')
const editContent = ref('')
// 편집을 시작한 시점의 서버 updated_at — 저장 시 전송하여 다른 곳의 수정을 덮어쓰지 않게 한다
const editBase = ref<string | null>(null)
// 저장이 409 로 거부되었을 때 서버의 최신본
const conflict = ref<NoteItem | null>(null)

const selectedNote = computed(() =>
  notes.value.find(n => n.id === selectedId.value) || null
)

/** 선택한 메모의 편집 값이 마지막으로 조회한(저장한) 값과 다르면 true */
const dirty = computed(() => {
  const n = selectedNote.value
  if (!n) return false
  if (!n.updated_at) return true  // 서버에서 삭제되어 아직 다시 저장하지 못한 메모
  return editTitle.value !== n.title || editContent.value !== n.content
})

// ─── 문구 ───
// 플러그인 고유 문구는 플러그인이 보유한다(호스트 i18n 의 키와 별개). 호스트의 표시 언어는 <html lang> 으로 판정한다.

const KO: Record<string, string> = {
  title: '메모',
  new: '새 메모',
  loading: '로딩 중...',
  retry: '다시 시도',
  empty: '메모가 없습니다',
  unsaved: '저장하지 않음',
  noTitle: '(제목 없음)',
  noContent: '(내용 없음)',
  close: '닫기',
  conflict: '다른 곳에서 먼저 수정된 메모입니다. 최신본을 불러오거나 내 편집으로 덮어쓰십시오.',
  takeServer: '최신본 불러오기',
  overwrite: '내 편집으로 덮어쓰기',
  titlePh: '제목',
  saveAsNew: '새 메모로 저장',
  saving: '저장 중...',
  save: '저장',
  saved: '저장됨',
  remove: '삭제',
  contentPh: '내용을 입력하십시오...',
  pick: '메모를 선택하거나 새로 만드십시오',
  done: '저장했습니다.',
  doneNew: '새 메모로 저장했습니다.',
  restored: '저장하지 않은 편집 내용을 복원했습니다. 확인 후 저장하십시오.',
  restoredDeleted: '서버에서 삭제된 메모의 편집 내용을 복원했습니다. 유지하려면 새 메모로 저장하십시오.',
  askDiscard: '저장하지 않은 편집 내용이 있습니다. 버리고 계속하시겠습니까?',
  askTake: '내 편집 내용을 버리고 최신본을 불러오시겠습니까?',
  askDelete: '이 메모를 삭제하시겠습니까?',
  'act.list': '메모 목록을 조회',
  'act.create': '메모를 생성',
  'act.save': '저장',
  'act.delete': '삭제',
  'e.401': '로그인이 만료되어 {a}하지 못했습니다. 편집 내용은 이 브라우저에 임시 보관되며 다시 로그인하면 복원됩니다.',
  'e.403': '권한이 없어 {a}하지 못했습니다.',
  'e.404': '메모가 이미 삭제되어 {a}하지 못했습니다.',
  'e.409': '다른 곳에서 먼저 수정되어 {a}하지 못했습니다.',
  'e.422': '입력 내용이 너무 길거나 올바르지 않은 문자가 있어 {a}하지 못했습니다.',
  'e.429': '요청이 너무 많아 {a}하지 못했습니다. 잠시 후 다시 시도하십시오.',
  'e.5xx': '서버 오류로 {a}하지 못했습니다. 잠시 후 다시 시도하십시오.',
  'e.net': '네트워크 오류로 {a}하지 못했습니다. 연결을 확인한 후 다시 시도하십시오.',
}
const EN: Record<string, string> = {
  title: 'Notes',
  new: 'New note',
  loading: 'Loading...',
  retry: 'Try again',
  empty: 'No notes',
  unsaved: 'Not saved',
  noTitle: '(Untitled)',
  noContent: '(Empty)',
  close: 'Close',
  conflict: 'This note was changed elsewhere. Load the latest version or overwrite it with your edits.',
  takeServer: 'Load latest',
  overwrite: 'Overwrite with my edits',
  titlePh: 'Title',
  saveAsNew: 'Save as new note',
  saving: 'Saving...',
  save: 'Save',
  saved: 'Saved',
  remove: 'Delete',
  contentPh: 'Enter text...',
  pick: 'Select a note or create a new one',
  done: 'Saved.',
  doneNew: 'Saved as a new note.',
  restored: 'Unsaved edits were restored. Review and save them.',
  restoredDeleted: 'Edits of a note deleted on the server were restored. Save it as a new note to keep it.',
  askDiscard: 'You have unsaved edits. Discard them and continue?',
  askTake: 'Discard your edits and load the latest version?',
  askDelete: 'Delete this note?',
  'act.list': 'load notes',
  'act.create': 'create the note',
  'act.save': 'save',
  'act.delete': 'delete the note',
  'e.401': 'Could not {a}: your sign-in has expired. Your edits are kept in this browser and restored after you sign in again.',
  'e.403': 'Could not {a}: you do not have permission.',
  'e.404': 'Could not {a}: the note was already deleted.',
  'e.409': 'Could not {a}: the note was changed elsewhere first.',
  'e.422': 'Could not {a}: the text is too long or contains invalid characters.',
  'e.429': 'Could not {a}: too many requests. Try again later.',
  'e.5xx': 'Could not {a} because of a server error. Try again later.',
  'e.net': 'Could not {a} because of a network error. Check your connection and try again.',
}
const t = (key: string, a = '') => {
  const dict = (document.documentElement.lang || 'ko').toLowerCase().startsWith('en') ? EN : KO
  return (dict[key] ?? key).replace('{a}', a)
}

// ─── 오류 문구 ───

function statusOf(e: any): number | undefined {
  return e?.statusCode ?? e?.status ?? e?.response?.status
}

function detailOf(e: any): string {
  const d = e?.data?.detail
  if (typeof d === 'string') return d
  if (d && typeof d.message === 'string') return d.message
  return ''
}

function errorMessage(e: any, action: 'list' | 'create' | 'save' | 'delete'): string {
  const s = statusOf(e)
  const a = t(`act.${action}`)
  if (s === 401) return t('e.401', a)
  if (s === 403) return detailOf(e) || t('e.403', a)
  if (s === 404) return t('e.404', a)
  if (s === 409) return detailOf(e) || t('e.409', a)
  if (s === 413 || s === 422) return t('e.422', a)
  if (s === 429) return t('e.429', a)
  if (s && s >= 500) return t('e.5xx', a)
  return t('e.net', a)
}

// ─── 임시 보관(저장하지 못한 편집을 새로 고침·재로그인 후 복원한다) ───
// 보관본은 사용자별 키로 localStorage 에 저장하고 DRAFT_TTL_MS 가 지나면 폐기한다.
// 로그아웃 후에도 기한 내에는 남으므로 저장을 완료하면 즉시 삭제한다.

interface Draft { id: string, title: string, content: string, base: string | null, saved_at?: number }

function draftKey(): string | null {
  const uid = user.value?.id
  return uid ? `sample-notes:draft:${uid}` : null
}

function writeDraft() {
  const key = draftKey()
  if (!key) return
  try {
    if (dirty.value && selectedId.value) {
      localStorage.setItem(key, JSON.stringify({
        id: selectedId.value, title: editTitle.value, content: editContent.value, base: editBase.value,
        saved_at: Date.now(),
      } as Draft))
    } else {
      localStorage.removeItem(key)
    }
  } catch { /* 저장소를 사용할 수 없는 환경 — 무시 */ }
}

function readDraft(): Draft | null {
  const key = draftKey()
  if (!key) return null
  try {
    const raw = localStorage.getItem(key)
    if (!raw) return null
    const d = JSON.parse(raw) as Draft
    if (!d || typeof d.id !== 'string' || !d.saved_at || Date.now() - d.saved_at > DRAFT_TTL_MS) {
      localStorage.removeItem(key)
      return null
    }
    return d
  } catch { return null }
}

let draftTimer: ReturnType<typeof setTimeout> | null = null
watch([editTitle, editContent], () => {
  if (draftTimer) clearTimeout(draftTimer)
  draftTimer = setTimeout(writeDraft, 400)
})

// ─── 목록 ───

async function fetchNotes() {
  loading.value = true
  loadError.value = ''
  try {
    const data = await $fetch<{ notes: NoteItem[] }>('/api/plugins/notes')
    notes.value = data.notes
    loaded.value = true
    restoreDraft()
  } catch (e: any) {
    loadError.value = errorMessage(e, 'list')
  } finally {
    loading.value = false
  }
}

function restoreDraft() {
  if (selectedId.value) return
  const d = readDraft()
  if (!d) return
  const n = notes.value.find(x => x.id === d.id)
  if (!n) {
    // 서버에서 삭제된 메모(저장 중 404 등)의 보관본 — 임시 항목으로 복원하여 새 메모로 저장할 수 있게 한다
    notes.value.unshift({ id: d.id, title: d.title, content: d.content, created_at: '', updated_at: '' })
    selectedId.value = d.id
    editTitle.value = d.title
    editContent.value = d.content
    editBase.value = null
    notice.value = t('restoredDeleted')
    return
  }
  if (n.title === d.title && n.content === d.content) {
    writeDraft()
    return
  }
  selectedId.value = n.id
  editTitle.value = d.title
  editContent.value = d.content
  editBase.value = d.base ?? n.updated_at
  notice.value = t('restored')
}

// ─── 선택·생성 ───

/** 저장하지 않은 편집이 있으면 폐기 여부를 확인한다. 계속할 수 있으면 true */
function confirmDiscard(): boolean {
  if (!dirty.value) return true
  return confirm(t('askDiscard'))
}

function applyNote(note: NoteItem) {
  selectedId.value = note.id
  editTitle.value = note.title
  editContent.value = note.content
  editBase.value = note.updated_at
  conflict.value = null
  error.value = ''
  notice.value = ''
}

function selectNote(note: NoteItem) {
  if (note.id === selectedId.value) return
  if (!confirmDiscard()) return
  applyNote(note)
}

async function createNote() {
  if (!confirmDiscard()) return
  saving.value = true
  error.value = ''
  try {
    const note = await $fetch<NoteItem>('/api/plugins/notes', {
      method: 'POST',
      body: { title: t('new'), content: '' },
    })
    notes.value.unshift(note)
    applyNote(note)
  } catch (e: any) {
    error.value = errorMessage(e, 'create')
  } finally {
    saving.value = false
  }
}

function replaceNote(updated: NoteItem) {
  const idx = notes.value.findIndex(n => n.id === updated.id)
  if (idx >= 0) notes.value[idx] = updated
  else notes.value.unshift(updated)
}

function dropNote(noteId: string) {
  notes.value = notes.value.filter(n => n.id !== noteId)
}

// ─── 저장 ───

async function saveNote(force = false) {
  if (!selectedId.value) return
  const id = selectedId.value
  saving.value = true
  error.value = ''
  notice.value = ''
  try {
    const body: Record<string, unknown> = { title: editTitle.value, content: editContent.value }
    // force 이면 기준값을 서버 최신본으로 변경하여 덮어쓴다(사용자가 선택한 경우)
    const base = force && conflict.value ? conflict.value.updated_at : editBase.value
    if (base) body.base_updated_at = base
    const updated = await $fetch<NoteItem>(`/api/plugins/notes/${id}`, { method: 'PATCH', body })
    replaceNote(updated)
    if (selectedId.value === id) {
      editBase.value = updated.updated_at
      // 저장 중에 추가로 수정한 내용은 유지한다(dirty 상태로 남는다)
    }
    conflict.value = null
    notice.value = t('done')
    writeDraft()
  } catch (e: any) {
    const s = statusOf(e)
    if (s === 409 && e?.data?.detail?.current) {
      conflict.value = e.data.detail.current as NoteItem
    } else if (s === 404) {
      // 다른 곳에서 삭제되었다 — 편집 값은 유지하여 새 메모로 저장할 수 있게 한다
      dropNote(id)
      notes.value.unshift({ id, title: editTitle.value, content: editContent.value, created_at: '', updated_at: '' })
      editBase.value = null
    }
    error.value = errorMessage(e, 'save')
    writeDraft()
  } finally {
    saving.value = false
  }
}

/** 서버에서 삭제된(404) 메모를 편집 값 그대로 새 메모로 생성한다 */
async function saveAsNew() {
  const oldId = selectedId.value
  saving.value = true
  error.value = ''
  try {
    const note = await $fetch<NoteItem>('/api/plugins/notes', {
      method: 'POST',
      body: { title: editTitle.value, content: editContent.value },
    })
    if (oldId) dropNote(oldId)
    notes.value.unshift(note)
    applyNote(note)
    notice.value = t('doneNew')
    writeDraft()
  } catch (e: any) {
    error.value = errorMessage(e, 'save')
  } finally {
    saving.value = false
  }
}

/** 충돌 시 서버 최신본을 적용한다(편집 내용은 폐기한다) */
function takeServerVersion() {
  if (!conflict.value) return
  if (!confirm(t('askTake'))) return
  replaceNote(conflict.value)
  applyNote(conflict.value)
  writeDraft()
}

// ─── 삭제 ───

async function deleteNote(noteId: string) {
  if (!confirm(t('askDelete'))) return
  error.value = ''
  try {
    await $fetch(`/api/plugins/notes/${noteId}`, { method: 'DELETE' })
  } catch (e: any) {
    if (statusOf(e) !== 404) {
      error.value = errorMessage(e, 'delete')
      return
    }
    // 이미 삭제된 메모 — 목록에서만 제거한다
  }
  dropNote(noteId)
  if (selectedId.value === noteId) {
    selectedId.value = null
    editTitle.value = ''
    editContent.value = ''
    editBase.value = null
    conflict.value = null
    writeDraft()
  }
}

// 저장하지 않은 편집이 있을 때 창을 닫거나 새로 고치면 브라우저가 확인하게 한다
function onBeforeUnload(ev: BeforeUnloadEvent) {
  if (!dirty.value) return
  writeDraft()
  ev.preventDefault()
  ev.returnValue = ''
}

onMounted(() => {
  window.addEventListener('beforeunload', onBeforeUnload)
})

onBeforeUnmount(() => {
  window.removeEventListener('beforeunload', onBeforeUnload)
  if (draftTimer) clearTimeout(draftTimer)
  // 셸 안에서 다른 페이지로 이동해도 편집 내용이 유지되도록 보관한다
  writeDraft()
})

// 사용자 정보가 늦게 채워져도 목록을 조회한다
watch(user, (v) => {
  if (v && !loaded.value && !loading.value) fetchNotes()
}, { immediate: true })
</script>

<template>
  <div v-if="user" class="h-full flex">
    <!-- 사이드바: 메모 목록 -->
    <div class="w-64 shrink-0 border-r flex flex-col bg-card" style="max-width: 40vw">
      <div class="p-3 border-b flex items-center justify-between">
        <h2 class="font-semibold text-sm">{{ t('title') }}</h2>
        <button
          @click="createNote"
          :disabled="saving"
          :title="t('new')"
          :aria-label="t('new')"
          class="w-7 h-7 rounded-md flex items-center justify-center hover:bg-accent text-muted-foreground hover:text-foreground transition-colors"
        >
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
               stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"
               class="h-4 w-4">
            <line x1="12" y1="5" x2="12" y2="19" />
            <line x1="5" y1="12" x2="19" y2="12" />
          </svg>
        </button>
      </div>
      <div class="flex-1 overflow-auto">
        <div v-if="loading" class="p-4 text-center text-sm text-muted-foreground">
          {{ t('loading') }}
        </div>
        <div v-else-if="loadError" class="p-4 text-center text-sm" role="alert">
          <p class="text-destructive">{{ loadError }}</p>
          <button
            @click="fetchNotes"
            class="mt-2 px-3 py-1 text-xs font-medium rounded-md border hover:bg-accent transition-colors"
          >
            {{ t('retry') }}
          </button>
        </div>
        <div v-else-if="notes.length === 0" class="p-4 text-center text-sm text-muted-foreground">
          {{ t('empty') }}
        </div>
        <template v-else>
          <button
            v-for="note in notes"
            :key="note.id"
            @click="selectNote(note)"
            class="w-full text-left px-3 py-2.5 border-b text-sm transition-colors"
            :class="selectedId === note.id ? 'bg-accent' : 'hover:bg-accent/50'"
          >
            <div class="font-medium truncate">
              <span v-if="selectedId === note.id && dirty" class="text-primary" :title="t('unsaved')">● </span>{{ note.title || t('noTitle') }}
            </div>
            <div class="text-xs text-muted-foreground mt-0.5 truncate">
              {{ note.content?.substring(0, 50) || t('noContent') }}
            </div>
          </button>
        </template>
      </div>
    </div>

    <!-- 편집기 -->
    <div class="flex-1 min-w-0 flex flex-col">
      <div v-if="error || notice" class="px-3 py-2 border-b text-sm flex items-center gap-2"
           :class="error ? 'text-destructive' : 'text-muted-foreground'"
           :role="error ? 'alert' : 'status'">
        <span class="flex-1">{{ error || notice }}</span>
        <button v-if="error" @click="error = ''" class="text-xs underline">{{ t('close') }}</button>
      </div>
      <div v-if="conflict" class="px-3 py-2 border-b text-sm flex flex-wrap items-center gap-2 bg-accent" role="alert">
        <span class="flex-1">{{ t('conflict') }}</span>
        <button @click="takeServerVersion" class="px-2 py-1 text-xs rounded-md border hover:bg-background">{{ t('takeServer') }}</button>
        <button @click="saveNote(true)" :disabled="saving" class="px-2 py-1 text-xs rounded-md border hover:bg-background">{{ t('overwrite') }}</button>
      </div>
      <div v-if="selectedNote" class="flex-1 flex flex-col">
        <div class="p-3 border-b flex items-center gap-2">
          <input autocomplete="off"
            v-model="editTitle"
            :maxlength="TITLE_MAX"
            :placeholder="t('titlePh')"
            class="flex-1 min-w-0 bg-transparent border-none text-lg font-semibold focus:outline-none"
          />
          <button
            v-if="!selectedNote.updated_at"
            @click="saveAsNew"
            :disabled="saving"
            class="shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
          >
            {{ t('saveAsNew') }}
          </button>
          <button
            v-else
            @click="saveNote()"
            :disabled="saving"
            class="shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md bg-primary text-primary-foreground hover:bg-primary/90 transition-colors disabled:opacity-50"
          >
            {{ saving ? t('saving') : (dirty ? t('save') : t('saved')) }}
          </button>
          <button
            @click="deleteNote(selectedNote!.id)"
            class="shrink-0 whitespace-nowrap px-3 py-1.5 text-sm font-medium rounded-md border hover:bg-destructive hover:text-destructive-foreground transition-colors"
          >
            {{ t('remove') }}
          </button>
        </div>
        <textarea autocomplete="off"
          v-model="editContent"
          :placeholder="t('contentPh')"
          class="flex-1 p-4 bg-transparent resize-none focus:outline-none text-sm leading-relaxed"
        />
      </div>
      <div v-else class="flex-1 flex items-center justify-center text-muted-foreground">
        <div class="text-center">
          <svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 24 24" fill="none"
               stroke="currentColor" stroke-width="1.5" stroke-linecap="round" stroke-linejoin="round"
               class="h-12 w-12 mx-auto mb-3 opacity-40">
            <path d="M12 20h9 M16.5 3.5a2.121 2.121 0 0 1 3 3L7 19l-4 1 1-4L16.5 3.5z" />
          </svg>
          <p class="text-sm">{{ t('pick') }}</p>
        </div>
      </div>
    </div>
  </div>
</template>
