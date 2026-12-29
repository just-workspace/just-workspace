/** /admin — 개요(/admin/dashboard)로 이동한다. 이전 모바일의 메뉴 목록은 개요의 묶음 카드가 대신한다. */
import { Navigate } from 'react-router'

export default function AdminIndexPage() {
  return <Navigate to="/admin/dashboard" replace />
}
