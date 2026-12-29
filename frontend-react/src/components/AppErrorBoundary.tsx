/**
 * 렌더 오류 경계.
 * 오류를 콘솔에 기록하고 토스트로 표시한다. 경계 내부 영역에는 오류 타일([다시 시도]·[홈으로])을 렌더링한다 —
 * 이전에는 영역을 비워 두기만 하여 빈 화면에 토스트 하나만 남았고, 셸에서 발생하면 메뉴도 없어 새로고침 외에 방법이 없었다.
 * 오류마다 요청 번호(500 화면과 동일한 형식)를 생성하여 타일 아래에 표시하고, 같은 번호로 서버 로그([client-error])에 기록한다.
 * 페이지 렌더 오류는 본 경계가 라우터의 errorElement 보다 먼저 처리하므로, 여기서 전송하지 않으면 기록이 남지 않는다.
 * 주소(경로·쿼리)가 변경되면 경계를 초기화한다 — resetKey. 원문 오류 메시지는 콘솔에만 기록한다(사용자에게는 본 프로젝트 문구 표시).
 *
 *   scope="app"    → 문구 error.unexpectedError (앱 루트)
 *   scope="layout" → 문구 error.renderError (기본 레이아웃)
 */
import { Component, type ErrorInfo, type ReactNode } from 'react'
import { useLocation } from 'react-router'
import { i18n } from '~/i18n'
import { addToast } from '~/composables/useToast'
import { clientRequestId, reportClientError } from '~/lib/clientErrorReport'
import { UiErrorTile } from '~/components/ui/ErrorTile'
import { UiInput } from '~/components/ui/Input'

interface Props { scope: 'app' | 'layout'; children: ReactNode; resetKey?: string }
interface State { failed: boolean; requestId: string }

class Boundary extends Component<Props, State> {
  override state: State = { failed: false, requestId: '' }

  static getDerivedStateFromError(): State {
    return { failed: true, requestId: clientRequestId() }
  }

  override componentDidCatch(err: Error, info: ErrorInfo) {
    const id = this.state.requestId
    // 스택만으로는 어느 화면인지 구분하기 어려우므로 컴포넌트 위치를 함께 전송한다
    const stack = [err?.stack, info?.componentStack].filter(Boolean).join('\n--- component stack ---')
    reportClientError(id, { message: err?.message || String(err), stack })
    if (this.props.scope === 'app') {
      console.error(`[Global Error Boundary] [req ${id}]`, err)
      addToast('error', i18n.t('error.unexpectedError'))
    } else {
      console.error(`[Layout Error] [req ${id}]`, err)
      addToast('error', i18n.t('error.renderError'))
    }
  }

  override componentDidUpdate(prev: Props) {
    if (this.state.failed && prev.resetKey !== this.props.resetKey) this.setState({ failed: false, requestId: '' })
  }

  override render() {
    if (!this.state.failed) return this.props.children
    const app = this.props.scope === 'app'
    return (
      <div className="flex flex-1 flex-col">
        <UiErrorTile
          placement="page"
          title={i18n.t(app ? 'error.unexpectedError' : 'error.renderError')}
          onRetry={() => this.setState({ failed: false, requestId: '' })}
          secondaryLabel={i18n.t('error.goHome')}
          // 셸 전체가 중단되었을 수 있으므로 라우터 이동이 아닌 전체 재로드를 수행한다
          onSecondary={() => { window.location.assign('/') }}
        />
        <div className="mx-auto w-full max-w-[280px] px-6 pb-6" data-testid="error-request-id">
          <UiInput readonly mono label={i18n.t('error.500.requestId')} modelValue={this.state.requestId} />
        </div>
      </div>
    )
  }
}

export function AppErrorBoundary({ scope, children }: { scope: 'app' | 'layout'; children: ReactNode }) {
  const loc = useLocation()
  return <Boundary scope={scope} resetKey={loc.pathname + loc.search}>{children}</Boundary>
}
