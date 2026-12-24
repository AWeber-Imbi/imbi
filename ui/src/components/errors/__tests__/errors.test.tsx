import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import * as errorsApi from '@/api/errors'
import * as releasesApi from '@/api/releases'
import { render, screen } from '@/test/utils'
import type { Project } from '@/types'

import { ErrorDetailPage, firstSeenText } from '../ErrorDetailPage'
import { releaseLinks, trendSentence } from '../errorLinks'
import { ticketPrefill } from '../errorTicket'
import { ProjectErrorsTab } from '../ProjectErrorsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createProjectService: vi.fn(),
  createTicket: vi.fn(),
  getTicketSchema: vi.fn(() => Promise.resolve({ sections: [] })),
  listInitiatives: vi.fn(() => Promise.resolve([])),
  listProjectPlugins: vi.fn(),
  listTeams: vi.fn(() => Promise.resolve([])),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/api/releases', () => ({ getReleaseHistory: vi.fn() }))
// fallow-ignore-next-line unresolved-import
vi.mock('@/api/errors', () => ({
  getProjectError: vi.fn(),
  getProjectErrorEvent: vi.fn(),
  linkProjectErrorTicket: vi.fn(),
  listErrorProviderProjects: vi.fn(),
  listProjectErrors: vi.fn(),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      email: 'me@example.com',
      is_admin: true,
      organizations: [{ organization_slug: 'acme', permissions: [] }],
      permissions: [],
    },
  }),
}))

const row = (id: string, events: number, substatus: string) => ({
  events,
  first_seen: '2026-12-01T00:00:00Z',
  id,
  last_seen: '2026-12-02T00:00:00Z',
  status: 'unresolved' as const,
  substatus,
  title: `Boom ${id}`,
  trend: [1, 2],
  url: 'https://sentry.example.com/1',
  users: 1,
})

const plugin = (slug: string, provider: string) =>
  ({
    default: provider === 'sentry',
    integration_slug: slug,
    plugin_slug: provider,
    plugin_type: 'errors',
  }) as never

const list = (errors: ReturnType<typeof row>[]) => ({
  errors,
  provider: 'sentry',
  read_at: '2026-12-02T00:00:00Z',
  source: 'sentry',
  truncated: false,
})

const release = (tag: string) =>
  ({
    release_url: `https://github.com/o/r/releases/tag/${tag}`,
    tag,
  }) as never

const apiError = (code: string, extra = {}) =>
  new ApiError(502, 'Bad Gateway', { detail: { error: code, ...extra } })

const at = (url: string) => window.history.replaceState({}, '', url)

const tab = () => (
  <ProjectErrorsTab
    environments={[{ name: 'Production', slug: 'production' }]}
    orgSlug="acme"
    projectBase="/projects/ingest/p1"
    projectId="p1"
    projectLinks={{ sentry: 'https://sentry.example.com/ingest' }}
    projectName="Ingest"
    projectSlug="ingest"
  />
)

const titles = () =>
  screen.getAllByRole('link', { name: /Boom/ }).map((l) => l.textContent)

beforeEach(() => {
  vi.clearAllMocks()
  at('/projects/ingest/p1/errors')
  vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([
    plugin('sentry', 'sentry'),
  ])
  vi.mocked(errorsApi.listProjectErrors).mockResolvedValue(
    list([row('a', 5, 'new'), row('b', 9, 'regressed')]),
  )
})

