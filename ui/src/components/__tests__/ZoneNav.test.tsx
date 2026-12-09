import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, within } from '@/test/utils'

import { ZoneNav } from '../ZoneNav'

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

describe('ZoneNav', () => {
  it('shows Errors last in Work, disabled, with Soon and no link', async () => {
    render(<ZoneNav />)
    const work = screen
      .getAllByRole('button')
      .find((b) => b.getAttribute('data-tour') === 'zone-work')!
    fireEvent.pointerDown(work, { button: 0, ctrlKey: false })
    const items = await screen.findAllByRole('menuitem')
    const errors = items.at(-1)!
    expect(errors).toHaveTextContent('Errors')
    expect(errors).toHaveAttribute('aria-disabled', 'true')
    expect(within(errors).getByText('Soon')).toBeInTheDocument()
    expect(within(errors).queryByRole('link')).toBeNull()
    expect(errors.closest('a')).toBeNull()
  })
})
