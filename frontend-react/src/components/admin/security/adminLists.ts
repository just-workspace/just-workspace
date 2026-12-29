/** 보안 화면의 선택 목록 — 그룹과 비상 계정으로 지정할 수 있는 로컬 관리자. 조회하지 못하면 저장된 값만 표시한다. */
import { useEffect, useState } from 'react'
import { $fetch } from '~/lib/api'
import type { PickOption } from './MultiPick'

export function useGroupOptions(): PickOption[] {
  const [groups, setGroups] = useState<PickOption[]>([])
  useEffect(() => {
    $fetch<{ groups: { id: string; name: string }[] }>('/api/admin/groups')
      .then(r => setGroups((r.groups ?? []).map(g => ({ value: g.id, label: g.name })))).catch(() => {})
  }, [])
  return groups
}

export function useLocalAdminOptions(): PickOption[] {
  const [admins, setAdmins] = useState<PickOption[]>([])
  useEffect(() => {
    $fetch<{ users: { username: string; display_name?: string | null; auth_source?: string }[] }>('/api/admin/users', { params: { role: 'admin', status: 'active', page: 1, size: 200 } })
      .then(r => setAdmins((r.users ?? []).filter(u => (u.auth_source || 'local') === 'local')
        .map(u => ({ value: u.username, label: u.display_name ? `${u.username} (${u.display_name})` : u.username })))).catch(() => {})
  }, [])
  return admins
}