describe('ProjectErrorsTab', () => {
  it('sends the filters of the URL to the API and sorts the rows', async () => {
    at('/x?range=30d&status=all&env=all&q=boom&sort=events&dir=asc')
    render(tab())
    await screen.findByText('Boom a')
    expect(errorsApi.listProjectErrors).toHaveBeenCalledWith(
      'acme',
      'p1',
      {
        direction: 'asc',
        environment: undefined,
        q: 'boom',
        range: '30d',
        sort: 'events',
        source: 'sentry',
        status: 'all',
      },
      expect.anything(),
    )
    expect(titles()).toEqual(['Boom a', 'Boom b'])
    expect(
      screen.getByRole('searchbox', { name: 'Search errors' }),
    ).toHaveValue('boom')
    fireEvent.click(screen.getByRole('button', { name: 'Events' }))
    await waitFor(() => expect(window.location.search).toContain('dir=desc'))
  })

  it('does not read again for a sort that only the browser does', async () => {
    at('/x?sort=events&dir=asc')
    vi.mocked(errorsApi.listProjectErrors).mockResolvedValue({
      ...list([row('a', 5, 'new'), row('b', 9, 'regressed')]),
      truncated: true,
    })
    render(tab())
    await screen.findByText('Boom a')
    screen.getByText(/Sentry cannot sort ascending/)
    fireEvent.click(screen.getByRole('button', { name: 'Error' }))
    await waitFor(() => expect(window.location.search).toContain('sort=error'))
    // The URL keeps the provider sort, so a reload reads the same list.
    await waitFor(() =>
      expect(window.location.search).toContain('apisort=events'),
    )
    expect(errorsApi.listProjectErrors).toHaveBeenCalledTimes(1)
  })

  it('reads with the saved provider sort after a reload', async () => {
    at('/x?sort=error&apisort=events&apidir=asc')
    render(tab())
    await screen.findByText('Boom a')
    expect(errorsApi.listProjectErrors).toHaveBeenCalledWith(
      'acme',
      'p1',
      expect.objectContaining({ direction: 'asc', sort: 'events' }),
      expect.anything(),
    )
  })

  it('leaves the sort of the projects table in the URL', async () => {
    at('/x?psort=project&pdir=desc')
    render(tab())
    await screen.findByText('Boom a')
    expect(window.location.search).toBe('?psort=project&pdir=desc')
  })

  it('applies a column filter from the URL', async () => {
    at('/x?state=Regressed')
    render(tab())
    await screen.findByText('Boom b')
    expect(screen.queryByText('Boom a')).not.toBeInTheDocument()
  })

  it('says when no provider is connected', async () => {
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([])
    render(tab())
    await screen.findByText('No error provider is connected')
    expect(errorsApi.listProjectErrors).not.toHaveBeenCalled()
  })

  it.each([
    ['not_mapped', 'Ingest is not linked to a Sentry project'],
    ['credentials', 'Imbi cannot sign in to Sentry'],
    ['timeout', 'Sentry did not answer'],
  ])('shows the %s state', async (code, text) => {
    vi.mocked(errorsApi.listProjectErrors).mockRejectedValue(apiError(code))
    render(tab())
    await screen.findByText(text)
  })

  it.each([
    'The integration has no API key for this provider',
    'The provider rejected the credentials',
  ])('shows the credentials message: %s', async (message) => {
    vi.mocked(errorsApi.listProjectErrors).mockRejectedValue(
      apiError('credentials', { message }),
    )
    render(tab())
    await screen.findByText(message)
  })

  it('links an unmapped project with the picker', async () => {
    vi.mocked(errorsApi.listProjectErrors).mockRejectedValue(
      apiError('not_mapped'),
    )
    vi.mocked(errorsApi.listErrorProviderProjects).mockResolvedValue([
      { id: 'ingest', name: 'ingest' },
    ])
    vi.mocked(endpoints.createProjectService).mockResolvedValue({} as never)
    render(tab())
    const link = await screen.findByRole('button', { name: 'Link project' })
    await waitFor(() => expect(link).toBeEnabled())
    fireEvent.click(link)
    await waitFor(() =>
      expect(endpoints.createProjectService).toHaveBeenCalledWith(
        'acme',
        'p1',
        { identifier: 'ingest', integration_slug: 'sentry' },
      ),
    )
  })

  it('offers the provider page on a timeout', async () => {
    vi.mocked(errorsApi.listProjectErrors).mockRejectedValue(
      apiError('timeout'),
    )
    render(tab())
    expect(
      await screen.findByRole('link', { name: 'Open in Sentry' }),
    ).toHaveAttribute('href', 'https://sentry.example.com/ingest')
  })

  it('holds the retry until the rate limit ends', async () => {
    vi.mocked(errorsApi.listProjectErrors).mockRejectedValue(
      apiError('rate_limited', { retry_after: 38 }),
    )
    render(tab())
    expect(
      await screen.findByRole('button', { name: 'Retry in 38 s' }),
    ).toBeDisabled()
  })

  it('shows the other provider when the selected one fails', async () => {
    at('/x?source=posthog')
    vi.mocked(endpoints.listProjectPlugins).mockResolvedValue([
      plugin('sentry', 'sentry'),
      plugin('posthog', 'posthog'),
    ])
    vi.mocked(errorsApi.listProjectErrors).mockImplementation(
      async (_o, _p, params) => {
        if (params.source === 'posthog') throw apiError('timeout')
        return list([row('a', 5, 'new')])
      },
    )
    render(tab())
    await screen.findByText('Boom a')
    await screen.findByText('PostHog did not answer.')
  })
})

