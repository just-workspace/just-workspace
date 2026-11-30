/**
 * 모델 피커 내용:
 *  묶음 머리(11/600 · 0.08em, 10 14 4) — "기본 모델" · 관리자가 등록한 연결마다 한 묶음(연결 이름) · "내 API 키"
 *  · 옵션 min 48(이름 600 + 설명 12 muted · 선택 ✓ primary) · 선 아래 "이 대화에서 사용할 도구" + 행 40(이름 + 스위치).
 * 모델·도구 이름은 서버 응답(/api/ai/status 의 model_groups · personal_model)을 그대로 표시한다.
 * 선택하면 이 대화의 모델이 변경된다(새 대화면 첫 질문에 적용). 선택 값은 "<연결 id>:<모델 id>" | "personal" | ""(기본 모델).
 * 서버가 model_groups 를 반환하지 않으면(이전 서버) 현재 사용 중인 모델만 표시한다.
 * 도구는 대화별 활성화/비활성화 하나뿐이므로 묶음 스위치가 함께 연동된다(백엔드 갭).
 */
import { cn } from '~/lib/utils'
import { useI18n } from '~/i18n'
import { navigateTo } from '~/lib/router'
import { useAiLabels } from '~/composables/useAiLabels'
import { UiIcon } from '~/components/ui/Icon'
import { UiSwitch } from '~/components/ui/Switch'
import type { AiStatus } from '~/utils/aiAssist'

export interface AiModelPickerProps {
  /** /api/ai/status 응답 */
  status: AiStatus
  /** 이 대화의 도구 활성화 여부 */
  toolsEnabled: boolean
  /** 이 대화(새 대화면 전송 시)에 선택한 모델 참조. "" = 기본 모델 */
  selectedRef?: string
  /** 루트에 추가할 클래스 */
  className?: string
  /** 도구 활성화/비활성화 */
  onToggleTools?: (on: boolean) => void
  /** 모델 선택 */
  onSelectModel?: (ref: string) => void
  /** 닫기(개인 키 설정으로 이동 시) */
  onClose?: () => void
}

/** 상태 응답에서 모델 참조의 표시 이름 — 없으면 null */
export function aiModelLabel(status: AiStatus | null | undefined, ref: string): string | null {
  if (!status) return null
  if (ref === 'personal') return status.personal_model?.model || null
  for (const g of status.model_groups ?? []) {
    const m = g.models.find(x => x.ref === ref)
    if (m) return m.label || m.id
  }
  return null
}

/** 상태 응답에서 모델 참조의 외부 모델 여부 */
export function aiModelExternal(status: AiStatus | null | undefined, ref: string): boolean | null {
  if (!status) return null
  if (ref === 'personal') return status.personal_model ? !!status.personal_model.external : null
  for (const g of status.model_groups ?? []) {
    const m = g.models.find(x => x.ref === ref)
    if (m) return !!m.external
  }
  return null
}

