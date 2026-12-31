import { describe, expect, it } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { TicketPanel } from '../TicketPanel'

describe('TicketPanel', () => {
  it('collapses and expands on a header click and keeps a draft', () => {
    render(
      <TicketPanel actions={<button>Edit</button>} title="Description">
        <textarea aria-label="Draft" />
      </TicketPanel>,
    )
    const header = screen.getByRole('button', { name: 'Description' })
    const draft = screen.getByRole('textbox', { name: 'Draft' })
    expect(header).toHaveAttribute('aria-expanded', 'true')
    expect(draft).toBeVisible()
    fireEvent.change(draft, { target: { value: 'unsaved' } })

    fireEvent.click(header)
    expect(header).toHaveAttribute('aria-expanded', 'false')
    expect(draft).not.toBeVisible()
    expect(screen.queryByRole('button', { name: 'Edit' })).toBeNull()

    fireEvent.click(header)
    expect(draft).toBeVisible()
    expect(draft).toHaveValue('unsaved')
    expect(screen.getByRole('button', { name: 'Edit' })).toBeVisible()
  })

  it('clips its content only when asked, so that menus can overflow', () => {
    const { rerender } = render(<TicketPanel title="Labels">body</TicketPanel>)
    const card = screen.getByText('body').closest('.rounded-lg')
    expect(card).not.toHaveClass('overflow-hidden')
    rerender(
      <TicketPanel clip title="Labels">
        body
      </TicketPanel>,
    )
    expect(card).toHaveClass('overflow-hidden')
  })

  it('does not collapse on an action click', () => {
    render(
      <TicketPanel actions={<button>Edit</button>} title="Description">
        body
      </TicketPanel>,
    )
    fireEvent.click(screen.getByRole('button', { name: 'Edit' }))
    expect(screen.getByText('body')).toBeVisible()
  })
})
