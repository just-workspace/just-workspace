/**
 * Git 계정 연결 모달(관리 › 사람·권한 › 사용자 ⋮ › Git 계정 연결).
 * 워크스페이스 사용자와 Gitea 계정의 연결은 사용자명이 아니라 명시 연결 또는 OIDC 자동 가입 계정으로만 정한다
 * (backend app/git/identity.py). 기존 Gitea 계정을 나중에 SSO 로 연결한 경우 등 자동으로 판정되지 않는 계정은
 * 여기서 Gitea 계정 이름을 지정한다.
 * GET/PUT /api/admin/users/{id}/gitea
 */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { UiModal } from '~/components/ui/Modal'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiInput } from '~/components/ui/Input'
import { UiButton } from '~/components/ui/Button'

export interface AdminUserGitModalProps {
  user: { id: string; username: string; display_name?: string | null }
  onClose?: () => void
}

interface GiteaLinkState {
  gitea_configured: boolean
  gitea_login: string | null
  resolved: string | null
  via: 'explicit' | 'oidc' | null
  error: string | null
  /** 관리 토큰(GITEA_TOKEN)에 빠진 범위 — 비어 있지 않으면 연결 판정·정지 반영이 동작하지 않는다 */
  token_scopes_missing?: string[]
  scope_warning?: string | null
}

export function AdminUserGitModal({ user, onClose }: AdminUserGitModalProps) {
  const { t } = useI18n()
  const [state, setState] = useState<GiteaLinkState | null>(null)
  const [loading, setLoading] = useState(true)
  const [loadError, setLoadError] = useState('')
  const [login, setLogin] = useState('')
  const [busy, setBusy] = useState(false)
  const [error, setError] = useState('')
  const name = user.display_name || user.username

  async function load() {
    setLoading(true); setLoadError('')
    try {
      const s = await $fetch<GiteaLinkState>(`/api/admin/users/${user.id}/gitea`)
      setState(s)
      setLogin(s.gitea_login || '')
    } catch (e: any) {
      setLoadError(e?.data?.detail || t('admin.users.git.loadError'))
    } finally { setLoading(false) }
  }
  // eslint-disable-next-line react-hooks/exhaustive-deps
  useEffect(() => { void load() }, [])

  async function save(next: string | null) {
    setBusy(true); setError('')
    try {
      const s = await $fetch<GiteaLinkState>(`/api/admin/users/${user.id}/gitea`, { method: 'PUT', body: { login: next } })
      setState(s)
      setLogin(s.gitea_login || '')
      addToast('success', t('admin.users.git.saved'))
    } catch (e: any) {
      const d = e?.data?.detail
      setError(typeof d === 'string' ? d : t('admin.users.git.saveFailed'))
    } finally { setBusy(false) }
  }

  const viaLabel = state?.via === 'explicit'
    ? t('admin.users.git.viaExplicit')
    : state?.via === 'oidc'
      ? t('admin.users.git.viaOidc')
      : ''
  const dirty = (login.trim() || null) !== (state?.gitea_login || null)

  const footer = (
    <>
      <UiButton variant="outline" size="sm" onClick={() => onClose?.()}>{t('common.close')}</UiButton>
      {state?.gitea_configured && state.gitea_login && (
        <UiButton variant="outline" size="sm" disabled={busy} onClick={() => { void save(null) }}>
          {t('admin.users.git.unlink')}
        </UiButton>
      )}
      {state?.gitea_configured && (
        <UiButton size="sm" disabled={busy || !dirty || !login.trim()} onClick={() => { void save(login.trim()) }}>
          {busy ? t('common.processing') : t('common.save')}
        </UiButton>
      )}
    </>
  )

  return (
    <UiModal title={t('admin.users.git.title', { name })} size="480" onClose={() => onClose?.()} footer={footer}>
      {loading
        ? <UiSkeleton preset="list" rows={2} />
        : loadError
          ? <UiErrorTile placement="panel" title={loadError} onRetry={load} />
          : state
            ? (
              <div className="flex flex-col gap-4 text-[13px]">
                {!state.gitea_configured
                  ? <UiErrorTile title={t('admin.users.git.notConfigured')} noRetry />
                  : (
                    <>
                      {state.scope_warning && <UiErrorTile title={state.scope_warning} noRetry />}
                      <p className="text-muted-foreground">
                        {t('admin.users.git.lead')}
                      </p>
                      <div className="flex flex-col gap-1 rounded-md border border-border bg-muted/40 px-3.5 py-3">
                        <span className="text-xs font-semibold text-muted-foreground">{t('admin.users.git.current')}</span>
                        {state.resolved
                          ? <span className="font-mono text-foreground">{state.resolved}{viaLabel && <span className="ml-2 font-sans text-xs text-muted-foreground">({viaLabel})</span>}</span>
                          : <span className="text-muted-foreground">{t('admin.users.git.none')}</span>}
                        {state.error && <span className="text-xs text-warning">{state.error}</span>}
                      </div>
                      <UiInput
                        modelValue={login}
                        onUpdateModelValue={setLogin}
                        label={t('admin.users.git.loginLabel')}
                        hint={t('admin.users.git.loginHint')}
                        placeholder="gitea-login"
                        autocomplete="off"
                        autoCapitalize="none"
                        spellCheck={false}
                        mono
                      />
                      {error && <UiErrorTile title={error} noRetry />}
                    </>
                  )}
              </div>
            )
            : null}
    </UiModal>
  )
}

export default AdminUserGitModal
