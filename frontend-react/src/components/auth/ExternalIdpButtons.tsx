/**
 * 로그인 화면의 외부 IdP 버튼. 등록된 IdP 가 없으면 표시하지 않는다.
 * 번들 앱은 출처가 달라 콜백이 설정하는 세션 쿠키를 사용할 수 없으므로 표시하지 않는다.
 */
import { UiButton } from '~/components/ui/Button'
import { hardNav } from '~/lib/hardNav'
import { isBundledApp } from '~/lib/runtimeConfig'

export interface ExternalIdpButtonsProps {
  idps: { id: string; name: string }[]
  /** 로그인 후 이동할 경로 */
  redirect: string
  remember: boolean
  /** IdP 의 기존 세션을 사용하지 않고 다시 인증하게 한다(연동 앱이 재로그인을 요구한 경우) */
  reauth: boolean
}

export function ExternalIdpButtons({ idps, redirect, remember, reauth }: ExternalIdpButtonsProps) {
  if (!idps.length || isBundledApp()) return null
  return (
    <div className="flex flex-col gap-2">
      {idps.map((p) => {
        const qs = new URLSearchParams({ redirect, ...(remember && { remember: '1' }), ...(reauth && { reauth: '1' }) })
        return <UiButton key={p.id} variant="outline" size="lg" icon="external-link" className="w-full font-semibold" onClick={() => hardNav.go(`/api/auth/idp/${encodeURIComponent(p.id)}/start?${qs}`)}>{p.name}</UiButton>
      })}
    </div>
  )
}
