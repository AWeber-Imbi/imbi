import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  deleteMemoryFile,
  revertMemoryRevision,
  writeMemoryFile,
} from '@/api/memory'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { MemoryPanel } from './MemoryPanel'

const FILE = {
  author: 'ada@example.com',
  content: '---\ntype: note\ndescription: Releases\n---\n\nShip on Tuesdays.\n',
  description: 'Releases',
  line_trust: [],
  path: 'projects/web/releases.md',
  source: { kind: 'person' },
  stale: false,
  stale_after: null,
  tags: [],
  title: 'Releases',
  trust: 'external',
  type: 'note',
  updated_at: '2026-12-18T10:00:00Z',
  version: 2,
}

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/memory', () => ({
  deleteMemoryFile: vi.fn(),
  listMemory: vi.fn(async () => ({
    files: [FILE],
    index: '* [Releases](releases.md)',
  })),
  listMemoryRevisions: vi.fn(async () => [
    {
      at: '2026-12-18T10:00:00Z',
      author: 'agent:triage',
      deleted: false,
      diff: '@@ -1 +1 @@\n-Ship on Mondays.\n+Ship on Tuesdays.',
      source: { kind: 'agent', ticket: 'T-1' },
      trust: 'agent',
      version: 2,
    },
  ]),
  readMemoryFile: vi.fn(async () => FILE),
  revertMemoryRevision: vi.fn(async () => FILE),
  writeMemoryFile: vi.fn(async () => FILE),
}))

let canWrite = true
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => canWrite,
}))

const open = (search: string) =>
  window.history.pushState({}, '', `/projects/web/memory${search}`)

describe('MemoryPanel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    canWrite = true
  })

  it('opens the file in the URL and marks outside text', async () => {
    canWrite = false
    open('?file=projects/web/releases.md')
    render(<MemoryPanel folder="projects/web/" />)
    expect(await screen.findByText('Ship on Tuesdays.')).toBeInTheDocument()
    expect(screen.getAllByText('Outside Imbi').length).toBeGreaterThan(0)
    expect(screen.queryByRole('button', { name: /Edit/ })).toBeNull()
  })

  it('opens an index link in the panel', async () => {
    open('')
    render(<MemoryPanel folder="projects/web/" />)
    fireEvent.click(await screen.findByRole('link', { name: 'Releases' }))
    expect(await screen.findByText('Ship on Tuesdays.')).toBeInTheDocument()
    expect(window.location.search).toContain('releases.md')
  })

  it('saves an edit with the version that it read', async () => {
    open('?file=projects/web/releases.md&view=edit')
    render(<MemoryPanel folder="projects/web/" />)
    const box = await screen.findByRole('textbox', { name: 'Content' })
    fireEvent.change(box, { target: { value: 'New text' } })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(writeMemoryFile).toHaveBeenCalledWith(
        'acme',
        'projects/web/releases.md',
        'New text',
        2,
      ),
    )
  })

  it('opens the history after a delete, for the Undo', async () => {
    open('?file=projects/web/releases.md')
    render(<MemoryPanel folder="projects/web/" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Delete file' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Delete' }))
    await waitFor(() => expect(window.location.search).toContain('history'))
    expect(deleteMemoryFile).toHaveBeenCalledWith(
      'acme',
      'projects/web/releases.md',
    )
    expect(window.location.search).toContain('releases.md')
  })

  it('undoes one edit from the history', async () => {
    open('?file=projects/web/releases.md&view=history')
    render(<MemoryPanel folder="projects/web/" />)
    expect(await screen.findByText('+Ship on Tuesdays.')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Undo' }))
    await waitFor(() =>
      expect(revertMemoryRevision).toHaveBeenCalledWith(
        'acme',
        'projects/web/releases.md',
        2,
      ),
    )
  })
})
