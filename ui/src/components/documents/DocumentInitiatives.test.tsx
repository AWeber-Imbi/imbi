import { beforeEach, describe, expect, it, vi } from 'vitest'

import { linkInitiativeDocument } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Document } from '@/types'

import { DocumentInitiatives } from './DocumentInitiatives'

const held = vi.hoisted(() => ({ permissions: new Set<string>() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  linkInitiativeDocument: vi.fn(async () => undefined),
  listInitiatives: vi.fn(async () => [
    { key: 'LEADS', name: 'Sales leads', status: 'active' },
    { key: 'DOCS', name: 'Refresh the docs', status: 'active' },
  ]),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

const document = {
  attached_to: { id: 'p1', kind: 'project', name: 'Web' },
  id: 'd1',
  initiatives: [{ key: 'LEADS', name: 'Sales leads' }],
} as unknown as Document

describe('DocumentInitiatives', () => {
  beforeEach(() => {
    held.permissions = new Set(['initiative:read'])
    vi.mocked(linkInitiativeDocument).mockClear()
  })

  it('links each initiative to its documents tab', () => {
    render(<DocumentInitiatives document={document} orgSlug="acme" />)
    expect(screen.getByRole('link', { name: 'Sales leads' })).toHaveAttribute(
      'href',
      '/initiatives/LEADS/documents/d1',
    )
    expect(screen.queryByRole('combobox')).not.toBeInTheDocument()
  })

  it('links the document to an initiative it is not on', async () => {
    held.permissions.add('initiative:write')
    render(<DocumentInitiatives document={document} orgSlug="acme" />)
    fireEvent.click(screen.getByRole('combobox'))
    expect(
      await screen.findByText('Refresh the docs (DOCS)'),
    ).toBeInTheDocument()
    expect(screen.queryByText('Sales leads (LEADS)')).not.toBeInTheDocument()
    fireEvent.click(screen.getByText('Refresh the docs (DOCS)'))
    await waitFor(() =>
      expect(linkInitiativeDocument).toHaveBeenCalledWith('acme', 'DOCS', 'd1'),
    )
  })
})
