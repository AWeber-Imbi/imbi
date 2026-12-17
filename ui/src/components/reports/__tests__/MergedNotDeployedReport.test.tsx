import { MemoryRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { MergedNotDeployedReport } from '../MergedNotDeployedReport'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useProjectsSlimMap', () => ({
  useProjectsSlimMap: () => ({ projectsById: new Map() }),
}))

function renderAt(url: string) {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[url]}>
        <MergedNotDeployedReport />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

let spy: ReturnType<typeof vi.spyOn>

beforeEach(() => {
  vi.restoreAllMocks()
  spy = vi
    .spyOn(endpoints, 'getOrgPendingDeployPullRequests')
    .mockResolvedValue({
      data: [
        {
          additions: 1,
          author: 'gmr',
          deletions: 0,
          last_deployed_at: '2026-09-01T10:00:00Z',
          merged_at: '2026-09-10T12:00:00Z',
          pr_id: 'PR_1',
          pr_number: 42,
          project_id: 'p1',
          title: 'Add the widget',
          url: 'https://github.example/org/repo/pull/42',
        },
      ],
      environments: ['production'],
      since: '2026-06-18T00:00:00Z',
    })
})

describe('MergedNotDeployedReport', () => {
  it('passes author=@me from the URL to the API', async () => {
    renderAt('/reports/merged-not-deployed?author=@me')

    await waitFor(() =>
      expect(screen.getByText('Add the widget')).toBeInTheDocument(),
    )
    expect(spy).toHaveBeenCalledWith(
      'acme',
      { author: '@me', include_stale: false, limit: 200, offset: 0 },
      expect.anything(),
    )
    expect(screen.getByRole('radio', { name: 'Mine' })).toHaveAttribute(
      'aria-checked',
      'true',
    )
  })

  it.each([
    ['?author=ana', 'ana'],
    ['?column.author=ana', undefined],
  ])(
    'sends only `author` of the URL to the API (%s)',
    async (query, author) => {
      renderAt(`/reports/merged-not-deployed${query}`)
      await waitFor(() =>
        expect(spy).toHaveBeenCalledWith(
          'acme',
          { author, include_stale: false, limit: 200, offset: 0 },
          expect.anything(),
        ),
      )
    },
  )

  it('lists every author without the param and toggles to mine', async () => {
    renderAt('/reports/merged-not-deployed')

    await waitFor(() =>
      expect(screen.getByText('Add the widget')).toBeInTheDocument(),
    )
    expect(spy).toHaveBeenCalledWith(
      'acme',
      { author: undefined, include_stale: false, limit: 200, offset: 0 },
      expect.anything(),
    )
    expect(screen.getByText('gmr')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('radio', { name: 'Mine' }))
    await waitFor(() =>
      expect(spy).toHaveBeenCalledWith(
        'acme',
        { author: '@me', include_stale: false, limit: 200, offset: 0 },
        expect.anything(),
      ),
    )
  })

  it('hides stale projects by default and shows them on toggle', async () => {
    renderAt('/reports/merged-not-deployed')

    await screen.findByText('Add the widget')
    const toggle = screen.getByRole('button', { name: 'Show stale projects' })
    expect(toggle).toHaveAttribute('aria-pressed', 'false')

    fireEvent.click(toggle)
    await waitFor(() =>
      expect(spy).toHaveBeenLastCalledWith(
        'acme',
        { author: undefined, include_stale: true, limit: 200, offset: 0 },
        expect.anything(),
      ),
    )
    expect(toggle).toHaveAttribute('aria-pressed', 'true')
  })

  it('names the hidden stale projects in the empty state', async () => {
    spy.mockResolvedValue({
      data: [],
      environments: ['production'],
      since: '2026-06-18T00:00:00Z',
    })
    renderAt('/reports/merged-not-deployed')

    await screen.findByText(/Stale projects are hidden/)
    fireEvent.click(screen.getByRole('button', { name: 'Show stale projects' }))
    await screen.findByText(
      'Every merged pull request has reached a terminal environment.',
    )
  })

  it('keeps stale=show when switching to mine', async () => {
    renderAt('/reports/merged-not-deployed?stale=show')

    await screen.findByText('Add the widget')
    fireEvent.click(screen.getByRole('radio', { name: 'Mine' }))
    await waitFor(() =>
      expect(spy).toHaveBeenLastCalledWith(
        'acme',
        { author: '@me', include_stale: true, limit: 200, offset: 0 },
        expect.anything(),
      ),
    )
  })

  it('loads the next page and hides the button when all rows load', async () => {
    const row = (i: number) => ({
      additions: 1,
      author: 'gmr',
      deletions: 0,
      last_deployed_at: '2026-09-01T10:00:00Z',
      merged_at: '2026-09-10T12:00:00Z',
      pr_id: `PR_${i}`,
      pr_number: i,
      project_id: 'p1',
      title: `Pull request ${i}`,
      url: `https://github.example/org/repo/pull/${i}`,
    })
    const page = (rows: number[]) => ({
      data: rows.map(row),
      environments: ['production'],
      since: '2026-06-18T00:00:00Z',
      total: 3,
    })
    spy.mockResolvedValueOnce(page([1, 2])).mockResolvedValueOnce(page([3]))
    renderAt('/reports/merged-not-deployed')

    await screen.findByText('Pull request 2')
    expect(spy).toHaveBeenCalledWith(
      'acme',
      { author: undefined, include_stale: false, limit: 200, offset: 0 },
      expect.anything(),
    )
    expect(screen.getByText('3')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }))

    await screen.findByText('Pull request 3')
    expect(spy).toHaveBeenLastCalledWith(
      'acme',
      { author: undefined, include_stale: false, limit: 200, offset: 2 },
      expect.anything(),
    )
    expect(screen.getByText('Pull request 1')).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Load more' }),
    ).not.toBeInTheDocument()
  })

  it('keeps loaded rows when the next page fails and retries', async () => {
    const page = (n: number) => ({
      data: [
        {
          additions: 1,
          author: 'gmr',
          deletions: 0,
          last_deployed_at: '2026-09-01T10:00:00Z',
          merged_at: '2026-09-10T12:00:00Z',
          pr_id: `PR_${n}`,
          pr_number: n,
          project_id: 'p1',
          title: `Pull request ${n}`,
          url: `https://github.example/org/repo/pull/${n}`,
        },
      ],
      environments: ['production'],
      since: '2026-06-18T00:00:00Z',
      total: 2,
    })
    spy
      .mockResolvedValueOnce(page(1))
      .mockRejectedValueOnce(new Error('boom'))
      .mockResolvedValueOnce(page(2))
    renderAt('/reports/merged-not-deployed')

    await screen.findByText('Pull request 1')
    fireEvent.click(screen.getByRole('button', { name: 'Load more' }))

    await screen.findByText('Could not load more pull requests.')
    expect(screen.getByText('Pull request 1')).toBeInTheDocument()
    expect(screen.queryByText('Unavailable')).not.toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Load more' }))
    await screen.findByText('Pull request 2')
    expect(screen.getByText('Pull request 1')).toBeInTheDocument()
    expect(
      screen.queryByText('Could not load more pull requests.'),
    ).not.toBeInTheDocument()
  })

  describe('table', () => {
    const pr = (
      n: number,
      author: string,
      project: string,
      merged: string,
    ) => ({
      additions: 1,
      author,
      deletions: 0,
      last_deployed_at: '2026-09-01T10:00:00Z',
      merged_at: merged,
      pr_id: `PR_${n}`,
      pr_number: n,
      project_id: project,
      title: `Change ${n}`,
      url: `https://github.example/org/repo/pull/${n}`,
    })
    const titles = () =>
      screen
        .getAllByRole('row')
        .slice(1)
        .map((r) => within(r).getAllByRole('cell')[0].textContent)

    beforeEach(() => {
      spy.mockResolvedValue({
        data: [
          pr(1, 'ana', 'billing', '2026-09-10T12:00:00Z'),
          pr(2, 'bo', 'search', '2026-08-01T12:00:00Z'),
        ],
        environments: ['production'],
        since: '2026-06-18T00:00:00Z',
      })
    })

    it('lists the longest wait first and sorts by title', async () => {
      renderAt('/deployments/waiting-to-ship')
      await screen.findByText('Change 1')
      expect(titles()).toEqual(['Change 2#2', 'Change 1#1'])
      fireEvent.click(screen.getByRole('button', { name: /^Pull request/ }))
      await waitFor(() =>
        expect(titles()).toEqual(['Change 1#1', 'Change 2#2']),
      )
    })

    it.each([
      ['Author', 'ana'],
      ['Project', 'billing'],
    ])('filters by %s from the header', async (label, option) => {
      renderAt('/deployments/waiting-to-ship')
      await screen.findByText('Change 1')
      fireEvent.click(
        screen.getByRole('button', { name: `Filter by ${label}` }),
      )
      fireEvent.click(
        within(await screen.findByRole('dialog')).getByText(option),
      )
      await waitFor(() => expect(titles()).toEqual(['Change 1#1']))
    })

    it('keeps every loaded author in the Author filter', async () => {
      renderAt('/deployments/waiting-to-ship?column.author=ana')
      await screen.findByText('Change 1')
      expect(titles()).toEqual(['Change 1#1'])
      fireEvent.click(screen.getByRole('button', { name: /Filter by Author/ }))
      fireEvent.click(within(await screen.findByRole('dialog')).getByText('bo'))
      await waitFor(() =>
        expect(titles()).toEqual(['Change 2#2', 'Change 1#1']),
      )
      expect(spy).toHaveBeenCalledTimes(1)
    })

    it('keeps the Author filter when Mine goes on and off', async () => {
      renderAt('/deployments/waiting-to-ship?column.author=ana')
      await screen.findByText('Change 1')
      fireEvent.click(screen.getByRole('radio', { name: 'Mine' }))
      await waitFor(() =>
        expect(titles()).toEqual(['Change 2#2', 'Change 1#1']),
      )
      fireEvent.click(screen.getByRole('radio', { name: 'All' }))
      await waitFor(() => expect(titles()).toEqual(['Change 1#1']))
    })

    it('keeps `author` when the Author filter is cleared', async () => {
      renderAt('/deployments/waiting-to-ship?author=ana&column.author=ana')
      await screen.findByText('Change 1')
      fireEvent.click(screen.getByRole('button', { name: /Filter by Author/ }))
      fireEvent.click(
        within(await screen.findByRole('dialog')).getByRole('button', {
          name: /Clear/,
        }),
      )
      await waitFor(() =>
        expect(titles()).toEqual(['Change 2#2', 'Change 1#1']),
      )
      expect(spy).toHaveBeenCalledTimes(1)
      expect(spy).toHaveBeenCalledWith(
        'acme',
        { author: 'ana', include_stale: false, limit: 200, offset: 0 },
        expect.anything(),
      )
    })

    it('hides a column from the column picker', async () => {
      renderAt('/deployments/waiting-to-ship')
      await screen.findByText('Change 1')
      fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
        button: 0,
        ctrlKey: false,
      })
      fireEvent.click(
        await screen.findByRole('menuitemcheckbox', { name: 'Author' }),
      )
      await waitFor(() =>
        expect(
          screen.queryByRole('columnheader', { name: /Author/ }),
        ).not.toBeInTheDocument(),
      )
      expect(localStorage.setItem).toHaveBeenCalledWith(
        'columns.waiting-to-ship',
        '["author"]',
      )
    })
  })
})
