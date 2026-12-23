import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import { getProjectsSlim } from '@/api/endpoints'
import type { Shortcut, ShortcutPrefs } from '@/lib/shortcuts'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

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

// The `shortcuts` preference on a fake imbi-api.
const server = vi.hoisted(() => ({
  value: null as null | Record<string, unknown>,
  version: 0,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/client', async (importOriginal) => {
  const real = await importOriginal<typeof import('@/api/client')>()
  return {
    ...real,
    apiClient: {
      get: vi.fn(async () => {
        if (server.value === null) throw new real.ApiError(404, 'Not Found')
        return { value: server.value, version: server.version }
      }),
      put: vi.fn(
        async (_path: string, body: { value: Record<string, unknown> }) => {
          server.value = body.value
          server.version += 1
          return { value: server.value, version: server.version }
        },
      ),
    },
  }
})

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

/** The prefs of acme saved on the server last. */
function saved(): ShortcutPrefs {
  const orgs = server.value?.orgs as Record<string, ShortcutPrefs>
  return orgs.acme
}

function stored(prefs: Partial<ShortcutPrefs> | unknown) {
  server.value = {
    orgs: {
      acme: { items: [], mode: 'label', visible: true, ...(prefs as object) },
    },
  }
  server.version = 1
}

describe('ShortcutBar', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(getProjectsSlim).mockResolvedValue([])
  })
  afterEach(() => {
    server.value = null
    server.version = 0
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
    expect(document.documentElement.style.getPropertyValue('--app-top')).toBe(
      '',
    )
  })

  it('falls back to the empty default for a bad stored value', async () => {
    stored({ items: 3 })
    renderBar()
    expect(
      await screen.findByRole('button', { name: 'Set up shortcut bar' }),
    ).toBeInTheDocument()
  })

  it('moves the shortcuts this browser kept to the server', async () => {
    vi.mocked(localStorage.getItem).mockImplementation((key) =>
      key === 'shortcuts.acme'
        ? JSON.stringify({ items: [item('a')], mode: 'icon', visible: true })
        : null,
    )
    renderBar()
    await waitFor(() => expect(saved().items.map((s) => s.id)).toEqual(['a']))
    expect(saved().mode).toBe('icon')
    await waitFor(() =>
      expect(localStorage.removeItem).toHaveBeenCalledWith('shortcuts.acme'),
    )
  })

  it('shows icon and label links', async () => {
    stored({ items: [item('imbi-api')] })
    renderBar()
    const bar = await screen.findByRole('navigation', { name: 'Shortcuts' })
    expect(within(bar).getByRole('link', { name: 'imbi-api' })).toHaveAttribute(
      'href',
      '/projects/imbi-api/imbi-api',
    )
    expect(
      within(bar).getByRole('button', { name: 'Customize shortcut bar' }),
    ).toBeInTheDocument()
    // Pages start under the bar while it shows.
    expect(document.documentElement.style.getPropertyValue('--app-top')).toBe(
      'calc(4rem + 2.5rem)',
    )
  })

  it('shows icons only, named for screen readers', async () => {
    stored({ items: [item('imbi-api')], mode: 'icon' })
    renderBar()
    const bar = await screen.findByRole('navigation', { name: 'Shortcuts' })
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
    fireEvent.contextMenu(await screen.findByRole('link', { name: 'a' }))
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
    server.value = null
    server.version = 0
    vi.mocked(localStorage.getItem).mockImplementation(() => null)
  })

  it('pins a page, then moves it up', async () => {
    stored({ items: [item('a')] })
    renderBar()
    fireEvent.click(
      await screen.findByRole('button', { name: 'Customize shortcut bar' }),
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

  it('offers Errors in the catalog', async () => {
    stored({ items: [item('a')] })
    renderBar()
    fireEvent.click(
      await screen.findByRole('button', { name: 'Customize shortcut bar' }),
    )
    await screen.findByRole('button', { name: 'Pin Teams' })
    // The catalog shows the first matches only, so search for each page.
    const search = screen.getByLabelText('Search pages and projects')
    fireEvent.change(search, { target: { value: 'Deployments' } })
    expect(
      screen.getByRole('button', { name: 'Pin Deployments' }),
    ).toBeInTheDocument()
    fireEvent.change(search, { target: { value: 'Errors' } })
    expect(
      screen.getByRole('button', { name: 'Pin Errors' }),
    ).toBeInTheDocument()
  })
})
