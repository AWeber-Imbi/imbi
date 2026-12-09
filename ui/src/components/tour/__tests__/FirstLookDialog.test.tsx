import userEvent from '@testing-library/user-event'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ShortcutBar } from '@/components/shortcuts/ShortcutBar'
import { ShortcutsProvider } from '@/components/shortcuts/ShortcutsContext'
import { render, screen } from '@/test/utils'

import { FirstLook } from '../FirstLook'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProjectsSlim: vi.fn(async () => []) }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: () => true,
    hasLogSources: false,
    isAdmin: false,
  }),
}))
vi.mock('sonner', () => ({ toast: { success: vi.fn() } }))

describe('FirstLook and the Customize dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    window.history.pushState({}, '', '/dashboard')
    const box = {
      bottom: 20,
      height: 20,
      left: 0,
      right: 40,
      top: 0,
      width: 40,
    }
    vi.spyOn(Element.prototype, 'getClientRects').mockImplementation(
      () => [box] as unknown as DOMRectList,
    )
    vi.spyOn(Element.prototype, 'getBoundingClientRect').mockImplementation(
      () => box as DOMRect,
    )
  })

  it('keeps focus in the card, so Enter does not toggle a setting', async () => {
    vi.mocked(localStorage.getItem).mockImplementation((key) =>
      key === 'shortcuts.acme'
        ? JSON.stringify({ items: [], mode: 'label', visible: true })
        : null,
    )
    render(
      <ShortcutsProvider orgSlug="acme">
        <ShortcutBar />
        <FirstLook orgSlug="acme" replay={0} />
      </ShortcutsProvider>,
    )
    await userEvent.click(
      await screen.findByRole('button', { name: 'Take the tour' }),
    )
    // Every element that takes focus while the dialog opens: a key
    // pressed before the card mounts goes to the first of them.
    const focused: EventTarget[] = []
    const track = (e: FocusEvent) => e.target && focused.push(e.target)
    document.addEventListener('focusin', track)
    await userEvent.click(await screen.findByRole('button', { name: 'Next' }))
    await screen.findByRole('dialog', { name: 'Customize the bar' })
    document.removeEventListener('focusin', track)
    // The modal tour card hides the rest of the page from the a11y tree.
    const show = screen.getByRole('switch', {
      hidden: true,
      name: 'Show shortcut bar',
    })
    expect(show).toBeChecked()
    expect(focused).not.toContain(show)
    expect(screen.getByRole('button', { name: 'Next' })).toHaveFocus()

    await userEvent.keyboard('{Enter}')
    // Enter went to the card: on to the last step, the setting unchanged.
    expect(
      await screen.findByRole('dialog', { name: 'That’s it' }),
    ).toBeInTheDocument()
    const writes = vi
      .mocked(localStorage.setItem)
      .mock.calls.filter(([key]) => key === 'shortcuts.acme')
    expect(writes).toEqual([])
  })
})
