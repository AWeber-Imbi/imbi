import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { PageActionsSlot, PageCreateButton } from '../PageActions'

describe('PageCreateButton', () => {
  it('renders in the header slot inside Settings', () => {
    const slot = document.createElement('div')
    document.body.append(slot)
    const onClick = vi.fn()
    render(
      <PageActionsSlot.Provider value={slot}>
        <p>Body</p>
        <PageCreateButton label="New team" onClick={onClick} />
      </PageActionsSlot.Provider>,
    )
    const button = screen.getByRole('button', { name: 'New team' })
    expect(slot).toContainElement(button)
    fireEvent.click(button)
    expect(onClick).toHaveBeenCalled()
    slot.remove()
  })

  it('renders nothing until the slot exists', () => {
    render(
      <PageActionsSlot.Provider value={null}>
        <PageCreateButton label="New team" onClick={vi.fn()} />
      </PageActionsSlot.Provider>,
    )
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('renders in place outside Settings', () => {
    render(<PageCreateButton label="New team" onClick={vi.fn()} />)
    expect(screen.getByRole('button', { name: 'New team' })).toBeInTheDocument()
  })
})
