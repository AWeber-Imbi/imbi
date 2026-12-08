import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { render, screen } from '@/test/utils'
import type { Document } from '@/types'

import {
  DocumentsIndexTable,
  OPTIONAL_DOCUMENT_COLUMNS,
} from './DocumentsIndexTable'

vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

function doc(
  id: string,
  title: string,
  kind: 'project' | 'project_type' | 'user',
  tags: string[] = [],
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
    tags: tags.map((t) => ({ name: t, slug: t.toLowerCase() })),
    title,
    version: 1,
  } as Document
}

const documents = [
  doc('1', 'Bravo', 'project', ['Runbook']),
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
        hidden={[]}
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
        hidden={[]}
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

  it('filters by tag', async () => {
    render(
      <DocumentsIndexTable
        documents={documents}
        hidden={[]}
        onTogglePin={vi.fn()}
      />,
    )
    await userEvent.click(
      screen.getByRole('button', { name: 'Filter by Tags' }),
    )
    await userEvent.click(screen.getByLabelText(/Runbook/))

    expect(screen.getByText('Bravo')).toBeInTheDocument()
    expect(screen.queryByText('Alpha')).not.toBeInTheDocument()
  })

  it('filters by author', async () => {
    render(
      <DocumentsIndexTable
        documents={documents}
        hidden={[]}
        onTogglePin={vi.fn()}
      />,
    )
    await userEvent.click(
      screen.getByRole('button', { name: 'Filter by Author' }),
    )
    await userEvent.click(screen.getByLabelText(/^3/))

    expect(screen.getByText('Charlie')).toBeInTheDocument()
    expect(screen.queryByText('Alpha')).not.toBeInTheDocument()
  })

  it('opens a document from its row', () => {
    render(
      <DocumentsIndexTable
        documents={documents}
        hidden={[]}
        onTogglePin={vi.fn()}
      />,
    )
    expect(
      screen.getAllByRole('link').map((a) => a.getAttribute('href')),
    ).toContain('/documents/2')
  })

  it('hides a column from the column picker and remembers it', async () => {
    function Harness() {
      const [hidden, setHidden] = useHiddenColumns('documents')
      return (
        <>
          <ColumnPicker
            columns={OPTIONAL_DOCUMENT_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
          <DocumentsIndexTable
            documents={documents}
            hidden={hidden}
            onTogglePin={vi.fn()}
          />
        </>
      )
    }
    render(<Harness />)
    expect(
      screen.getByRole('columnheader', { name: /Tags/ }),
    ).toBeInTheDocument()
    await userEvent.click(screen.getByRole('button', { name: 'Columns' }))
    await userEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Tags' }),
    )
    expect(
      screen.queryByRole('columnheader', { name: /Tags/ }),
    ).not.toBeInTheDocument()
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.documents',
      '["tags"]',
    )
  })
})
