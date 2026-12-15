import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketProject, TicketRelated } from '@/types'

import { TaskDetail } from '../TaskDetail'
import { EVENT_POLL_MS } from '../taskQueries'
import {
  AssociatedProjectsTab,
  LinkProjectDialog,
  LinkTaskDialog,
  RelatedTasksTab,
  TicketLinksTab,
} from '../TaskRelations'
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
  listTickets: vi.fn(),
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

describe('Related tasks', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.email = undefined
    auth.permissions = ['agent:read', 'ticket:manage']
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue(RELATIONS)
    vi.mocked(endpoints.setTicketDependency).mockResolvedValue(undefined)
    vi.mocked(endpoints.setTicketParent).mockResolvedValue(undefined)
  })

  it('reads each dependency both ways, and the tree', async () => {
    render(<RelatedTasksTab orgSlug="acme" task={task()} />)
    const list = await screen.findByRole('list', { name: 'Related tickets' })
    const rows = await within(list).findAllByRole('listitem')
    expect(rows.map((r) => r.textContent)).toEqual([
      expect.stringMatching(/^Requiresblocked byT-2Task T-2MenderCompleted/),
      expect.stringMatching(/^Required byblocksT-3Task T-3MenderRunning/),
      expect.stringMatching(/^ParenttreeT-4/),
      expect.stringMatching(/^ChildtreeT-6/),
    ])
    expect(screen.getByText(/: 3 of 4 tickets open$/).textContent).toBe(
      'Tree of T-4 Task T-4: 3 of 4 tickets open',
    )
    expect(within(rows[0]).getByRole('link')).toHaveAttribute(
      'href',
      '/tickets/acme/T-2',
    )
    // A child moves from its own ticket only.
    expect(within(rows[3]).queryByRole('button')).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Remove parent T-4' }))
    await waitFor(() =>
      expect(endpoints.setTicketParent).toHaveBeenCalledWith(
        'acme',
        'T-1',
        null,
      ),
    )

    fireEvent.click(screen.getByRole('button', { name: 'Remove requires T-2' }))
    await waitFor(() =>
      expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-2',
        false,
      ),
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Remove required by T-3' }),
    )
    await waitFor(() =>
      expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
        'acme',
        'T-3',
        'T-1',
        false,
      ),
    )
  })

  it('shows the full title of a truncated row on hover', async () => {
    const title = 'A long ticket title that the row cuts off at its width'
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue({
      ...RELATIONS,
      requires: [related('T-2', { title })],
    })
    render(<RelatedTasksTab orgSlug="acme" task={task()} />)
    expect(await screen.findByText(title)).toHaveAttribute('title', title)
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
    render(<RelatedTasksTab orgSlug="acme" task={task({ status: 'held' })} />)
    expect((await screen.findByText(/^Held: waiting on/)).textContent).toBe(
      'Held: waiting on T-5',
    )
    expect(screen.getAllByText('gated by')).toHaveLength(2)
  })

  it('hides changes without ticket:manage', async () => {
    auth.permissions = ['agent:read']
    render(<RelatedTasksTab orgSlug="acme" task={task()} />)
    await screen.findByText('Task T-2')
    expect(screen.queryByRole('button')).toBeNull()
  })

  it('lets the owner move the task without ticket:manage', async () => {
    auth.email = 'dev@example.com'
    auth.permissions = ['agent:read']
    vi.mocked(endpoints.listTickets).mockResolvedValue([])
    render(<RelatedTasksTab orgSlug="acme" task={task()} />)
    await screen.findByText('Task T-2')
    expect(
      screen.getByRole('button', { name: 'Remove parent T-4' }),
    ).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: /Remove requires/ })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Link ticket' }))
    const relationship = screen.getByRole('radiogroup', {
      name: 'Relationship',
    })
    expect(
      within(relationship)
        .getAllByRole('radio')
        .map((r) => r.textContent),
    ).toEqual(['Parent'])
  })

  it('shows an empty state', async () => {
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue({
      children: [],
      parent: null,
      required_by: [],
      requires: [],
      tree: { open: 1, root_short_id: 'T-1', root_title: 'T', tickets: 1 },
    })
    render(<RelatedTasksTab orgSlug="acme" task={task()} />)
    expect(await screen.findByText('No related tickets.')).toBeInTheDocument()
    expect(screen.queryByText(/Tree of/)).toBeNull()
  })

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
      render(<TaskDetail orgSlug="acme" shortId="T-1" tab="related" />)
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
    render(<TaskDetail orgSlug="acme" shortId="T-1" tab="related" />)
    expect(await screen.findByText('Task T-3')).toBeInTheDocument()
  })
})

