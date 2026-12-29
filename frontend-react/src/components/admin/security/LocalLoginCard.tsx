/** 관리 › 로그인·보안 › 로그인 정책의 비밀번호 로그인 차단과 비상 계정. 변경은 즉시 저장하며, 저장할 수 없는 사유는 서버의 문구를 표시한다. */
import { useEffect, useState } from 'react'
import { useI18n } from '~/i18n'
import { $fetch } from '~/lib/api'
import { addToast } from '~/composables/useToast'
import { SettingsCard } from '~/components/settings/SettingsCard'
import { UiCallout } from '~/components/ui/Callout'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiSkeleton } from '~/components/ui/Skeleton'
import { UiSwitch } from '~/components/ui/Switch'
import { errorDetail } from '~/components/auth/mfaMessages'
import { MultiPick } from './MultiPick'
import { useLocalAdminOptions } from './adminLists'

interface LocalLogin { disabled: boolean; break_glass: string[]; break_glass_unusable: string[] }
const LOCAL_LOGIN = '/api/admin/auth/local-login'

export function LocalLoginCard() {
  const { t } = useI18n()
  const admins = useLocalAdminOptions()
  const [state, setState] = useState<LocalLogin | null>(null)
  const [error, setError] = useState(false)
  async function load() {
    setError(false)
    try { setState(await $fetch<LocalLogin>(LOCAL_LOGIN)) } catch { setError(true) }
  }
  useEffect(() => { void load() }, [])
  async function put(body: Partial<LocalLogin>) {
    try { setState(await $fetch<LocalLogin>(LOCAL_LOGIN, { method: 'PUT', body })); addToast('success', t('settingsCard.saved')) }
    catch (e) { addToast('error', errorDetail(e) || t('admin.localLogin.saveFailed')) }
  }
  return (
    <SettingsCard title={t('admin.localLogin.title')} description={t('admin.localLogin.desc')}>
      {error ? <UiErrorTile placement="card" title={t('admin.localLogin.loadError')} onRetry={() => void load()} /> : !state ? <UiSkeleton preset="list" rows={2} /> : (
        <div className="flex flex-col gap-4">
          <div className="flex flex-col gap-2">
            <span className="text-xs font-semibold text-muted-foreground">{t('admin.duo.breakGlass')}</span>
            <MultiPick label={t('admin.duo.breakGlassAdd')} icon="lock" options={admins} value={state.break_glass} onChange={v => void put({ break_glass: v })} />
            <span className="text-xs text-muted-foreground [word-break:keep-all]">{t('admin.localLogin.glassHint')}</span>
            {state.break_glass_unusable.length > 0 && <UiCallout tone="warning">{t('admin.localLogin.glassUnusable', { names: state.break_glass_unusable.join(', ') })}</UiCallout>}
          </div>
          <UiSwitch modelValue={state.disabled} onUpdateModelValue={v => void put({ disabled: v })} label={t('admin.localLogin.disable')} description={t('admin.localLogin.disableDesc')} />
          {state.disabled && <UiCallout tone="info">{t('admin.localLogin.rescue')} <code className="break-all font-mono text-xs">python -m app.cli auth-rescue --local-login-on</code></UiCallout>}
        </div>
      )}
    </SettingsCard>
  )
}