const detail = {
  ...row('a', 1284, 'regressed'),
  activity: [],
  breakdowns: [],
  buckets: [],
  linked_issues: [],
  notes: [],
  severity: 'high' as const,
}

const event = {
  breadcrumbs: [
    { category: 'http', level: 'warning', message: 'GET 404' },
    { category: 'db', level: 'info', message: 'SELECT' },
  ],
  exceptions: [
    {
      frames: [
        {
          file: 'app.py',
          function: 'handle',
          in_app: true,
          line: 88,
          source_lines: [[88, 'secret_source = 1']] as [number, string][],
          variables: { account: 'secret_variable' },
        },
      ],
      type: 'TypeError',
      value: 'nope',
    },
  ],
  id: 'ev1',
  redacted: false,
  sections: [
    { fields: [{ name: 'email', value: 'secret@example.com' }], title: 'User' },
  ],
}

function renderDetail() {
  // The shared test client has gcTime 0. That can remove the event that the
  // page puts in the cache before the URL change reads it.
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return render(
    <QueryClientProvider client={client}>
      <ErrorDetailPage
        environment="all"
        errorId="a"
        project={
          {
            id: 'p1',
            name: 'Ingest',
            slug: 'ingest',
            team: { slug: 'platform' },
          } as Project
        }
        source="sentry"
      />
    </QueryClientProvider>,
  )
}