export function AiModelPicker({ status, toolsEnabled, selectedRef, className, onToggleTools, onSelectModel, onClose }: AiModelPickerProps) {
  const { t } = useI18n()
  const { labelledGroups } = useAiLabels()

  const personal = !!status.using_personal
  const toolGroups = labelledGroups(status.tools ?? [])
  const groups = status.model_groups
  const selected = selectedRef ?? status.selected_ref ?? ''
  const defaultName = aiModelLabel(status, status.default_ref || '') || status.workspace_model || ''

  function goPersonal() {
    onClose?.()
    void navigateTo('/settings/ai')
  }

  const head = 'px-3.5 pb-1 pt-2.5 text-[11px] font-semibold tracking-[0.08em] text-muted-foreground'
  const optCls = 'flex min-h-12 w-full items-center gap-2.5 px-3.5 text-left hover:bg-accent/40 focus-visible:bg-accent/40 focus-visible:outline-hidden'

  function option(key: string, ref: string, name: string, desc: string, isSel: boolean) {
    return (
      <button key={key} type="button" role="option" aria-selected={isSel} data-ref={ref} className={optCls} onClick={() => onSelectModel?.(ref)}>
        <div className="min-w-0 flex-1">
          <div className="truncate font-semibold text-foreground">{name}</div>
          <div className="truncate text-xs text-muted-foreground">{desc}</div>
        </div>
        {isSel && <UiIcon name="check" className="h-[15px] w-[15px] shrink-0 text-primary" />}
      </button>
    )
  }

  const personalGroup = status.allow_user_keys && (
    <div role="group" aria-label={t('ai.picker.personal')}>
      <div className={head} aria-hidden="true">{t('ai.picker.personal')}</div>
      {(groups && status.personal_model?.configured && !status.personal_model.blocked) ? (
        option('personal', 'personal', status.personal_model.model || t('ai.picker.personal'), t('ai.picker.personalDesc'), selected === 'personal')
      ) : personal ? (
        <div role="option" aria-selected="true" className="flex min-h-12 items-center gap-2.5 px-3.5">
          <div className="min-w-0 flex-1">
            <div className="truncate font-semibold text-foreground">{status.model}</div>
            <div className="text-xs text-muted-foreground">{t('ai.picker.personalDesc')}</div>
          </div>
          <UiIcon name="check" className="h-[15px] w-[15px] shrink-0 text-primary" />
        </div>
      ) : (
        <button type="button" role="option" aria-selected="false" className={optCls} onClick={goPersonal}>
          <div className="min-w-0 flex-1">
            <div className="font-semibold text-foreground">{t('ai.picker.personalEmpty')}</div>
            <div className="text-xs text-muted-foreground">{t('ai.picker.personalSetup')}</div>
          </div>
        </button>
      )}
    </div>
  )

  return (
    <div className={cn('text-[13px]', className)}>
      <div role="listbox" aria-label={t('ai.picker.label')} className={groups ? 'max-h-[min(60vh,420px)] overflow-y-auto' : undefined}>
        {groups ? (
          <>
            {/* 기본 모델 — 별도로 선택하지 않은 대화(설정 › AI 기본 모델 → 관리자 기본) */}
            <div role="group" aria-label={t('ai.picker.useDefault')}>
              {option('default', '', t('ai.picker.useDefault'), defaultName ? `${defaultName} · ${t('ai.picker.useDefaultDesc')}` : t('ai.picker.useDefaultDesc'), selected === '')}
            </div>
            {groups.map(g => (
              <div key={g.connection_id} role="group" aria-label={g.name}>
                <div className={head} aria-hidden="true">{g.name}</div>
                {g.models.map(m => option(m.ref, m.ref, m.label || m.id,
                  [m.external ? t('ai.picker.wsExternal') : t('ai.picker.wsLocal'), m.is_default ? t('ai.picker.defaultTag') : ''].filter(Boolean).join(' · '),
                  selected === m.ref))}
              </div>
            ))}
            {personalGroup}
          </>
        ) : (
          <>
            <div role="group" aria-label={t('ai.picker.workspace')}>
              <div className={head} aria-hidden="true">{t('ai.picker.workspace')}</div>
              <div role="option" aria-selected={!personal} aria-disabled={personal} className={cn('flex min-h-12 items-center gap-2.5 px-3.5', personal ? 'opacity-60' : '')}>
                <div className="min-w-0 flex-1">
                  <div className="truncate font-semibold text-foreground">{(personal ? status.workspace_model : status.model) || t('ai.picker.workspace')}</div>
                  <div className="text-xs text-muted-foreground">{personal ? t('ai.picker.wsShared') : status.external ? t('ai.picker.wsExternal') : t('ai.picker.wsLocal')}</div>
                </div>
                {!personal && <UiIcon name="check" className="h-[15px] w-[15px] shrink-0 text-primary" />}
              </div>
            </div>
            {personalGroup}
          </>
        )}
      </div>

      <div className="border-t border-border px-3.5 pb-1 pt-2.5 text-[11px] font-semibold tracking-[0.08em] text-muted-foreground">{t('ai.picker.tools')}</div>
      {toolGroups.map(g => (
        <div key={g.key} className="flex h-10 items-center gap-2.5 px-3.5">
          <span className="flex-1 truncate text-foreground">{g.label}</span>
          <UiSwitch modelValue={toolsEnabled} ariaLabel={g.label} className="min-h-0" onUpdateModelValue={(v: boolean) => onToggleTools?.(v)} />
        </div>
      ))}
      {!toolGroups.length && <p className="px-3.5 pb-3 pt-1 text-xs text-muted-foreground">{t('ai.picker.noTools')}</p>}
    </div>
  )
}

export default AiModelPicker
