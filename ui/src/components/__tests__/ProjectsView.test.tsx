import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  act,
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import type { UserEvent } from '@testing-library/user-event'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import type { ProjectListItem } from '@/api/endpoints'

import { findStub, layout, scrollPane } from '../agents/__tests__/virtualLayout'
import { ProjectsView } from '../ProjectsView'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return {
    ...actual,
    getProjectsSlim: vi.fn(),
    starProject: vi.fn(),
    unstarProject: vi.fn(),
  }
})

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { teams: [] } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useLoginToEmail', () => ({
  useLoginToEmail: () => ({ displayNames: {}, loginToEmail: {} }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

// The count sits alongside its option label inside the same <label>.
function countFor(panel: ReturnType<typeof within>, label: RegExp | string) {
  const row = panel.getByText(label).closest('label')
  if (!row) throw new Error(`No filter option row for ${String(label)}`)
  return within(row).getByTestId('filter-option-count').textContent
}

// Opens the popover behind the given filter button. Scoping to the
// popover matters: team names also render in the rows behind it.
async function openFilter(user: UserEvent, buttonLabel: RegExp) {
  await user.click(screen.getByRole('button', { name: buttonLabel }))
  return within(await screen.findByRole('dialog'))
}

const DEPLOYED_AT = '2026-08-01T00:00:00Z'

function project(overrides: Partial<ProjectListItem> = {}): ProjectListItem {
  return {
    archived: false,
    closed_pr_count: 0,
    current_releases: {},
    description: null,
    drift_pairs: [],
    environments: [],
    has_deployment_plugin: true,
    id: 'p1',
    name: 'Project One',
    open_pr_count: 0,
    project_types: [
      { deployable: false, name: 'API', releasable: false, slug: 'api' },
    ],
    release_drifted: false,
    release_summary: null,
    score: 90,
    slug: 'project-one',
    starred: false,
    team: { name: 'Platform', slug: 'platform' },
    viewer_closed_pr_count: 0,
    viewer_open_pr_count: 0,
    ...overrides,
  }
}

// The full `release_summary` shape, so a fixture cannot drift out of
// the interface. `tsconfig.json` excludes test files from `tsc`, so
// nothing else would catch a missing field here.
function releaseSummary(
  overrides: Partial<NonNullable<ProjectListItem['release_summary']>> = {},
): NonNullable<ProjectListItem['release_summary']> {
  return {
    commits_since_tag: 0,
    head_author: null,
    head_author_login: null,
    head_authored_at: null,
    head_sha: null,
    head_short_sha: null,
    latest_tag: null,
    latest_tag_at: null,
    latest_tag_author: null,
    latest_tag_sha: null,
    ...overrides,
  }
}

const STAGING = { name: 'Staging', slug: 'staging', sort_order: 1 }
const PRODUCTION = { name: 'Production', slug: 'production', sort_order: 2 }

// The server's verdict: staging runs code production does not.
function stagingAhead(oldest: null | string = null) {
  return [{ base: PRODUCTION, head: STAGING, oldest }]
}

const PROJECTS: ProjectListItem[] = [
  project({ id: 'p1', name: 'Alpha', score: 90 }),
  project({ id: 'p2', name: 'Bravo', score: 60 }),
  project({
    id: 'p3',
    name: 'Charlie',
    score: 90,
    team: { name: 'Payments', slug: 'payments' },
  }),
  // Drifts on both axes (production behind staging, commits past the
  // latest tag) and carries no score, so it exercises the drift facet
  // and the unscored bucket.
  project({
    current_releases: {
      production: { committish: 'bbb', deployed_at: DEPLOYED_AT, tag: 'v2' },
      staging: { committish: 'aaa', deployed_at: DEPLOYED_AT, tag: 'v1' },
    },
    drift_pairs: stagingAhead(),
    environments: [STAGING, PRODUCTION],
    id: 'p4',
    name: 'Delta',
    project_types: [
      { deployable: true, name: 'Service', releasable: true, slug: 'service' },
    ],
    release_drifted: true,
    release_summary: releaseSummary({
      commits_since_tag: 2,
      drift_detected: true,
      head_sha: 'ccc',
    }),
    score: null,
    team: { name: 'Delivery', slug: 'delivery' },
  }),
]

// Same shape as Delta, but the server found nothing that needs action
// -- CI called every commit in both ranges ignorable.
const QUIET_PROJECTS: ProjectListItem[] = [
  project({
    current_releases: {
      production: { committish: 'bbb', deployed_at: DEPLOYED_AT, tag: 'v2' },
      staging: { committish: 'aaa', deployed_at: DEPLOYED_AT, tag: 'v1' },
    },
    environments: [STAGING, PRODUCTION],
    id: 'p9',
    name: 'Quiet',
    project_types: [
      { deployable: true, name: 'Service', releasable: true, slug: 'service' },
    ],
    release_summary: releaseSummary({
      commits_since_tag: 2,
      drift_detected: false,
      head_sha: 'ccc',
    }),
    team: { name: 'Delivery', slug: 'delivery' },
  }),
]

function renderView(url = '/') {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[url]}>
        <ProjectsView />
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('ProjectsView filter counts', () => {
  beforeEach(() => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue(PROJECTS)
  })

  it('shows per-option match totals in the team filter', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Alpha')).toBeInTheDocument())
    const panel = await openFilter(userEvent.setup(), /filter by team/i)
    expect(countFor(panel, 'Platform')).toBe('2')
    expect(countFor(panel, 'Payments')).toBe('1')
  })

  it('counts a facet against the other facets, not its own', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Alpha')).toBeInTheDocument())
    const user = userEvent.setup()

    // Narrow to the Platform team...
    const teams = await openFilter(user, /filter by team/i)
    await user.click(teams.getByRole('checkbox', { name: /platform/i }))
    await user.keyboard('{Escape}')

    // ...the score counts now cover only the two Platform projects...
    const scores = await openFilter(user, /filter by health score/i)
    expect(countFor(scores, /Healthy/)).toBe('1')
    expect(countFor(scores, /At risk/)).toBe('1')
    await user.keyboard('{Escape}')

    // ...while the team counts stay whole, because a facet does not
    // count against its own selection.
    const teamsAgain = await openFilter(user, /filter by team/i)
    expect(countFor(teamsAgain, 'Platform')).toBe('2')
    expect(countFor(teamsAgain, 'Payments')).toBe('1')
  })

  it('counts drift pairs, including commit-to-release drift', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Delta')).toBeInTheDocument())
    const panel = await openFilter(userEvent.setup(), /filter by drift/i)
    expect(countFor(panel, /S → P/)).toBe('1')
    expect(countFor(panel, /C → R/)).toBe('1')
  })

  it('ignores a version difference CI called ignorable', async () => {
    // Same commits differ as Delta's, but every commit in the range is
    // marked false, so nothing needs promoting or releasing and the
    // drift filter has no options to offer at all.
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue(QUIET_PROJECTS)
    renderView()
    await waitFor(() => expect(screen.getByText('Quiet')).toBeInTheDocument())
    const panel = await openFilter(userEvent.setup(), /filter by drift/i)
    expect(panel.queryByText(/S → P/)).not.toBeInTheDocument()
    expect(panel.queryByText(/C → R/)).not.toBeInTheDocument()
  })

  it('offers an unscored option for projects with no score', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Delta')).toBeInTheDocument())
    const panel = await openFilter(userEvent.setup(), /filter by health score/i)
    expect(countFor(panel, 'Unscored')).toBe('1')
  })
})

