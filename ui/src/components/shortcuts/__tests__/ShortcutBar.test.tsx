import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getProjectsSlim } from '@/api/endpoints'
import type { Shortcut, ShortcutPrefs } from '@/lib/shortcuts'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { PinButton } from '../PinButton'
import { ShortcutBar } from '../ShortcutBar'
import { ShortcutsProvider } from '../ShortcutsContext'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProjectsSlim: vi.fn() }))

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

const item = (id: string, over: Partial<Shortcut> = {}): Shortcut => ({
  href: `/projects/${id}/${id}`,
  id,
  kind: 'project',
  label: id,
  ...over,
})

function renderBar(path = '/dashboard', extra?: React.ReactNode) {
  window.history.pushState({}, '', path)
  return render(
    <ShortcutsProvider orgSlug="acme">
      <ShortcutBar />
      {extra}
    </ShortcutsProvider>,
  )
}

/** The prefs written last, parsed. */
function saved(): ShortcutPrefs {
  const calls = vi
    .mocked(localStorage.setItem)
    .mock.calls.filter(([key]) => key === 'shortcuts.acme')
  return JSON.parse(calls.at(-1)![1]) as ShortcutPrefs
}

function stored(prefs: Partial<ShortcutPrefs>) {
  vi.mocked(localStorage.getItem).mockImplementation((key) =>
    key === 'shortcuts.acme'
      ? JSON.stringify({ items: [], mode: 'label', visible: true, ...prefs })
      : null,
  )
}

describe('ShortcutBar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getProjectsSlim).mockResolvedValue([])
  })
  afterEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
  })

  it('shows only the set-up button when nothing is pinned', () => {
    renderBar()
    expect(
      screen.queryByRole('navigation', { name: 'Shortcuts' }),
    ).not.toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: 'Set up shortcut bar' }),
    ).toBeInTheDocument()
  })

  it('falls back to the empty default for a bad stored value', () => {
    vi.mocked(localStorage.getItem).mockReturnValue('{"items": 3}')
    renderBar()
    expect(
      screen.getByRole('button', { name: 'Set up shortcut bar' }),
    ).toBeInTheDocument()
  })

  it('shows icon and label links', () => {
    stored({
      items: [
        item('imbi-api'),
        item('docs', { href: 'https://example.com/', kind: 'link' }),
      ],
    })
    renderBar()
    const bar = screen.getByRole('navigation', { name: 'Shortcuts' })
    expect(within(bar).getByRole('link', { name: 'imbi-api' })).toHaveAttribute(
      'href',
      '/projects/imbi-api/imbi-api',
    )
    const external = within(bar).getByRole('link', { name: 'docs' })
    expect(external).toHaveAttribute('target', '_blank')
    expect(external).toHaveAttribute('rel', 'noopener noreferrer')
    expect(
      within(bar).getByRole('button', { name: 'Customize shortcut bar' }),
    ).toBeInTheDocument()
  })

  it('shows icons only, named for screen readers', () => {
    stored({ items: [item('imbi-api')], mode: 'icon' })
    renderBar()
    const bar = screen.getByRole('navigation', { name: 'Shortcuts' })
    expect(
      within(bar).getByRole('link', { name: 'imbi-api' }),
    ).not.toHaveTextContent('imbi-api')
  })

  it('moves what does not fit into the more menu', async () => {
    const width = vi
      .spyOn(HTMLElement.prototype, 'offsetWidth', 'get')
      .mockReturnValue(100)
    const room = vi
      .spyOn(HTMLElement.prototype, 'clientWidth', 'get')
      .mockReturnValue(250)
    stored({ items: [item('a'), item('b'), item('c')] })
    renderBar()
    const more = await screen.findByRole('button', { name: '2 more shortcuts' })
    fireEvent.pointerDown(more, { button: 0, ctrlKey: false })
    expect(
      await screen.findByRole('menuitem', { name: 'c' }),
    ).toBeInTheDocument()
    width.mockRestore()
    room.mockRestore()
  })

  it('reorders and unpins from the right-click menu', async () => {
    stored({ items: [item('a'), item('b')] })
    renderBar()
    fireEvent.contextMenu(screen.getByRole('link', { name: 'a' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Move right' }))
    await waitFor(() =>
      expect(saved().items.map((s) => s.id)).toEqual(['b', 'a']),
    )
    fireEvent.contextMenu(screen.getByRole('link', { name: 'b' }))
    fireEvent.click(await screen.findByRole('menuitem', { name: 'Unpin' }))
    await waitFor(() => expect(saved().items.map((s) => s.id)).toEqual(['a']))
  })
})

describe('Customize shortcut bar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getProjectsSlim).mockResolvedValue([])
  })
  afterEach(() => {
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
  })

  it('pins a page, then moves it up', async () => {
    stored({ items: [item('a')] })
    renderBar()
    fireEvent.click(
      screen.getByRole('button', { name: 'Customize shortcut bar' }),
    )
    fireEvent.click(await screen.findByRole('button', { name: 'Pin Teams' }))
    await waitFor(() =>
      expect(saved().items.map((s) => s.label)).toEqual(['a', 'Teams']),
    )
    expect(screen.getByRole('button', { name: 'Unpin Teams' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Move Teams up' }))
    await waitFor(() =>
      expect(saved().items.map((s) => s.label)).toEqual(['Teams', 'a']),
    )
  })

  it('adds an external link and refuses another scheme', async () => {
    renderBar()
    fireEvent.click(screen.getByRole('button', { name: 'Set up shortcut bar' }))
    const url = await screen.findByRole('textbox', { name: 'URL' })
    fireEvent.change(url, { target: { value: 'javascript:alert(1)' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    expect(await screen.findByRole('alert')).toHaveTextContent('http')
    fireEvent.change(screen.getByRole('textbox', { name: 'Link name' }), {
      target: { value: 'Runbooks' },
    })
    fireEvent.change(url, { target: { value: 'https://example.com/run' } })
    fireEvent.click(screen.getByRole('button', { name: 'Add' }))
    await waitFor(() =>
      expect(saved().items).toEqual([
        expect.objectContaining({
          href: 'https://example.com/run',
          kind: 'link',
          label: 'Runbooks',
        }),
      ]),
    )
  })
})

describe('PinButton', () => {
  beforeEach(() => vi.clearAllMocks())

  it('pins a filtered list as a saved view', async () => {
    renderBar('/projects?team=platform', <PinButton label="Projects" />)
    fireEvent.click(screen.getByRole('button', { name: 'Pin this view' }))
    await waitFor(() =>
      expect(saved().items).toEqual([
        expect.objectContaining({
          href: '/projects?team=platform',
          kind: 'view',
          label: 'Projects',
        }),
      ]),
    )
    expect(screen.getByRole('button', { name: 'Pinned' })).toHaveAttribute(
      'aria-pressed',
      'true',
    )
  })
})
