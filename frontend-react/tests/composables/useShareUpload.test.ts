import { expect, it, vi } from 'vitest'
import { shareUpload } from '~/composables/useShareUpload'

const request = vi.hoisted(() => vi.fn())
vi.mock('~/lib/api', () => ({ $fetch: request }))

it.each(['게시판 첨부', '위키 첨부'])('%s 동명 파일을 동시에 올려도 원래 이름과 각 링크의 내용을 유지한다', async folder => {
  const files = new Map<string, File>()
  const links = new Map<string, string>()
  request.mockImplementation(async (url, opts) => {
    if (url === '/api/files/upload') {
      const file = opts.body.get('file') as File
      const path = `${opts.params.path}/${file.name}`
      files.set(path, file)
      return { path, name: file.name, size: file.size }
    }
    expect(url).toBe('/api/files/share')
    const link = `/share/${links.size}`
    links.set(link, opts.body.path)
    return { url: link }
  })
  const uploads = await Promise.all(['첫 파일', '다음 파일'].map(s => shareUpload(new File([s], '사진.png'), folder)))
  expect(uploads[0].path).not.toBe(uploads[1].path)
  for (const up of uploads) {
    expect(up.name).toBe('사진.png')
    expect(up.path.startsWith(`my/${folder}/`)).toBe(true)
    expect(links.get(up.url)).toBe(up.path)
  }
  expect(await Promise.all(uploads.map(up => files.get(links.get(up.url)!)!.text()))).toEqual(['첫 파일', '다음 파일'])
})