// `current_releases` says what an environment serves; `latest_deployments`
// says what happened after that. The row shows both so a failed or
// in-flight rollout never reads as the deployed release.
describe('ProjectsView latest deployment', () => {
  function deployable(
    overrides: Partial<ProjectListItem> = {},
  ): ProjectListItem {
    return project({
      current_releases: {
        production: { committish: 'bbb', deployed_at: DEPLOYED_AT, tag: 'v2' },
      },
      environments: [{ name: 'Production', slug: 'production', sort_order: 1 }],
      id: 'p11',
      name: 'Echo',
      project_types: [
        {
          deployable: true,
          name: 'Service',
          releasable: false,
          slug: 'service',
        },
      ],
      ...overrides,
    })
  }

  it('shows a newer in-flight attempt beside the deployed release', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      deployable({
        latest_deployments: {
          production: {
            committish: 'ccc',
            deployed_at: DEPLOYED_AT,
            status: 'in_progress',
            tag: 'v3',
          },
        },
      }),
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Echo')).toBeInTheDocument())
    expect(screen.getByText('v2')).toBeInTheDocument()
    expect(screen.getByText('v3')).toBeInTheDocument()
    expect(screen.getByText('deploying')).toBeInTheDocument()
  })

  it('shows a failed attempt as failed, not as the deployed release', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      deployable({
        latest_deployments: {
          production: {
            committish: 'ccc',
            deployed_at: DEPLOYED_AT,
            status: 'failed',
            tag: 'v3',
          },
        },
      }),
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Echo')).toBeInTheDocument())
    expect(screen.getByText('v2')).toBeInTheDocument()
    expect(screen.getByText('failed')).toBeInTheDocument()
  })

  it('shows nothing extra when the deployed release is the newest', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([deployable()])
    renderView()
    await waitFor(() => expect(screen.getByText('Echo')).toBeInTheDocument())
    expect(screen.getByText('v2')).toBeInTheDocument()
    expect(screen.queryByText('deploying')).not.toBeInTheDocument()
    expect(screen.queryByText('failed')).not.toBeInTheDocument()
  })
})

