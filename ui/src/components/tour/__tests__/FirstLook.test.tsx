import userEvent from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { REDIRECTS, ZONES } from '@/lib/nav'
import { render, screen, waitFor } from '@/test/utils'

import { FirstLook } from '../FirstLook'
import { MOVE_GROUPS } from '../firstLookMoves'

const access = vi.hoisted(() => ({
  can: () => true,
  hasLogSources: false,
  isAdmin: false,
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({ useNavAccess: () => access }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/ZoneNav', () => ({
  useVisibleZones: () => [
    {
      pages: [{ label: 'Projects' }, { label: 'Teams' }],
      zone: { id: 'catalog', label: 'Catalog' },
    },
  ],
}))
const customize = vi.hoisted(() => vi.fn())
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/shortcuts/ShortcutsContext', () => ({
  useShortcuts: () => ({ customize }),
}))

const store = localStorage as unknown as {
  getItem: ReturnType<typeof vi.fn>
  setItem: ReturnType<typeof vi.fn>
}

/** The anchors of the top bar; jsdom lays nothing out, so fake a box. */
function Anchors() {
  return (
    <>
      <button data-tour="zones" type="button">
        Zones
      </button>
      <a data-tour="zone-reports" href="/reports">
        Reports
      </a>
      <a data-tour="home" href="/dashboard">
        Home
      </a>
    </>
  )
}

function tour(replay = 0) {
  return (
    <>
      <Anchors />
      <FirstLook orgSlug="acme" replay={replay} />
    </>
  )
}

describe('FirstLook', () => {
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

  afterEach(() => {
    vi.restoreAllMocks()
    store.getItem.mockImplementation(() => null)
  })

  it('starts by itself on Home, and Skip stores that', async () => {
    render(tour())
    expect(
      await screen.findByRole('dialog', {
        name: 'A first look at the new Imbi',
      }),
    ).toHaveTextContent('1 of')
    await userEvent.click(screen.getByRole('button', { name: 'Skip' }))
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    expect(store.setItem).toHaveBeenCalledWith('firstLook.acme', '"skipped"')
  })

  it('does not start again once done', () => {
    store.getItem.mockImplementation((key: string) =>
      key === 'firstLook.acme' ? '"done"' : null,
    )
    render(tour())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('does not start by itself away from Home', () => {
    window.history.pushState({}, '', '/projects')
    render(tour())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('starts again on Replay', async () => {
    store.getItem.mockImplementation((key: string) =>
      key === 'firstLook.acme' ? '"done"' : null,
    )
    const { rerender } = render(tour())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
    rerender(tour(1))
    expect(await screen.findByRole('dialog')).toBeInTheDocument()
  })

  it('leaves out steps the user cannot see, and ends on Done', async () => {
    render(tour())
    await screen.findByRole('dialog')
    const titles: string[] = []
    for (;;) {
      const dialog = await screen.findByRole('dialog')
      titles.push(dialog.querySelector('h2')?.textContent ?? '')
      const done = screen.queryByRole('button', { name: 'Done' })
      if (done) {
        await userEvent.click(done)
        break
      }
      await userEvent.click(
        screen.getByRole('button', { name: /Take the tour|Next/ }),
      )
    }
    // Moved to Reports is in, without System Health (administrators
    // only); the groups and the Customize steps with no anchor are out.
    expect(titles).toEqual([
      'A first look at the new Imbi',
      'Zones',
      'Moved to Reports',
      'Home is the logo',
      'That’s it',
    ])
    expect(store.setItem).toHaveBeenCalledWith('firstLook.acme', '"done"')
  })

  it('leaves out a move the user cannot open', async () => {
    render(tour())
    await userEvent.click(
      await screen.findByRole('button', { name: 'Take the tour' }),
    )
    await userEvent.click(screen.getByRole('button', { name: 'Next' }))
    const dialog = await screen.findByRole('dialog', {
      name: 'Moved to Reports',
    })
    expect(dialog).toHaveTextContent('Reports › Operations Log')
    expect(dialog).not.toHaveTextContent('System Health')
  })

  it('ends on Escape and stores that it was skipped', async () => {
    render(tour())
    await screen.findByRole('dialog')
    await userEvent.keyboard('{Escape}')
    await waitFor(() =>
      expect(screen.queryByRole('dialog')).not.toBeInTheDocument(),
    )
    expect(store.setItem).toHaveBeenCalledWith('firstLook.acme', '"skipped"')
  })

  it('walks the zones in the top bar order, Settings last', () => {
    const zoneIds = ZONES.map((z) => `zone-${z.id}`)
    const anchors = MOVE_GROUPS.map((g) => g.anchor)
    expect(anchors.at(-1)).toBe('settings')
    expect(anchors.slice(0, -1)).toEqual(
      zoneIds.filter((id) => anchors.includes(id)),
    )
  })

  it('names only pages that REDIRECTS moves to', () => {
    const targets = REDIRECTS.map(([, to]) => to)
    for (const g of MOVE_GROUPS)
      for (const m of g.moves) expect(targets).toContain(m.path)
  })
})
