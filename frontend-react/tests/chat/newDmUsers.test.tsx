// 새 DM 창 — 채팅을 시작한 후 승인된 사용자도 상대 목록에 표시한다
import { it, expect, vi } from 'vitest'
import { render, screen } from '@testing-library/react'
import { createMemoryRouter, RouterProvider } from 'react-router'
import { ChatNewDmDialog } from '~/components/chat/ChatCategoryDialogs'
import { chatStore } from '~/composables/useChat'

it('창을 열 때 사용자 목록을 다시 조회한다', async () => {
  const person = (id: string, name: string) => ({ id, username: id, display_name: name, avatar_url: null })
  chatStore.setState({ allUsers: [person('old', '기존 사용자')] as any })
  vi.stubGlobal('fetch', vi.fn(async () => new Response(JSON.stringify([person('old', '기존 사용자'), person('new', '새로 승인된 사용자')]), { status: 200, headers: { 'content-type': 'application/json' } })))
  render(<RouterProvider router={createMemoryRouter([{ path: '/', element: <ChatNewDmDialog onClose={() => {}} /> }])} />)
  expect(await screen.findByText('새로 승인된 사용자')).toBeTruthy()
})