describe('Link task dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    vi.mocked(endpoints.setTicketDependency).mockResolvedValue(undefined)
    vi.mocked(endpoints.listTickets).mockResolvedValue([
      task(),
      task({ id: 'id-2', short_id: 'T-2', title: 'Linked already' }),
      task({ id: 'id-5', short_id: 'T-5', title: 'Ship the fix' }),
    ])
  })

  function renderDialog(onClose = vi.fn()) {
    render(
      <LinkTaskDialog
        exclude={new Set(['T-1', 'T-2'])}
        onClose={onClose}
        orgSlug="acme"
        shortId="T-1"
      />,
    )
    return onClose
  }

  it('links the chosen task in the chosen direction', async () => {
    const onClose = renderDialog()
    const list = await screen.findByRole('list', { name: 'Tickets' })
    // This task is not offered.
    expect(await within(list).findAllByRole('button')).toHaveLength(2)
    const link = screen.getByRole('button', { name: /^Link$/ })
    expect(link).toBeDisabled()

    fireEvent.click(within(list).getByRole('button', { name: /T-5/ }))
    expect(
      screen.getByText('T-1 requires T-5 · T-5 blocks T-1'),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('radio', { name: 'Blocks' }))
    expect(
      screen.getByText('T-5 requires T-1 · T-1 blocks T-5'),
    ).toBeInTheDocument()
    fireEvent.click(link)
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
      'acme',
      'T-5',
      'T-1',
      true,
      false,
    )
  })

  it('links a gating prerequisite', async () => {
    renderDialog()
    fireEvent.click(await screen.findByRole('button', { name: /T-5/ }))
    fireEvent.click(screen.getByRole('checkbox'))
    fireEvent.click(screen.getByRole('button', { name: /^Link$/ }))
    await waitFor(() =>
      expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-5',
        true,
        true,
      ),
    )
  })

  it('moves the task under the chosen parent', async () => {
    vi.mocked(endpoints.setTicketParent).mockResolvedValue(undefined)
    renderDialog()
    fireEvent.click(await screen.findByRole('button', { name: /T-5/ }))
    fireEvent.click(screen.getByRole('radio', { name: 'Parent' }))
    expect(screen.getByText('T-1 moves under T-5')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Link$/ }))
    await waitFor(() =>
      expect(endpoints.setTicketParent).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-5',
      ),
    )
  })

  it('offers a linked task only as the parent', async () => {
    vi.mocked(endpoints.setTicketParent).mockResolvedValue(undefined)
    renderDialog()
    fireEvent.click(await screen.findByRole('button', { name: /T-2/ }))
    expect(screen.getByRole('radio', { name: 'Requires' })).toBeDisabled()
    expect(screen.getByText('T-1 moves under T-2')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /^Link$/ }))
    await waitFor(() =>
      expect(endpoints.setTicketParent).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-2',
      ),
    )
  })

  it('blocked by is the requires direction', async () => {
    renderDialog()
    fireEvent.click(await screen.findByRole('button', { name: /T-5/ }))
    fireEvent.click(screen.getByRole('radio', { name: 'Blocked by' }))
    fireEvent.click(screen.getByRole('button', { name: /^Link$/ }))
    await waitFor(() =>
      expect(endpoints.setTicketDependency).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'T-5',
        true,
        false,
      ),
    )
  })

  it('searches by text', async () => {
    renderDialog()
    await screen.findByRole('button', { name: /T-5/ })
    fireEvent.change(screen.getByLabelText('Search tickets'), {
      target: { value: 'ship' },
    })
    await waitFor(() =>
      expect(endpoints.listTickets).toHaveBeenCalledWith(
        'acme',
        { limit: 20, q: 'ship' },
        expect.anything(),
      ),
    )
  })
})

describe('Associated projects', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.permissions = ['agent:read', 'ticket:manage']
    vi.mocked(endpoints.listTicketProjects).mockResolvedValue(PROJECTS)
    vi.mocked(endpoints.setTicketProject).mockResolvedValue(undefined)
  })

  it('shows every project as removable, and removes one', async () => {
    render(<AssociatedProjectsTab orgSlug="acme" task={task()} />)
    const list = await screen.findByRole('list', {
      name: 'Associated projects',
    })
    const [first, second, gone] = await within(list).findAllByRole('listitem')
    expect(within(first).queryByText('Primary')).toBeNull()
    expect(
      within(first).getByRole('button', { name: 'Remove project billing' }),
    ).toBeInTheDocument()
    expect(within(second).getByRole('link')).toHaveAttribute(
      'href',
      '/projects/feedproxy/p-2',
    )
    // A deleted project: its slug snapshot, no link.
    expect(within(gone).getByText('No longer available')).toBeInTheDocument()
    expect(within(gone).getAllByText('old-slug')).not.toHaveLength(0)
    expect(within(gone).queryByRole('link')).toBeNull()

    fireEvent.click(
      screen.getByRole('button', { name: 'Remove project old-slug' }),
    )
    await waitFor(() =>
      expect(endpoints.setTicketProject).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'p-gone',
        false,
      ),
    )
  })

  it('cannot change an archived task', async () => {
    render(
      <AssociatedProjectsTab
        orgSlug="acme"
        task={task({ log_archived_at: '2026-10-09T00:00:00Z' })}
      />,
    )
    await screen.findByText('Feed Proxy')
    expect(screen.queryByRole('button')).toBeNull()
  })
})

