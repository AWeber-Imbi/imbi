import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import {
  SettingsActionsSlot,
  SettingsCreateButton,
} from '../SettingsCreateButton'

describe('SettingsCreateButton', () => {
  it('renders in the header slot inside Settings', () => {
    const slot = document.createElement('div')
    document.body.append(slot)
    const onClick = vi.fn()
    render(
      <SettingsActionsSlot.Provider value={slot}>
        <p>Body</p>
        <SettingsCreateButton label="New team" onClick={onClick} />
      </SettingsActionsSlot.Provider>,
    )
    const button = screen.getByRole('button', { name: 'New team' })
    expect(slot).toContainElement(button)
    fireEvent.click(button)
    expect(onClick).toHaveBeenCalled()
    slot.remove()
  })

  it('renders nothing until the slot exists', () => {
    render(
      <SettingsActionsSlot.Provider value={null}>
        <SettingsCreateButton label="New team" onClick={vi.fn()} />
      </SettingsActionsSlot.Provider>,
    )
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('renders in place outside Settings', () => {
    render(<SettingsCreateButton label="New team" onClick={vi.fn()} />)
    expect(screen.getByRole('button', { name: 'New team' })).toBeInTheDocument()
  })
})
