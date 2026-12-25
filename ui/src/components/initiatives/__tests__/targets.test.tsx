import { BrowserRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render as baseRender } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import {
  getInitiative,
  getInitiativeCoverage,
  listProjectTypes,
  listSwarms,
  patchInitiative,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Initiative } from '@/types'

import { useInitiative } from '../initiativeData'
import { InitiativeTargets } from '../InitiativeTargets'

const held = vi.hoisted(() => ({ permissions: new Set<string>() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  getInitiative: vi.fn(),
  getInitiativeCoverage: vi.fn(),
  listProjectTypes: vi.fn(),
  listSwarms: vi.fn(),
  patchInitiative: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

const fleet = {
  id: 'i1',
  key: 'FLEET',
  status: 'active',
  target: { project_types: ['api'] },
} as Initiative

const project = (id: string, state: 'done' | 'none' | 'open') => ({
  id,
  name: `Project ${id}`,
  slug: id,
  state,
})

beforeEach(() => {
  vi.clearAllMocks()
  window.history.replaceState({}, '', '/')
  held.permissions = new Set(['initiative:write', 'swarm:run'])
  vi.mocked(getInitiativeCoverage).mockResolvedValue({
    done: 1,
    projects: [
      project('a', 'done'),
      project('b', 'none'),
      project('c', 'open'),
    ],
    total: 3,
  })
  vi.mocked(listProjectTypes).mockResolvedValue([])
  vi.mocked(listSwarms).mockResolvedValue([])
})

describe('InitiativeTargets', () => {
  it('shows the covered projects that are done', async () => {
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(await screen.findByText('1 of 3')).toBeInTheDocument()
    expect(screen.getByText('Project b')).toBeInTheDocument()
  })

  it('filters the projects by the state in the URL', async () => {
    window.history.replaceState({}, '', '/?state=none')
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(await screen.findByText('Project b')).toBeInTheDocument()
    expect(screen.queryByText('Project a')).toBeNull()
  })

  it('names the state filter when no project matches it', async () => {
    window.history.replaceState({}, '', '/?state=closed')
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(
      await screen.findByText('No projects match this state.'),
    ).toBeInTheDocument()
  })

  it('shows a new saved target in an unedited draft', async () => {
    const { rerender } = render(
      <InitiativeTargets initiative={fleet} orgSlug="acme" />,
    )
    expect(screen.getByRole('radio', { name: 'Project types' })).toBeChecked()
    rerender(
      <InitiativeTargets
        initiative={{ ...fleet, target: null }}
        orgSlug="acme"
      />,
    )
    expect(screen.getByRole('radio', { name: 'No target' })).toBeChecked()
    expect(screen.queryByText(/The saved target changed/)).toBeNull()
  })

  it('keeps an edited draft when the saved target changes', () => {
    const { rerender } = render(
      <InitiativeTargets initiative={fleet} orgSlug="acme" />,
    )
    fireEvent.click(screen.getByRole('radio', { name: 'Projects' }))
    rerender(
      <InitiativeTargets
        initiative={{ ...fleet, target: null }}
        orgSlug="acme"
      />,
    )
    expect(screen.getByRole('radio', { name: 'Projects' })).toBeChecked()
    expect(screen.getByText(/The saved target changed/)).toBeInTheDocument()
  })

  it('disables the project picker without initiative:write', () => {
    held.permissions = new Set()
    render(
      <InitiativeTargets
        initiative={{ ...fleet, target: { project_ids: ['a'] } }}
        orgSlug="acme"
      />,
    )
    expect(
      screen.getByRole('button', { name: /Search projects|Add project/ }),
    ).toBeDisabled()
  })

  it('clears the target', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(fleet)
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    fireEvent.click(screen.getByRole('radio', { name: 'No target' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save target' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'FLEET', [
        { op: 'replace', path: '/target', value: null },
      ]),
    )
  })

  it('shows no coverage without a target', () => {
    render(
      <InitiativeTargets
        initiative={{ ...fleet, target: null }}
        orgSlug="acme"
      />,
    )
    expect(screen.queryByText('Done')).toBeNull()
    expect(getInitiativeCoverage).not.toHaveBeenCalled()
  })

  it('names swarm:read when the swarm list is refused', async () => {
    vi.mocked(listSwarms).mockRejectedValue(new ApiError(403, 'Forbidden'))
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(
      await screen.findByText('A swarm run needs swarm:read.'),
    ).toBeInTheDocument()
  })

  it('hides the run of the old coverage after a target change', async () => {
    // The test client of `render` keeps no cache. Use the default one.
    const client = new QueryClient()
    const { rerender } = baseRender(
      <InitiativeTargets initiative={fleet} orgSlug="acme" />,
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={client}>
            <BrowserRouter>{children}</BrowserRouter>
          </QueryClientProvider>
        ),
      },
    )
    expect(
      await screen.findByRole('button', { name: 'Run a swarm' }),
    ).toBeInTheDocument()
    vi.mocked(getInitiativeCoverage).mockReturnValue(new Promise(() => {}))
    rerender(
      <InitiativeTargets
        initiative={{ ...fleet, target: { project_types: ['api', 'web'] } }}
        orgSlug="acme"
      />,
    )
    expect(screen.queryByRole('button', { name: 'Run a swarm' })).toBeNull()
    // Back to the first target: its earlier coverage must be gone.
    await new Promise((resolve) => setTimeout(resolve))
    rerender(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    expect(screen.queryByRole('button', { name: 'Run a swarm' })).toBeNull()
  })

  it('holds the run until a save and its refetches end', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(fleet)
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    const swarm = await screen.findByRole('combobox', { name: 'Swarm' })
    expect(swarm).toBeEnabled()
    vi.mocked(getInitiativeCoverage).mockReturnValue(new Promise(() => {}))
    fireEvent.click(screen.getByRole('button', { name: 'Save target' }))
    await waitFor(() => expect(getInitiativeCoverage).toHaveBeenCalledTimes(2))
    expect(swarm).toBeDisabled()
  })

  it('hides the run of the old target when the refetches fail', async () => {
    function Page() {
      const { data } = useInitiative('acme', 'FLEET')
      return data ? (
        <InitiativeTargets initiative={data} orgSlug="acme" />
      ) : null
    }
    vi.mocked(getInitiative).mockResolvedValueOnce(fleet)
    vi.mocked(getInitiative).mockRejectedValue(new Error('offline'))
    vi.mocked(patchInitiative).mockResolvedValue({
      ...fleet,
      target: { project_types: ['api', 'web'] },
    })
    render(<Page />)
    await screen.findByRole('button', { name: 'Run a swarm' })
    vi.mocked(getInitiativeCoverage).mockRejectedValue(new Error('offline'))
    fireEvent.click(screen.getByRole('button', { name: 'Save target' }))
    await screen.findByText('Failed to load coverage')
    expect(screen.queryByRole('button', { name: 'Run a swarm' })).toBeNull()
  })

  it('saves more than one project type', async () => {
    vi.mocked(listProjectTypes).mockResolvedValue([
      { name: 'API', slug: 'api' },
      { name: 'Consumer', slug: 'consumer' },
    ] as Awaited<ReturnType<typeof listProjectTypes>>)
    render(<InitiativeTargets initiative={fleet} orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('checkbox', { name: 'Consumer' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save target' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'FLEET', [
        {
          op: 'replace',
          path: '/target',
          value: { project_types: ['api', 'consumer'] },
        },
      ]),
    )
  })
})
