import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketLink, TicketProject, TicketRelated } from '@/types'

import { TicketHrefProvider } from '../agentsNav'
import { TaskDetail } from '../TaskDetail'
import { EVENT_POLL_MS } from '../taskQueries'
import { TicketLinksTab } from '../TaskRelations'
import { agent } from './fixtures'
import { event, task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  addTicketLink: vi.fn(),
  getProjectsSlim: vi.fn(),
  getTicket: vi.fn(),
  getTicketRelations: vi.fn(),
  listAgents: vi.fn(),
  listTicketAttachments: vi.fn().mockResolvedValue([]),
  listTicketEvents: vi.fn(),
  listTicketLinks: vi.fn().mockResolvedValue([]),
  listTicketProjects: vi.fn(),
  removeTicketLink: vi.fn(),
  setTicketDependency: vi.fn(),
  setTicketParent: vi.fn(),
  setTicketProject: vi.fn(),
}))

const auth = {
  email: undefined as string | undefined,
  permissions: ['agent:read', 'ticket:manage'],
}

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      email: auth.email,
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: auth.permissions },
      ],
      permissions: auth.permissions,
    },
  }),
}))

function related(
  shortId: string,
  overrides: Partial<TicketRelated> = {},
): TicketRelated {
  return {
    agent_id: 'agt-1',
    created_at: '2026-10-08T12:00:00Z',
    linked_at: '2026-10-08T12:30:00Z',
    linked_by: 'dev@example.com',
    linked_by_kind: 'human',
    outcome: null,
    short_id: shortId,
    status: 'queued',
    title: `Task ${shortId}`,
    ...overrides,
  }
}

const RELATIONS = {
  children: [related('T-6', { linked_at: null, linked_by: null })],
  parent: related('T-4', { linked_at: null, linked_by: null }),
  required_by: [related('T-3', { status: 'running' })],
  requires: [related('T-2', { outcome: 'done_acted', status: 'closed' })],
  tree: { open: 3, root_short_id: 'T-4', root_title: 'Task T-4', tickets: 4 },
}

function project(overrides: Partial<TicketProject>): TicketProject {
  return {
    added_at: '2026-10-08T12:30:00Z',
    added_by: 'dev@example.com',
    added_by_kind: 'human',
    available: true,
    name: 'Feed Proxy',
    project_id: 'p-2',
    project_slug: 'feedproxy',
    ...overrides,
  }
}

const PROJECTS = [
  project({
    added_at: null,
    added_by: null,
    added_by_kind: null,
    name: 'Billing',
    project_id: 'proj-1',
    project_slug: 'billing',
  }),
  project({}),
  project({
    available: false,
    name: null,
    project_id: 'p-gone',
    project_slug: 'old-slug',
  }),
]

function slimProject(id: string, name: string, team: string) {
  return {
    id,
    name,
    slug: name.toLowerCase().replace(/ /g, '-'),
    team: { name: team, slug: team.toLowerCase() },
  } as unknown as endpoints.ProjectListItem
}

const PR: TicketLink = {
  added_at: '2026-10-08T12:00:00Z',
  added_by: 'agt-1',
  added_by_kind: 'agent',
  kind: 'pull_request',
  title: 'Fix the build',
  url: 'https://github.com/acme/app/pull/7',
}

const ADVISORY: TicketLink = {
  ...PR,
  kind: 'reference',
  title: 'Squid advisory (CVE-2026-47729)',
  url: 'https://github.com/squid/squid/security/advisories/GHSA-aaaa',
}

