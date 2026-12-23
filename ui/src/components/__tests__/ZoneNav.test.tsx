import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { ZoneNav } from '../ZoneNav'

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

describe('ZoneNav', () => {
  it('shows Errors in Work, as a link', async () => {
    render(<ZoneNav />)
    const work = screen
      .getAllByRole('button')
      .find((b) => b.getAttribute('data-tour') === 'zone-work')!
    fireEvent.pointerDown(work, { button: 0, ctrlKey: false })
    const errors = await screen.findByRole('menuitem', { name: /Errors/ })
    expect(errors).not.toHaveAttribute('aria-disabled')
    expect(errors).toHaveAttribute('href', '/errors')
  })
})