describe('Links', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.permissions = ['agent:read', 'ticket:manage']
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([
      {
        added_at: '2026-10-08T12:00:00Z',
        added_by: 'agt-1',
        added_by_kind: 'agent',
        kind: 'pull_request',
        title: 'Fix the build',
        url: 'https://github.com/acme/app/pull/7',
      },
    ])
    vi.mocked(endpoints.addTicketLink).mockResolvedValue(
      {} as Awaited<ReturnType<typeof endpoints.addTicketLink>>,
    )
    vi.mocked(endpoints.removeTicketLink).mockResolvedValue(undefined)
  })

  it('shows the link count on the Links tab', async () => {
    vi.mocked(endpoints.getTicket).mockResolvedValue(task())
    vi.mocked(endpoints.listTicketEvents).mockResolvedValue([])
    vi.mocked(endpoints.getTicketRelations).mockResolvedValue(RELATIONS)
    vi.mocked(endpoints.listAgents).mockResolvedValue([agent()])
    render(<TaskDetail orgSlug="acme" shortId="T-1" tab="links" />)
    const tab = await screen.findByRole('tab', { name: /^Links/ })
    await waitFor(() => expect(tab).toHaveTextContent('Links1'))
  })

  it('lists, adds, and removes links', async () => {
    render(<TicketLinksTab orgSlug="acme" task={task()} />)
    const link = await screen.findByRole('link', { name: 'Fix the build' })
    expect(link).toHaveAttribute('href', 'https://github.com/acme/app/pull/7')
    expect(link).toHaveAttribute('rel', 'noopener noreferrer')

    fireEvent.change(screen.getByLabelText('URL'), {
      target: { value: 'https://wiki.example.com/runbook' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Add link' }))
    await waitFor(() =>
      expect(endpoints.addTicketLink).toHaveBeenCalledWith('acme', 'T-1', {
        kind: 'reference',
        title: null,
        url: 'https://wiki.example.com/runbook',
      }),
    )

    fireEvent.click(
      screen.getByRole('button', { name: 'Remove link Fix the build' }),
    )
    await waitFor(() =>
      expect(endpoints.removeTicketLink).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'https://github.com/acme/app/pull/7',
      ),
    )
  })

  it("marks a child ticket's link and does not remove it here", async () => {
    vi.mocked(endpoints.listTicketLinks).mockResolvedValue([
      {
        added_at: '2026-10-08T12:00:00Z',
        added_by: 'agt-1',
        added_by_kind: 'agent',
        kind: 'pull_request',
        title: 'Fix the build',
        url: 'https://github.com/acme/app/pull/7',
        via: 'T-9',
      },
    ])
    render(<TicketLinksTab orgSlug="acme" task={task()} />)
    await screen.findByRole('link', { name: 'Fix the build' })
    expect(screen.getByRole('link', { name: 'T-9' })).toBeInTheDocument()
    expect(
      screen.queryByRole('button', { name: 'Remove link Fix the build' }),
    ).toBeNull()
  })

  it('cannot change links without ticket:manage', async () => {
    auth.permissions = ['agent:read']
    render(<TicketLinksTab orgSlug="acme" task={task()} />)
    await screen.findByRole('link', { name: 'Fix the build' })
    expect(screen.queryByRole('button')).toBeNull()
  })
})

describe('Link project dialog', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.setTicketProject).mockResolvedValue(undefined)
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([
      slimProject('proj-1', 'Billing', 'Payments'),
      slimProject('p-3', 'Subscriber API', 'Platform'),
      slimProject('p-4', 'Rundeck', 'SRE'),
    ])
  })

  it('links a project that is not linked yet', async () => {
    const onClose = vi.fn()
    render(
      <LinkProjectDialog
        exclude={new Set(['proj-1'])}
        onClose={onClose}
        orgSlug="acme"
        shortId="T-1"
      />,
    )
    const list = await screen.findByRole('list', { name: 'Projects' })
    await within(list).findByText('Rundeck')
    expect(within(list).queryByText('Billing')).toBeNull()
    fireEvent.change(screen.getByLabelText('Search projects'), {
      target: { value: 'platform' },
    })
    expect(within(list).queryByText('Rundeck')).toBeNull()
    const link = screen.getByRole('button', { name: /^Link project$/ })
    expect(link).toBeDisabled()
    fireEvent.click(within(list).getByRole('button', { name: /Subscriber/ }))
    expect(screen.getByText('Linking Subscriber API')).toBeInTheDocument()
    fireEvent.click(link)
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(endpoints.setTicketProject).toHaveBeenCalledWith(
      'acme',
      'T-1',
      'p-3',
      true,
    )
  })
})