// Each drift badge shows how long its oldest waiting change has been
// waiting, and the Drift header sorts by it.
describe('ProjectsView waiting age', () => {
  const daysAgo = (n: number) =>
    new Date(Date.now() - n * 24 * 60 * 60 * 1000).toISOString()

  function waiting(
    id: string,
    name: string,
    oldest: null | string,
  ): ProjectListItem {
    return {
      ...PROJECTS[3],
      drift_pairs: stagingAhead(oldest),
      id,
      name,
      release_summary: releaseSummary({
        commits_since_tag: 1,
        drift_detected: true,
        head_sha: 'ccc',
      }),
    }
  }

  it('shows the age of the oldest change on each badge', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      {
        ...waiting('p20', 'Fox', daysAgo(3)),
        release_summary: releaseSummary({
          commits_since_tag: 1,
          drift_detected: true,
          head_sha: 'ccc',
          oldest_actionable_at: daysAgo(5),
        }),
      },
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Fox')).toBeInTheDocument())
    const deploy = screen.getByRole('link', {
      name: /Deploy Staging to Production, waiting since/,
    })
    expect(within(deploy).getByText('3d')).toBeInTheDocument()
    const release = screen.getByRole('link', {
      name: /Cut a release, waiting since/,
    })
    expect(within(release).getByText('5d')).toBeInTheDocument()
  })

  it('marks the card behind its upstream', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      waiting('p25', 'Kilo', daysAgo(1)),
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Kilo')).toBeInTheDocument())
    // Production runs v2 behind Staging's v1 in this fixture, so the
    // waiting line names Staging's version.
    expect(screen.getByText('Behind')).toBeInTheDocument()
    expect(screen.getByText('↑ v1 waiting')).toBeInTheDocument()
  })

  it('opens the project from a card without a link', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      { ...waiting('p27', 'Mike', daysAgo(1)), has_deployment_plugin: false },
    ])
    render(
      <QueryClientProvider client={new QueryClient()}>
        <MemoryRouter initialEntries={['/']}>
          <Routes>
            <Route element={<ProjectsView />} path="/" />
            <Route element={<p>project page</p>} path="*" />
          </Routes>
        </MemoryRouter>
      </QueryClientProvider>,
    )
    await userEvent.click(
      await screen.findByRole('group', { name: /Cut a release/ }),
    )
    expect(await screen.findByText('project page')).toBeInTheDocument()
  })

  it('links nothing without a deployment plugin', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      { ...waiting('p26', 'Lima', daysAgo(1)), has_deployment_plugin: false },
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Lima')).toBeInTheDocument())
    expect(
      screen.getByRole('group', {
        name: /Deploy Staging to Production, waiting since/,
      }),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('group', { name: /Cut a release/ }),
    ).toBeInTheDocument()
    expect(
      document.querySelector('a[href*="/deployments"]'),
    ).not.toBeInTheDocument()
  })

  it('shows no age when the server has no date', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      waiting('p21', 'Golf', null),
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Golf')).toBeInTheDocument())
    expect(
      screen.getByRole('link', { name: 'Deploy Staging to Production' }),
    ).toBeInTheDocument()
  })

  it('sorts the oldest waiting change first, undated last', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      waiting('p22', 'Hotel', null),
      waiting('p23', 'India', daysAgo(2)),
      waiting('p24', 'Juliet', daysAgo(9)),
    ])
    renderView()
    await waitFor(() => expect(screen.getByText('Hotel')).toBeInTheDocument())
    const user = userEvent.setup()
    const names = () =>
      screen.getAllByText(/^(Hotel|India|Juliet)$/).map((el) => el.textContent)

    const sortButton = screen.getByRole('button', {
      name: 'Current Deployments & Releases',
    })
    await user.click(sortButton)
    expect(names()).toEqual(['Juliet', 'India', 'Hotel'])

    // Reversed, the undated project still sorts last. Sorting works
    // from the keyboard too.
    sortButton.focus()
    await user.keyboard('{Enter}')
    expect(names()).toEqual(['India', 'Juliet', 'Hotel'])
  })
})