describe('Ticket links', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.email = undefined
    auth.permissions = ['agent:read', 'ticket:manage']
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue(RELATIONS)
    vi.mocked(endpoints.listTicketProjects).mockResolvedValue(PROJECTS)
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([PR, ADVISORY])
    vi.mocked(endpoints.setTicketDependency).mockResolvedValue(undefined)
    vi.mocked(endpoints.setTicketParent).mockResolvedValue(undefined)
    vi.mocked(endpoints.setTicketProject).mockResolvedValue(undefined)
    vi.mocked(endpoints.removeTicketLink).mockResolvedValue(undefined)
    vi.mocked(endpoints.addTicketLink).mockResolvedValue(PR)
    vi.mocked(endpoints.getTicket).mockImplementation(async (_org, id) =>
      task({ short_id: id, title: `Found ${id}` }),
    )
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      slimProject('proj-1', 'Billing', 'Payments'),
      slimProject('p-3', 'Billing API', 'Platform'),
      slimProject('p-4', 'Rundeck', 'SRE'),
    ])
  })

  async function renderTab(overrides: Parameters<typeof task>[0] = {}) {
    render(<TicketLinksTab orgSlug="acme" task={task(overrides)} />)
    await screen.findByRole('list', { name: 'Tickets' })
    await screen.findByRole('list', { name: 'Projects' })
    await screen.findByRole('list', { name: 'References' })
  }

  function type(value: string) {
    fireEvent.change(screen.getByLabelText('Link to add'), {
      target: { value },
    })
  }

  function click(name: RegExp | string, role = 'button') {
    fireEvent.click(screen.getByRole(role, { name }))
  }

  it('groups the links by type and filters them', async () => {
    await renderTab()
    const filter = screen.getByRole('radiogroup', {
      name: 'Filter links by type',
    })
    expect(
      within(filter)
        .getAllByRole('radio')
        .map((r) => r.textContent),
    ).toEqual([
      'All 9',
      'Projects 3',
      'Tickets 4',
      'Pull requests 1',
      'References 1',
    ])
    click(/^Pull requests/, 'radio')
    expect(screen.queryByRole('list', { name: 'Tickets' })).toBeNull()
    expect(
      screen.getByRole('list', { name: 'Pull requests' }),
    ).toBeInTheDocument()
  })

  it('shows the relation, state, and tree of each ticket', async () => {
    await renderTab()
    const rows = within(
      screen.getByRole('list', { name: 'Tickets' }),
    ).getAllByRole('listitem')
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringMatching(/^Task T-2T-2 · MenderRequiresCompleted/),
      expect.stringMatching(/^Task T-3T-3 · MenderRequired byRunning/),
      expect.stringMatching(/^Task T-4T-4 · MenderParent/),
      expect.stringMatching(/^Task T-6T-6 · MenderChild/),
    ])
    expect(
      screen.getByRole('link', { name: 'Tree: 3 of 4 tickets open' }),
    ).toHaveAttribute('href', '/tickets/acme/T-4')
  })

  it('links tickets in the inbox that shows the ticket', async () => {
    render(
      <TicketHrefProvider value={(_org, ...ticket) => `/p/${ticket.join('/')}`}>
        <TicketLinksTab orgSlug="acme" task={task()} />
      </TicketHrefProvider>,
    )
    expect(
      await screen.findByRole('link', { name: 'Tree: 3 of 4 tickets open' }),
    ).toHaveAttribute('href', '/p/T-4')
  })

  it.each([
    ['requires T-2', 'setTicketDependency', ['acme', 'T-1', 'T-2', false]],
    ['required by T-3', 'setTicketDependency', ['acme', 'T-3', 'T-1', false]],
    ['parent T-4', 'setTicketParent', ['acme', 'T-1', null]],
    ['child T-6', 'setTicketParent', ['acme', 'T-6', null]],
    ['old-slug', 'setTicketProject', ['acme', 'T-1', 'p-gone', false]],
  ] as const)('unlinks %s', async (name, call, args) => {
    await renderTab()
    click(`Unlink ${name}`)
    await waitFor(() => expect(endpoints[call]).toHaveBeenCalledWith(...args))
  })

  it('shows a project that is gone without a link', async () => {
    await renderTab()
    expect(screen.getByText('No longer available')).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'old-slug' })).toBeNull()
    expect(screen.getByRole('link', { name: 'Feed Proxy' })).toHaveAttribute(
      'href',
      '/projects/feedproxy/p-2',
    )
  })

  it("removes a child ticket's link from the child", async () => {
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([
      { ...PR, via: 'T-9' },
      ADVISORY,
    ])
    await renderTab()
    expect(screen.getByRole('link', { name: 'T-9' })).toBeInTheDocument()
    expect(screen.getByText(/^acme\/app/)).toBeInTheDocument()
    expect(screen.getByText('Security advisory')).toBeInTheDocument()
    click('Remove Fix the build')
    await waitFor(() =>
      expect(endpoints.removeTicketLink).toHaveBeenCalledWith(
        'acme',
        'T-9',
        PR.url,
      ),
    )
  })

  it.each([
    ['open', 'Open'],
    ['draft', 'Draft'],
    ['merged', 'Merged'],
    ['closed', 'Closed'],
  ] as const)('shows the state of a pull request: %s', async (state, label) => {
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([
      { ...PR, state },
      ADVISORY,
    ])
    await renderTab()
    const prs = screen.getByRole('list', { name: 'Pull requests' })
    expect(within(prs).getByText(label)).toBeInTheDocument()
  })

  it('shows no state for a pull request that Imbi does not know', async () => {
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([
      { ...PR, state: null },
      ADVISORY,
    ])
    await renderTab()
    const prs = screen.getByRole('list', { name: 'Pull requests' })
    expect(within(prs).queryByText(/^(Open|Draft|Merged|Closed)$/)).toBeNull()
  })

  it('shows the open gates of a held ticket', async () => {
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue({
      ...RELATIONS,
      requires: [
        related('T-2', {
          gates: true,
          outcome: 'done_acted',
          status: 'closed',
        }),
        related('T-5', { gates: true }),
        related('T-7'),
      ],
    })
    await renderTab({ status: 'held' })
    expect(screen.getByText(/^Held: waiting on/).textContent).toBe(
      'Held: waiting on T-5',
    )
    expect(screen.getAllByText('Gating')).toHaveLength(2)
  })

  it('hides changes without ticket:manage', async () => {
    auth.permissions = ['agent:read']
    await renderTab()
    expect(screen.queryByRole('button')).toBeNull()
    expect(screen.queryByLabelText('Link to add')).toBeNull()
  })

  it('seals the projects and URLs of an archived ticket', async () => {
    await renderTab({ log_archived_at: '2026-10-09T00:00:00Z' })
    expect(screen.queryByRole('button', { name: /^Remove/ })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Unlink billing' })).toBeNull()
    type('https://example.com')
    expect(screen.getByRole('button', { name: 'Add link' })).toBeDisabled()
  })

  it('lets the owner only move the ticket without ticket:manage', async () => {
    auth.email = 'dev@example.com'
    auth.permissions = ['agent:read']
    await renderTab()
    expect(
      screen
        .getAllByRole('button', { name: /^(Unlink|Remove)/ })
        .map((b) => b.getAttribute('aria-label')),
    ).toEqual(['Unlink parent T-4'])
    type('T-50')
    await screen.findByText('Found T-50')
    expect(
      within(screen.getByRole('radiogroup', { name: 'Ticket relationship' }))
        .getAllByRole('radio')
        .map((r) => r.textContent),
    ).toEqual(['Parent'])
    click('Link ticket')
    await waitFor(() =>
      expect(endpoints.setTicketParent).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-50',
      ),
    )
  })

  it.each([
    ['https://github.com/acme/app/pull/8', 'pull_request'],
    ['https://gitlab.example.com/a/b/app/-/merge_requests/3', 'pull_request'],
    ['https://github.com/acme/app/blob/main/pull/7', 'reference'],
    ['https://wiki.example.com/runbook', 'reference'],
  ] as const)('adds %s as a %s', async (url, kind) => {
    await renderTab()
    type(url)
    click('Add link')
    await waitFor(() =>
      expect(endpoints.addTicketLink).toHaveBeenCalledWith('acme', 'T-1', {
        kind,
        title: null,
        url,
      }),
    )
    await waitFor(() =>
      expect(screen.getByLabelText('Link to add')).toHaveValue(''),
    )
  })

  it('links a ticket after a relation is chosen', async () => {
    await renderTab()
    type('t-50')
    await screen.findByText('Found T-50')
    expect(screen.getByRole('button', { name: 'Link ticket' })).toBeDisabled()
    click('Required by', 'radio')
    expect(screen.getByText('T-50 requires T-1')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('checkbox'))
    click('Link ticket')
    await waitFor(() =>
      expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
        'acme',
        'T-50',
        'T-1',
        true,
        true,
      ),
    )
  })

  it('offers a linked ticket only for another relation', async () => {
    await renderTab()
    type('T-2')
    expect(
      await screen.findByText('Already linked as Requires'),
    ).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'Requires' })).toBeDisabled()
    expect(screen.getByRole('radio', { name: 'Parent' })).toBeEnabled()
  })

  it('says when the ticket does not exist, or is this ticket', async () => {
    vi.mocked(endpoints.getTicket).mockRejectedValue(
      new ApiError(404, 'Not Found'),
    )
    await renderTab()
    type('T-404')
    expect(
      await screen.findByText('No ticket T-404 in this organization.'),
    ).toBeInTheDocument()
    type('T-1')
    expect(
      screen.getByText('A ticket cannot link to itself.'),
    ).toBeInTheDocument()
  })

  it('does not link this ticket when the page has it in the cache', async () => {
    vi.mocked(endpoints.listTicketEvents).mockResolvedValue([])
    render(<TaskDetail orgSlug="acme" shortId="T-1" tab="links" />)
    await screen.findByLabelText('Link to add')
    type('T-1')
    expect(
      screen.getByText('A ticket cannot link to itself.'),
    ).toBeInTheDocument()
    expect(screen.queryByRole('radio', { name: 'Parent' })).toBeNull()
  })

  it('reads the links again after a child is unlinked', async () => {
    await renderTab()
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([ADVISORY])
    click('Unlink child T-6')
    await waitFor(() =>
      expect(screen.queryByRole('list', { name: 'Pull requests' })).toBeNull(),
    )
  })

  it('offers a retry when the projects do not load', async () => {
    vi.mocked(endpoints.getProjectsSlim).mockRejectedValueOnce(
      new ApiError(500, 'Server Error'),
    )
    await renderTab()
    type('rundeck')
    expect(
      await screen.findByText(/Could not load the projects/),
    ).toBeInTheDocument()
    expect(screen.queryByText(/No project name/)).toBeNull()
    click('Try again')
    expect(await screen.findByText('Rundeck')).toBeInTheDocument()
  })

  it('links a project that is not linked yet', async () => {
    await renderTab()
    type('billing')
    const list = await screen.findByRole('list', { name: 'Matching projects' })
    const [billing, api] = await within(list).findAllByRole('button')
    // The exact slug is first, and it is linked.
    expect(billing).toHaveTextContent('Already linked')
    expect(screen.getByRole('button', { name: 'Link project' })).toBeDisabled()
    fireEvent.click(api)
    click('Link project')
    await waitFor(() =>
      expect(endpoints.setTicketProject).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'p-3',
        true,
      ),
    )
  })

  it('shows an empty state', async () => {
    vi.mocked(endpoints.listTicketProjects).mockResolvedValue([])
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([])
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue({
      children: [],
      parent: null,
      required_by: [],
      requires: [],
      tree: { open: 1, root_short_id: 'T-1', root_title: 'T', tickets: 1 },
    })
    render(<TicketLinksTab orgSlug="acme" task={task()} />)
    expect(await screen.findByText('No links.')).toBeInTheDocument()
  })

  it.each(['links', 'related', 'projects'])(
    'opens on /%s, with the count of every type',
    async (tab) => {
      vi.mocked(endpoints.listTicketEvents).mockResolvedValue([])
      render(<TaskDetail orgSlug="acme" shortId="T-1" tab={tab} />)
      const links = await screen.findByRole('tab', { name: /^Links/ })
      expect(links).toHaveAttribute('aria-selected', 'true')
      // One project on the ticket, four tickets, and two URLs.
      await waitFor(() => expect(links).toHaveTextContent('Links7'))
    },
  )

  it(
    'updates live from a relation event',
    async () => {
      const log = [event(1, 'task.created')]
      vi.mocked(endpoints.getTicket).mockResolvedValue(task())
      vi.mocked(endpoints.listTicketEvents).mockImplementation(
        async (_org, _id, afterSeq) => log.filter((e) => e.seq > afterSeq),
      )
      vi.mocked(endpoints.getTicketRelations).mockResolvedValue({
        ...RELATIONS,
        required_by: [],
      })
      render(<TaskDetail orgSlug="acme" shortId="T-1" tab="links" />)
      await screen.findByText('Task T-2')
      expect(screen.queryByText('Task T-3')).toBeNull()

      vi.mocked(endpoints.getTicketRelations).mockResolvedValue(RELATIONS)
      log.push(event(2, 'dependency.added', { side: 'prerequisite' }))
      expect(
        await screen.findByText(
          'Task T-3',
          {},
          { timeout: EVENT_POLL_MS + 2000 },
        ),
      ).toBeInTheDocument()
    },
    EVENT_POLL_MS + 5000,
  )

  it('reads the relations again for a relation event the task has seen', async () => {
    const log = [
      event(1, 'task.created'),
      event(2, 'dependency.added', { side: 'prerequisite' }),
    ]
    // The relations are read before the event that the task has seen,
    // and the events are read after it.
    let relationsRead = () => {}
    const gate = new Promise<void>((resolve) => (relationsRead = resolve))
    vi.mocked(endpoints.getTicket).mockResolvedValue(task({ last_seq: 2 }))
    vi.mocked(endpoints.listTicketEvents).mockImplementation(
      async (_org, _id, afterSeq) => {
        await gate
        return log.filter((e) => e.seq > afterSeq)
      },
    )
    vi.mocked(endpoints.getTicketRelations)
      .mockImplementationOnce(async () => {
        relationsRead()
        return { ...RELATIONS, required_by: [] }
      })
      .mockResolvedValue(RELATIONS)
    render(<TaskDetail orgSlug="acme" shortId="T-1" tab="links" />)
    expect(await screen.findByText('Task T-3')).toBeInTheDocument()
  })
})
