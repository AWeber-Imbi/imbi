import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'
import type { Document } from '@/types'

import { DocumentsIndexTable } from './DocumentsIndexTable'

function doc(
  id: string,
  title: string,
  kind: 'project' | 'project_type' | 'user',
): Document {
  return {
    attached_to: { id, kind, name: `${title} home` },
    comment_count: 0,
    content: '',
    created_at: '2026-12-01T00:00:00Z',
    created_by: `${id}@example.com`,
    id,
    is_pinned: false,
    like_count: 0,
    liked_by_me: false,
    name: title,
    tags: [],
    title,
    version: 1,
  } as Document
}

const documents = [
  doc('1', 'Bravo', 'project'),
  doc('2', 'Alpha', 'user'),
  doc('3', 'Charlie', 'project_type'),
]

function titles() {
  return screen
    .getAllByText(/^(Alpha|Bravo|Charlie)$/)
    .map((e) => e.textContent)
}

describe('DocumentsIndexTable', () => {
  it('sorts by document title in both directions', async () => {
    render(
      <DocumentsIndexTable
        documents={documents}
        onOpen={vi.fn()}
        onTogglePin={vi.fn()}
      />,
    )
    expect(titles()).toEqual(['Bravo', 'Alpha', 'Charlie'])

    await userEvent.click(screen.getByRole('button', { name: /Document/ }))
    expect(titles()).toEqual(['Alpha', 'Bravo', 'Charlie'])

    await userEvent.click(screen.getByRole('button', { name: /Document/ }))
    expect(titles()).toEqual(['Charlie', 'Bravo', 'Alpha'])
  })

  it('filters by attachment kind', async () => {
    render(
      <DocumentsIndexTable
        documents={documents}
        onOpen={vi.fn()}
        onTogglePin={vi.fn()}
      />,
    )
    await userEvent.click(
      screen.getByRole('button', { name: 'Filter by Attached to' }),
    )
    await userEvent.click(screen.getByLabelText(/Personal/))

    expect(screen.getByText('Alpha')).toBeInTheDocument()
    expect(screen.queryByText('Bravo')).not.toBeInTheDocument()
    expect(screen.queryByText('Charlie')).not.toBeInTheDocument()
  })
})