describe('ProjectsView search', () => {
  it('matches the project slug as well as the name', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      project({ id: 'p1', name: 'Alpha', slug: 'legacy-billing' }),
      project({ id: 'p2', name: 'Bravo', slug: 'bravo' }),
    ])
    renderView('/?q=legacy-billing')
    await waitFor(() => expect(screen.getByText('Alpha')).toBeInTheDocument())
    expect(screen.queryByText('Bravo')).not.toBeInTheDocument()
  })
})

describe('ProjectsView stars', () => {
  const names = () =>
    screen.getAllByText(/^(Alpha|Bravo|Charlie)$/).map((el) => el.textContent)

  beforeEach(() => {
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      project({ id: 'p1', name: 'Alpha' }),
      project({ id: 'p2', name: 'Bravo' }),
      project({ id: 'p3', name: 'Charlie', starred: true }),
    ])
    vi.mocked(endpoints.starProject).mockResolvedValue(undefined)
  })

  it('sorts starred projects first in either direction', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Alpha')).toBeInTheDocument())
    expect(names()).toEqual(['Charlie', 'Alpha', 'Bravo'])
    await userEvent
      .setup()
      .click(screen.getByRole('button', { name: 'Project' }))
    expect(names()).toEqual(['Charlie', 'Bravo', 'Alpha'])
  })

  it('hides a column from the column picker and remembers it', async () => {
    renderView()
    await waitFor(() => expect(screen.getByText('Alpha')).toBeInTheDocument())
    expect(screen.getByRole('button', { name: 'Score' })).toBeInTheDocument()
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Columns' }))
    await user.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Score' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('button', { name: 'Score' }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.projects',
      '["score"]',
    )
  })

  it('stars a project and moves it up at once', async () => {
    // The refetch after the star returns the server state.
    vi.mocked(endpoints.getProjectsSlim)
      .mockResolvedValueOnce([
        project({ id: 'p1', name: 'Alpha' }),
        project({ id: 'p2', name: 'Bravo' }),
        project({ id: 'p3', name: 'Charlie', starred: true }),
      ])
      .mockResolvedValue([
        project({ id: 'p1', name: 'Alpha' }),
        project({ id: 'p2', name: 'Bravo', starred: true }),
        project({ id: 'p3', name: 'Charlie', starred: true }),
      ])
    renderView()
    await waitFor(() => expect(screen.getByText('Bravo')).toBeInTheDocument())
    await userEvent
      .setup()
      .click(screen.getByRole('button', { name: 'Star Bravo' }))
    expect(endpoints.starProject).toHaveBeenCalledWith('acme', 'p2')
    expect(names()).toEqual(['Bravo', 'Charlie', 'Alpha'])
  })

  it('shows the server state after queued toggles fail', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockClear()
    let rejectStar: (error: Error) => void = () => {}
    vi.mocked(endpoints.starProject).mockReturnValue(
      new Promise((_resolve, reject) => {
        rejectStar = reject
      }),
    )
    vi.mocked(endpoints.unstarProject).mockRejectedValue(new Error('boom'))
    renderView()
    await waitFor(() => expect(screen.getByText('Bravo')).toBeInTheDocument())
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Star Bravo' }))
    await user.click(screen.getByRole('button', { name: 'Unstar Bravo' }))
    rejectStar(new Error('boom'))
    await waitFor(() =>
      expect(endpoints.getProjectsSlim).toHaveBeenCalledTimes(2),
    )
    await waitFor(() =>
      expect(
        screen.getByRole('button', { name: 'Star Bravo' }),
      ).toBeInTheDocument(),
    )
  })
})

