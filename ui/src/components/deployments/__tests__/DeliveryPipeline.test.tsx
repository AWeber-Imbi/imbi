import { describe, expect, it, vi } from 'vitest'

import { getProjectsSlim } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'

import { DeliveryPipeline } from '../DeliveryPipeline'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ getProjectsSlim: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/releasePeriods', () => ({ listReleasePeriods: vi.fn() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => false }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/ProjectsView', () => ({ ProjectPipeline: () => null }))

const project = (id: string, name: string, team: string, type: string) => ({
  archived: false,
  current_releases: {},
  drift_pairs: [],
  environments: [],
  id,
  latest_deployments: {},
  name,
  project_types: [{ deployable: true, name: type, slug: type.toLowerCase() }],
  release_drifted: false,
  slug: id,
  team: { name: team, slug: team.toLowerCase() },
})

function renderPipeline(path = '/deployments') {
  vi.mocked(getProjectsSlim).mockResolvedValue([
    project('p1', 'Billing', 'Payments', 'Service'),
    project('p2', 'Search', 'Discovery', 'Library'),
  ] as unknown as Awaited<ReturnType<typeof getProjectsSlim>>)
  window.history.pushState({}, '', path)
  return render(
    <DeliveryPipeline
      counts={{ environments: [], projects: [] } as never}
      orgSlug="acme"
    />,
  )
}

const names = () =>
  screen
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('DeliveryPipeline', () => {
  it('filters by team from the header and keeps it in the URL', async () => {
    renderPipeline()
    await screen.findByText('Search')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Team' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Discovery'),
    )
    await waitFor(() => expect(names()).toEqual(['Search']))
    expect(window.location.search).toBe('?team=discovery')
  })

  it('reads a type filter from an old single-value URL', async () => {
    renderPipeline('/deployments?type=service')
    await waitFor(() => expect(names()).toEqual(['Billing']))
  })

  it('narrows the rows by the Type header filter', async () => {
    renderPipeline()
    await screen.findByText('Search')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Type' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Library'),
    )
    await waitFor(() => expect(names()).toEqual(['Search']))
  })

  it('sorts by team', async () => {
    renderPipeline()
    await screen.findByText('Search')
    expect(names()).toEqual(['Billing', 'Search'])
    fireEvent.click(screen.getByRole('button', { name: /^Team/ }))
    await waitFor(() => expect(names()).toEqual(['Search', 'Billing']))
  })

  it('hides a column from the column picker and remembers it', async () => {
    renderPipeline()
    await screen.findByText('Search')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Team' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Team/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.deployments-pipeline',
      '["team"]',
    )
  })
})