describe('ErrorDetailPage', () => {
  beforeEach(() => {
    vi.mocked(errorsApi.getProjectError).mockResolvedValue({
      deployments: [],
      detail,
      provider: 'sentry',
      source: 'sentry',
      ticket: null,
    })
    vi.mocked(errorsApi.getProjectErrorEvent).mockResolvedValue(event)
  })

  it('fetches the event of the URL and keeps its id there', async () => {
    at('/x?event=latest&range=30d')
    renderDetail()
    await screen.findByText('Copy link to this event')
    expect(errorsApi.getProjectErrorEvent).toHaveBeenCalledWith(
      expect.anything(),
      'latest',
      expect.anything(),
    )
    await waitFor(() => expect(window.location.search).toContain('eventId=ev1'))
    expect(errorsApi.getProjectErrorEvent).toHaveBeenCalledTimes(1)
    expect(errorsApi.getProjectError).toHaveBeenCalledWith(
      expect.anything(),
      '30d',
      expect.anything(),
    )
  })

  it('opens the first app frame, and keeps a closed one in the URL', async () => {
    renderDetail()
    const frame = await screen.findByRole('button', { name: /app.py:88/ })
    expect(frame).toHaveAttribute('aria-expanded', 'true')
    fireEvent.click(frame)
    await waitFor(() => expect(window.location.search).toContain('open=none'))
    // The URL changes before React renders it.
    await waitFor(() => expect(frame).toHaveAttribute('aria-expanded', 'false'))
  })

  it('sorts and searches the breadcrumbs from the URL', async () => {
    at('/x?bcsort=category&bcdir=asc')
    renderDetail()
    const table = await screen.findByRole('table')
    expect(within(table).getAllByRole('row')[1]).toHaveTextContent('db')
    fireEvent.change(
      screen.getByRole('searchbox', { name: 'Search breadcrumbs' }),
      { target: { value: '404' } },
    )
    await waitFor(() => expect(window.location.search).toContain('bcq=404'))
    // The URL changes before React renders it.
    await waitFor(() =>
      expect(within(table).queryByText('SELECT')).not.toBeInTheDocument(),
    )
  })

  it('says that private data is hidden', async () => {
    vi.mocked(errorsApi.getProjectErrorEvent).mockResolvedValue({
      exceptions: [],
      id: 'ev1',
      redacted: true,
    })
    renderDetail()
    await screen.findByText('error:sensitive:read')
    expect(screen.getAllByText('Hidden')).toHaveLength(4)
  })

  it('loads the blocks apart: an event failure keeps the header', async () => {
    vi.mocked(errorsApi.getProjectErrorEvent).mockRejectedValue(
      apiError('timeout'),
    )
    renderDetail()
    await screen.findByRole('heading', { name: 'Boom a' })
    await screen.findByText('Sentry did not answer')
  })

  it('opens the ticket dialog from the URL', async () => {
    at('/x?ticket=new')
    renderDetail()
    const dialog = await screen.findByRole('dialog')
    expect(dialog).toHaveTextContent('are not copied')
    expect(dialog).toHaveTextContent('Filled in from the error')
    expect(screen.queryByLabelText('Subject')).not.toBeInTheDocument()
    fireEvent.click(within(dialog).getByRole('button', { name: 'Edit' }))
    expect(screen.getByLabelText('Subject')).toHaveValue('Boom a in handle')
  })

  it('links the release, its comparison and the deployment', async () => {
    vi.mocked(errorsApi.getProjectError).mockResolvedValue({
      deployments: [
        {
          environment: 'production',
          time: '2026-12-01T00:00:00Z',
          version: '2.1.0',
        },
      ],
      detail: {
        ...detail,
        buckets: [{ count: 1, time: '2026-12-01T00:00:00Z' }],
        first_release: 'ingest@2.1.0',
      },
      provider: 'sentry',
      source: 'sentry',
      ticket: null,
    })
    vi.mocked(releasesApi.getReleaseHistory).mockResolvedValue([
      release('2.1.0'),
      release('2.0.0'),
    ])
    renderDetail()
    expect(
      await screen.findByRole('link', { name: 'Compare 2.0.0 and 2.1.0' }),
    ).toHaveAttribute('href', 'https://github.com/o/r/compare/2.0.0...2.1.0')
    expect(screen.getByRole('link', { name: 'ingest@2.1.0' })).toHaveAttribute(
      'href',
      'https://github.com/o/r/releases/tag/2.1.0',
    )
    expect(
      screen.getByRole('link', { name: '2.1.0 to production' }),
    ).toHaveAttribute('href', '/projects/ingest/p1/deployments?env=production')
  })
})

describe('ticketPrefill', () => {
  it('copies no private data', () => {
    const prefill = ticketPrefill({
      detail,
      errorUrl: 'https://imbi.example.com/e',
      event,
      provider: 'Sentry',
      range: '7 days',
      team: 'platform',
    })
    const text = JSON.stringify(prefill)
    expect(text).not.toMatch(/secret|GET 404/)
    expect(prefill.title).toBe('Boom a in handle')
    expect(prefill.priority).toBe('high')
    expect(prefill.labels).toEqual(['error', 'regression'])
    expect(prefill.description).toContain('app.py:88 in handle')
  })
})

describe('trendSentence', () => {
  it('compares the second half of the range with the first', () => {
    expect(trendSentence([50, 50, 87, 87])).toBe(
      'Up 74%, second half of the range against the first',
    )
    expect(trendSentence([0, 0, 1, 2])).toBe(
      'Rising. No events in the first half of the range',
    )
    expect(trendSentence([0, 0])).toBeNull()
    expect(trendSentence([3])).toBeNull()
  })

  it('has no release links for a release Imbi does not have', () => {
    expect(releaseLinks([release('2.0.0')], '9.9.9')).toEqual({})
    expect(releaseLinks([release('2.0.0')], 'v2.0.0').compare).toBeUndefined()
  })
})

describe('firstSeenText', () => {
  it('names the deployment that the server found', () => {
    const deploy = {
      environment: 'production',
      time: '2026-12-01T00:00:00Z',
      version: '2.14.0',
    }
    expect(firstSeenText('2026-12-01T00:04:00Z', deploy)).toBe(
      'First seen 4 min after 2.14.0 reached production.',
    )
    expect(firstSeenText('2026-12-01T00:04:00Z', null)).toBeNull()
  })
})
