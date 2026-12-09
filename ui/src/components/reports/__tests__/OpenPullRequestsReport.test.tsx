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

import { getOrgPullRequests, type ProjectListItem } from '@/api/endpoints'
import type { PullRequest } from '@/types'

import { OpenPullRequestsReport } from '../OpenPullRequestsReport'

vi.mock('@/api/endpoints', () => ({
  getOrgPullRequests: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useLoginToEmail', () => ({
  useLoginToEmail: () => ({ displayNames: new Map(), loginToEmail: new Map() }),
}))

const PROJECT = {
  archived: false,
  id: 'p1',
  name: 'Demo',
  project_types: [{ name: 'API', slug: 'api' }],
  slug: 'demo',
  team: { name: 'Platform', slug: 'platform' },
} as unknown as ProjectListItem

const OTHER = {
  archived: false,
  id: 'p2',
  name: 'Finder',
  project_types: [{ name: 'Library', slug: 'library' }],
  slug: 'finder',
  team: { name: 'Search', slug: 'search' },
} as unknown as ProjectListItem

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useProjectsSlimMap', () => ({
  useProjectsSlimMap: () => ({
    isError: false,
    isFetching: false,
    projectsById: new Map([
      ['p1', PROJECT],
      ['p2', OTHER],
    ]),
    refetch: vi.fn(),
  }),
}))

function makePr(overrides: Partial<PullRequest>): PullRequest {
  return {
    additions: 1,
    author: 'gmr',
    changed_files: 1,
    created_at: '2026-01-01T10:00:00Z',
    deletions: 1,
    draft: false,
    merged: false,
    merged_at: null,
    pr_id: 'PR_1',
    pr_number: 1,
    project_id: 'p1',
    state: 'open',
    title: 'Open PR',
    updated_at: '2026-01-02T10:00:00Z',
    url: 'https://github.example/org/repo/pull/1',
    ...overrides,
  }
}

function renderReport() {
  const qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter>
        <OpenPullRequestsReport />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  // A saved choice that shows every column; the default test clears it.
  vi.mocked(localStorage.getItem).mockReturnValue('[]')
  vi.mocked(getOrgPullRequests).mockResolvedValue({
    data: [
      makePr({
        reviewers: [
          { login: 'alice', state: 'approved' },
          { login: 'bob', state: 'changes_requested' },
          { login: 'carol', state: 'requested' },
          { login: 'web', state: 'requested', team: true },
        ],
      }),
      makePr({ pr_id: 'PR_2', pr_number: 2, title: 'No reviewers' }),
      makePr({
        author: 'ana',
        pr_id: 'PR_3',
        pr_number: 3,
        project_id: 'p2',
        title: 'Elsewhere',
      }),
    ],
    project_count: 2,
    total: 3,
  })
})

describe('OpenPullRequestsReport', () => {
  it('shows opened and updated columns', async () => {
    renderReport()
    await screen.findByText('Open PR')
    const headers = screen
      .getAllByRole('columnheader')
      .map((h) => h.textContent)
    expect(headers).toContain('Opened')
    expect(headers).toContain('Updated')
    expect(headers).toContain('Reviewers')
  })

  it('shows each reviewer with their review state', async () => {
    renderReport()
    const row = (await screen.findByText('Open PR')).closest('tr')!
    expect(within(row).getByLabelText('alice: approved')).toBeTruthy()
    expect(within(row).getByLabelText('bob: requested changes')).toBeTruthy()
    expect(within(row).getByLabelText('carol: review requested')).toBeTruthy()
    expect(within(row).getByText('web')).toBeTruthy()
  })

  it('shows a dash when a PR has no reviewers', async () => {
    renderReport()
    const row = (await screen.findByText('No reviewers')).closest('tr')!
    expect(within(row).getByText('—')).toBeTruthy()
  })

  it.each([
    ['Team', 'Search'],
    ['Project type', 'Library'],
    ['Project', 'Finder'],
    ['Author', 'ana'],
  ])('filters by %s from the header', async (label, option) => {
    renderReport()
    await screen.findByText('Elsewhere')
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByText(option))
    await waitFor(() =>
      expect(screen.queryByText('Open PR')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Elsewhere')).toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    renderReport()
    await screen.findByText('Open PR')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Reviewers' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Reviewers/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.open-pull-requests',
      '["reviewers"]',
    )
  })

  it('shows team, project and project type names as plain text', async () => {
    renderReport()
    const row = (await screen.findByText('Elsewhere')).closest('tr')!
    expect(within(row).getByText('Finder')).toBeTruthy()
    const type = within(row).getByText('Library')
    expect(type).not.toHaveClass('rounded')
    expect(within(row).queryByText('library')).toBeNull()
    expect(within(row).getByText('Search')).toBeTruthy()
    expect(within(row).queryByText('search')).toBeNull()
  })

  it('hides Reviewers, Files and Opened until the user picks', async () => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    renderReport()
    await screen.findByText('Open PR')
    for (const name of [/Reviewers/, /Files/, /Opened/]) {
      expect(screen.queryByRole('columnheader', { name })).toBeNull()
    }
    expect(screen.getByRole('columnheader', { name: /Updated/ })).toBeTruthy()
  })
})
