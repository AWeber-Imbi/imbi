import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'
import type { Document } from '@/types'

import { DocumentRowTail } from './DocumentRowCells'

const document = {
  created_at: '2026-12-01T00:00:00Z',
  created_by: 'ana@example.com',
  id: 'd1',
  is_pinned: false,
  tags: [],
} as unknown as Document

describe('DocumentRowTail', () => {
  it('pins and opens without the click reaching the row', async () => {
    const onOpen = vi.fn()
    const onTogglePin = vi.fn()
    const onRow = vi.fn()
    render(
      <div onClick={onRow}>
        <DocumentRowTail
          document={document}
          onOpen={onOpen}
          onTogglePin={onTogglePin}
          showAuthor={false}
        />
      </div>,
    )
    await userEvent.click(screen.getByRole('button', { name: 'Pin document' }))
    expect(onTogglePin).toHaveBeenCalledWith(document)
    await userEvent.click(screen.getByRole('button', { name: 'Open document' }))
    expect(onOpen).toHaveBeenCalledWith('d1')
    expect(onRow).not.toHaveBeenCalled()
  })
})