// jsdom has no layout, so every row renders in the tests above. These
// give the table body a height, so it renders a window of rows.
describe('ProjectsView long list', () => {
  const COUNT = 500
  const nameOf = (index: number) => `Project ${String(index).padStart(3, '0')}`
  const rowHeight = (row: HTMLElement) =>
    row.querySelector('[aria-label*="deployments:"]') ? 132 : 97
  const isPane = (el: HTMLElement) =>
    el.classList.contains('overflow-y-auto') &&
    el.querySelector(':scope > .relative') !== null
  let spy: ReturnType<typeof layout>

  const rows = () => screen.getAllByRole('link', { name: /^View Project \d+$/ })
  const row = (index: number) =>
    screen.queryByRole('link', { name: `View ${nameOf(index)}` })
  const pane = () => rows()[0].closest<HTMLElement>('.overflow-y-auto')!

  beforeEach(() => {
    spy = layout({
      content: (el) =>
        Number.parseFloat(
          el.querySelector<HTMLElement>(':scope > .relative')?.style.height ??
            '0',
        ),
      isPane,
      pane: 600,
      row: rowHeight,
    })
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue(
      Array.from({ length: COUNT }, (_, i) =>
        project({
          current_releases: {
            production: {
              committish: `c0de${i}`,
              deployed_at: DEPLOYED_AT,
              tag: `1.0.${i}`,
            },
          },
          environments: [PRODUCTION],
          id: `long-${i}`,
          name: nameOf(i),
          open_pr_count: i % 2,
          project_types: [
            {
              deployable: true,
              name: 'Service',
              releasable: false,
              slug: 'service',
            },
          ],
        }),
      ),
    )
  })

  afterEach(() => {
    spy.mockRestore()
  })

  it('renders only the rows near the view', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    expect(rows().length).toBeLessThan(30)
    expect(row(250)).not.toBeInTheDocument()

    scrollPane(pane(), 132 * 250)
    expect(row(250)).toBeInTheDocument()
    expect(row(100)).not.toBeInTheDocument()
    expect(rows().length).toBeLessThan(30)
  })

  it('starts a new filter at the top of its results', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    scrollPane(pane(), 132 * 250)
    await userEvent.click(screen.getByRole('button', { name: /Open PRs/ }))
    await waitFor(() => expect(row(250)).not.toBeInTheDocument())
    expect(pane().scrollTop).toBe(0)
    expect(row(0)).not.toBeInTheDocument()
    expect(row(1)).toBeInTheDocument()
  })

  it('keeps the tab order around a focused row out of view', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    act(() => row(3)!.focus())
    scrollPane(pane(), 132 * 250)
    expect(row(3)).toHaveFocus()
    expect(
      rows()
        .slice(0, 4)
        .map((el) => el.getAttribute('aria-label')),
    ).toEqual([0, 2, 3, 4].map((i) => `View ${nameOf(i)}`))
    expect(rows().at(-1)).toBe(row(COUNT - 1))
  })

  it('keeps the top row in place when a column changes the row height', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    scrollPane(pane(), 132 * 100)
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Columns' }))
    await user.click(
      await screen.findByRole('menuitemcheckbox', {
        name: 'Current Deployments & Releases',
      }),
    )
    await waitFor(() => expect(pane().scrollTop).toBe(97 * 100))
    expect(row(100)).toBeInTheDocument()
  })

  it('keeps the top row when a column hides and shows before the scroll', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    scrollPane(pane(), 132 * 100)
    await userEvent.click(screen.getByRole('button', { name: 'Columns' }))
    const column = await screen.findByRole('menuitemcheckbox', {
      name: 'Current Deployments & Releases',
    })
    // No await between the clicks, so no scroll event comes between them.
    fireEvent.click(column)
    fireEvent.click(column)
    await act(async () => {
      await new Promise((r) => setTimeout(r, 50))
    })
    expect(pane().scrollTop).toBe(132 * 100)
  })

  it('lets the browser find a row out of view and scrolls to it', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    expect(row(250)).not.toBeInTheDocument()
    const stub = findStub(nameOf(250))
    expect(stub).toHaveAttribute('hidden', 'until-found')
    act(() => {
      stub.dispatchEvent(new Event('beforematch'))
    })
    await waitFor(() => expect(row(250)).toBeInTheDocument())
    expect(pane().scrollTop).toBeGreaterThan(132 * 245)
    expect(pane().scrollTop).toBeLessThan(132 * 250)
  })

  it('keeps 1 find match for each project, in list order', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    scrollPane(pane(), 132 * 250)
    const names = [...pane().querySelector('.relative')!.children].map(
      (el) => /Project \d{3}/.exec(el.textContent ?? '')?.[0],
    )
    expect(names).toEqual(Array.from({ length: COUNT }, (_, i) => nameOf(i)))
  })

  it('finds a version only while its column shows', async () => {
    renderView()
    await waitFor(() => expect(row(0)).toBeInTheDocument())
    expect(findStub('1.0.250')).toBe(findStub('c0de250'))
    expect(findStub('1.0.250')).toBe(findStub(nameOf(250)))
    const user = userEvent.setup()
    await user.click(screen.getByRole('button', { name: 'Columns' }))
    await user.click(
      await screen.findByRole('menuitemcheckbox', {
        name: 'Current Deployments & Releases',
      }),
    )
    expect(findStub(nameOf(250)).textContent).not.toContain('1.0.250')
  })
})
