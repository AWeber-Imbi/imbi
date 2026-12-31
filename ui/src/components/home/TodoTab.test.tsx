import { toast } from 'sonner'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { ApiError } from '@/api/client'
import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketListItem, TicketTodoItem, TodoProposal } from '@/types'

import { TodoTab } from './TodoTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  acceptInitiativeProposal: vi.fn(() => Promise.resolve({})),
  controlTicket: vi.fn(() => Promise.resolve({})),
  getTicket: vi.fn(() => Promise.resolve({ labels: ['bug'] })),
  getWorkNext: vi.fn(),
  handOffTicket: vi.fn(() => Promise.resolve({})),
  listAdminUsers: vi.fn(() =>
    Promise.resolve([{ display_name: 'Jenn F', email: 'jenn@x.com' }]),
  ),
  listAllTickets: vi.fn(),
  listOrganizationMembers: vi.fn(() =>
    Promise.resolve([
      { display_name: 'Ann', email: 'ann@x.io', is_active: true },
      { display_name: 'Bob', email: 'bob@x.io', is_active: true },
    ]),
  ),
  listReviewerCandidates: vi.fn(() =>
    Promise.resolve({ 'ann@x.io': 'ann', 'bob@x.io': 'bob' }),
  ),
  listTicketTodo: vi.fn(),
  nudgeTicket: vi.fn(() => Promise.resolve(undefined)),
  rankTicket: vi.fn(() => Promise.resolve({})),
  rejectInitiativeProposal: vi.fn(() => Promise.resolve({})),
  requestPullRequestReviewers: vi.fn(() => Promise.resolve()),
  setTicketProgressNote: vi.fn(() => Promise.resolve({})),
  setTicketStatus: vi.fn(() => Promise.resolve({})),
  unrankTicket: vi.fn(() => Promise.resolve({})),
  updateTicket: vi.fn(() => Promise.resolve({})),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('sonner', () => ({ toast: Object.assign(vi.fn(), { error: vi.fn() }) }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      email: 'Me@x.com',
      is_admin: true,
      organizations: [{ organization_slug: 'acme', permissions: [] }],
      permissions: [],
    },
  }),
}))

const todo = (over: Partial<TicketTodoItem>): TicketTodoItem => ({
  assignee: 'me@x.com',
  assignee_kind: 'person',
  dependents: 0,
  owner: 'me@x.com',
  priority: 'normal',
  projects: [],
  pull_requests: [],
  short_id: 'T-1',
  since: '2026-12-01T00:00:00Z',
  stage: 'go_no_go',
  status: 'open',
  target_hours: 168,
  title: 'A ticket',
  track: [],
  waited_hours: 10,
  ...over,
})

const proposal = (over: Partial<TodoProposal>): TodoProposal => ({
  actions: [],
  automatic: false,
  cost_usd: null,
  created_at: '2026-12-31T00:00:00Z',
  decided_at: null,
  decided_by: null,
  id: 'p-1',
  initiative: 'SDLC',
  initiative_name: 'SDLC flow',
  may_decide: true,
  outcome: 'pending',
  proposed_by: 'imbi-pm',
  score: 2,
  stage: 'decide',
  status: 'pending',
  summary: 'A proposal',
  target_hours: 4,
  waited_hours: 8,
  ...over,
})

const listed = (over: Partial<TicketListItem>) =>
  ({
    assignee: null,
    assignee_kind: 'person',
    backlog_rank: null,
    owner: 'me@x.com',
    priority: 'normal',
    projects: [],
    short_id: 'T-90',
    status: 'open',
    title: 'Listed',
    updated_at: '2026-12-08T00:00:00Z',
    ...over,
  }) as TicketListItem

const TICKETS = [
  todo({
    priority: 'urgent',
    projects: [{ id: 'p2', slug: 'api' }],
    pull_requests: [
      {
        number: 7,
        state: 'open',
        unshipped: false,
        url: 'https://github.com/o/api/pull/7',
      },
    ],
    short_id: 'T-10',
    stage: 'review',
    status: 'needs_review',
    target_hours: 24,
    title: 'Review the result',
  }),
  todo({
    projects: [{ id: 'p1', slug: 'avro' }],
    pull_requests: [
      {
        merged_at: '2026-11-30T00:00:00Z',
        number: 10,
        project_id: 'p1',
        release_version: '2.4.1',
        state: 'merged',
        unshipped: true,
        url: 'https://github.com/o/avro/pull/10',
      },
    ],
    short_id: 'T-11',
    stage: 'ship',
    target_hours: 24,
    title: 'Ship it',
    track: [
      {
        deployed_at: '2026-12-01T00:00:00Z',
        has_change: true,
        name: 'Testing',
        slug: 'testing',
        tag: '2.4.1',
      },
      {
        deployed_at: '2026-12-01T00:00:00Z',
        has_change: false,
        name: 'Staging',
        slug: 'staging',
        tag: '2.3.0',
      },
    ],
    waited_hours: 960,
  }),
  todo({ short_id: 'T-12', title: 'Decide on it' }),
  todo({
    assignee: 'me@x.com',
    progress_note: 'reading logs',
    short_id: 'T-14',
    stage: 'verify',
    status: 'in_progress',
    target_hours: 24,
    title: 'Check the fix',
  }),
  todo({
    short_id: 'T-13',
    stage: 'held',
    target_hours: null,
    title: 'Held one',
  }),
]

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(endpoints.getWorkNext).mockResolvedValue({ ticket: null })
  vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
    targets: {
      answer: 4,
      by_level: { high: 0.5, low: 2, medium: 1 },
      go_no_go: 168,
      review: 24,
      ship: 24,
    },
    tickets: TICKETS,
  })
  vi.mocked(endpoints.listAllTickets).mockImplementation((_org, params) =>
    Promise.resolve(
      params.handed_off
        ? [
            listed({
              assignee: 'pat@x.com',
              progress_note: 'exploring',
              return_step: 'verify',
              short_id: 'T-20',
              status: 'in_progress',
              title: 'With Pat',
            }),
            listed({
              assignee: 'sam@x.com',
              short_id: 'T-22',
              status: 'open',
              title: 'With Sam',
            }),
            listed({
              assignee_kind: 'agent',
              short_id: 'T-21',
              status: 'running',
              title: 'With an agent',
            }),
          ]
        : // The server filters the backlog and sends it in rank order.
          [
            listed({
              backlog_rank: 1,
              priority: 'high',
              short_id: 'T-30',
              title: 'First',
            }),
            listed({
              backlog_rank: 2,
              priority: 'normal',
              short_id: 'T-31',
              title: 'Second',
            }),
          ],
    ),
  )
})

describe('Proposals', () => {
  it('ranks a proposal with the tickets, and opens it to decide', async () => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      proposals: [proposal({ id: 'p-2', summary: 'Close SDLC-2' })],
      targets: {
        answer: 4,
        by_level: null,
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [
        todo({ score: 3, short_id: 'T-1', title: 'Higher' }),
        todo({ score: 1, short_id: 'T-2', title: 'Lower' }),
      ],
    })
    render(<TodoTab orgSlug="acme" />)
    const row = (await screen.findByText('Close SDLC-2')).closest('tr')!
    expect(row).toHaveTextContent(/^2/)
    expect(screen.getByRole('radio', { name: 'Decide 1' })).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull()
    fireEvent.click(within(row).getByRole('button', { name: 'Decide' }))
    expect(screen.getByRole('button', { name: 'Accept' })).toBeInTheDocument()
  })

  it('shows a proposal that ranks first as Do next, and accepts it', async () => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      proposals: [
        proposal({
          actions: [
            {
              action: {
                action: 'move_ticket',
                reason: 'All checks passed.',
                ticket: 'SDLC-1',
              },
              reason: null,
              state: 'pending',
              ticket: null,
            },
          ],
          summary: 'Move SDLC-1 to testing',
        }),
      ],
      targets: {
        answer: 4,
        by_level: null,
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [],
    })
    render(<TodoTab orgSlug="acme" />)
    const section = within(
      await screen.findByRole('region', { name: 'Do next' }),
    )
    expect(screen.getByText(/1 item waits/)).toBeInTheDocument()
    expect(section.getByText('All checks passed.')).toBeInTheDocument()
    expect(
      section.getByRole('link', { name: 'Move SDLC-1 to testing' }),
    ).toHaveAttribute('href', '/initiatives/SDLC/decisions/p-1')
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      proposals: [],
      targets: {
        answer: 4,
        by_level: null,
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [],
    })
    fireEvent.click(section.getByRole('button', { name: 'Accept' }))
    await waitFor(() =>
      expect(endpoints.acceptInitiativeProposal).toHaveBeenCalledWith(
        'acme',
        'SDLC',
        'p-1',
        [],
      ),
    )
    // The decided proposal leaves the list.
    await waitFor(() =>
      expect(
        screen.queryByRole('region', { name: 'Do next' }),
      ).not.toBeInTheDocument(),
    )
    expect(screen.getByText('Nothing waits on you.')).toBeInTheDocument()
  })
})

describe('Work next', () => {
  const offer = (assignee: null | string) =>
    vi.mocked(endpoints.getWorkNext).mockResolvedValue({
      ticket: {
        assignee,
        initiative: { key: 'ONB', level: 'high', name: 'Onboarding' },
        owner: 'sam@x.com',
        priority: 'normal',
        short_id: 'T-50',
        title: 'Build it',
      },
    })
  const waiting = (tickets: TicketTodoItem[]) =>
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets,
    })

  it('is not there while a ticket is past its target', async () => {
    offer(null)
    waiting([todo({ target_hours: 5, waited_hours: 6 })])
    render(<TodoTab orgSlug="acme" />)
    await screen.findByRole('region', { name: 'Do next' })
    expect(endpoints.getWorkNext).not.toHaveBeenCalled()
    expect(screen.queryByRole('region', { name: 'Work next' })).toBeNull()
  })

  it('takes and starts an unassigned ticket', async () => {
    offer(null)
    waiting([todo({})])
    render(<TodoTab orgSlug="acme" />)
    const line = await screen.findByRole('region', { name: 'Work next' })
    expect(line).toHaveTextContent('Onboarding (high)')
    fireEvent.click(within(line).getByRole('button', { name: /^Take/ }))
    await waitFor(() =>
      expect(endpoints.setTicketStatus).toHaveBeenCalledWith('acme', 'T-50', {
        status: 'in_progress',
      }),
    )
    expect(endpoints.handOffTicket).toHaveBeenCalledWith('acme', 'T-50', {
      assignee: 'Me@x.com',
      assignee_kind: 'person',
      only_unassigned: true,
    })
  })

  it('only starts a ticket that the user has', async () => {
    offer('me@x.com')
    waiting([])
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Start' }))
    await waitFor(() => expect(endpoints.setTicketStatus).toHaveBeenCalled())
    expect(endpoints.handOffTicket).not.toHaveBeenCalled()
  })
})

describe('Do next', () => {
  const PR = {
    created_at: '2026-01-01T00:00:00Z',
    number: 42,
    project_id: 'p1',
    state: 'open' as const,
    unshipped: false,
    url: 'https://github.com/o/demo-app/pull/42',
  }
  const card = async (over: Partial<TicketTodoItem>) => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [
        todo({
          short_id: 'T-60',
          stage: 'review',
          status: 'needs_review',
          target_hours: 24,
          title: 'Fix the importer',
          waited_hours: 168,
          ...over,
        }),
      ],
    })
    render(<TodoTab orgSlug="acme" />)
    return screen.findByRole('region', { name: 'Do next' })
  }

  it('shows the wait of a late review one time', async () => {
    const next = await card({ pull_requests: [PR] })
    expect(next).toHaveTextContent(/^Waiting 7 days · Past targetFix/)
    expect(next).toHaveTextContent('T-60 · demo-app#42')
    expect(
      within(next).getByRole('link', { name: 'demo-app#42' }),
    ).toHaveAttribute('href', PR.url)
    // No multiplier, short timer, stage label, or age of the pull request.
    expect(next).not.toHaveTextContent(/×|7d|Review(?! result)|open \d+ days/)
  })

  it('has the actions in order, with the note action last', async () => {
    const next = await card({ pull_requests: [PR] })
    expect(
      within(next)
        .getAllByRole('button')
        .map((b) => b.textContent),
    ).toEqual([
      'Accept and close',
      'Send back',
      'Request reviewer',
      'Add progress note',
    ])
    expect(
      within(next).getByRole('link', { name: 'Review result' }),
    ).toHaveAttribute('href', expect.stringContaining('T-60'))
  })

  it('leaves out the target and the pull request when there is none', async () => {
    const next = await card({ waited_hours: 1 })
    expect(next).toHaveTextContent(/^Waiting 1 hourFix the importerT-60Review/)
    expect(
      within(next).queryByRole('button', { name: 'Request reviewer' }),
    ).toBeNull()
  })

  it('keeps the urgency, the state, the project and the note', async () => {
    const next = await card({
      dependents: 2,
      handoff: {
        at: null,
        by: 'jenn@x.com',
        by_kind: 'human',
        note: 'Check the retry path.',
      },
      priority: 'urgent',
      projects: [{ id: 'p1', slug: 'importer' }],
      pull_requests: [{ ...PR, state: 'merged' }],
      summary_fields: [{ key: 'area', title: 'Area', value: 'data' }],
      track: [
        {
          deployed_at: '2026-12-01T00:00:00Z',
          has_change: true,
          name: 'Testing',
          slug: 'testing',
          tag: '2.4.1',
        },
      ],
    })
    expect(next).toHaveTextContent(
      'Waiting 7 days · Past target · Urgent, and 2 waiting on it',
    )
    expect(next).toHaveTextContent('T-60 · demo-app#42 merged · importer')
    expect(within(next).getByTitle('Area: data')).toBeInTheDocument()
    expect(within(next).getByText('Check the retry path.')).toBeInTheDocument()
    expect(await within(next).findByText('from Jenn F')).toBeInTheDocument()
    expect(within(next).getByText('2.4.1')).toBeInTheDocument()
  })

  it('keeps the multiplier and the timer on the other stages', async () => {
    const next = await card({ stage: 'verify', status: 'in_progress' })
    expect(next).toHaveTextContent('Verify · you7× past its target')
    expect(within(next).getByText('7d')).toBeInTheDocument()
    expect(within(next).getByText('7× its target')).toBeInTheDocument()
  })
})

describe('TodoTab', () => {
  it('shows Do next, the Then rows, Held and Handed off', async () => {
    render(<TodoTab orgSlug="acme" />)
    const next = await screen.findByRole('region', { name: 'Do next' })
    expect(within(next).getByText('Review the result')).toBeInTheDocument()
    expect(within(next).getByText(/Urgent/)).toBeInTheDocument()
    expect(screen.getByText(/4 tickets wait/)).toBeInTheDocument()
    expect(screen.getByRole('radio', { name: 'All 3' })).toBeInTheDocument()
    expect(screen.getByText('40× its target')).toBeInTheDocument()
    expect(
      screen.getByText(/\. Promote 2.4.1 to staging\./),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('link', { name: 'Promote 2.4.1 to staging' }),
    ).toHaveAttribute('href', '/projects/p1/deployments')
    const held = screen.getByRole('region', { name: 'Held' })
    expect(within(held).getByText('Held one')).toBeInTheDocument()
    const off = await screen.findByRole('region', { name: 'Handed off' })
    expect(endpoints.listAllTickets).toHaveBeenCalledWith(
      'acme',
      expect.objectContaining({ handed_off: true, limit: 100 }),
      expect.anything(),
    )
    expect(within(off).getByText('In flight')).toBeInTheDocument()
    expect(within(off).getByText('Coming back')).toBeInTheDocument()
    expect(within(off).getByText('→ Verify · you')).toBeInTheDocument()
    expect(within(off).getByText('exploring')).toBeInTheDocument()
    expect(
      screen.getByRole('radio', { name: 'Verify · you 1' }),
    ).toBeInTheDocument()
    expect(
      screen.queryByRole('radio', { name: /^Merge/ }),
    ).not.toBeInTheDocument()
  })

  it('shows the hand-off note and who sent it as what to do', async () => {
    const note = 'It needs review, merge and a www release.'
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [
        todo({
          handoff: { at: null, by: 'imbi-workflows', by_kind: 'system' },
          short_id: 'T-10',
          stage: 'review',
          status: 'needs_review',
          target_hours: 24,
          title: 'No note',
        }),
        todo({
          handoff: {
            at: new Date(2026, 11, 14, 12).toISOString(),
            by: 'jenn@x.com',
            by_kind: 'human',
            note,
          },
          short_id: 'T-39',
          title: 'With a note',
        }),
      ],
    })
    render(<TodoTab orgSlug="acme" />)
    const next = await screen.findByRole('region', { name: 'Do next' })
    // No note: the review card has no stage text, only who handed it over.
    expect(within(next).queryByText(/The work is back/)).toBeNull()
    expect(within(next).getByText('from Imbi')).toBeInTheDocument()
    const shown = await screen.findByText(note)
    expect(shown).toHaveAttribute('title', note)
    expect(shown).toHaveClass('line-clamp-3')
    expect(await screen.findByText('from Jenn F · Dec 14')).toBeInTheDocument()
    expect(screen.queryByText(/never ranked/)).not.toBeInTheDocument()
  })

  it('shows the summary fields of a row as chips', async () => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: TICKETS.map((t) =>
        t.short_id === 'T-12'
          ? {
              ...t,
              summary_fields: [
                {
                  key: 'stage',
                  title: 'Stage',
                  value: 'review',
                  'x-ui': { 'color-map': { review: 'amber' }, summary: true },
                },
              ],
            }
          : t,
      ),
    })
    render(<TodoTab orgSlug="acme" />)
    const row = (await screen.findByText('Decide on it')).closest('tr')!
    const chip = within(row).getByTitle('Stage: review')
    expect(chip).toHaveTextContent('Stage: review')
    expect(chip).toHaveClass('bg-warning')
    const other = screen.getByText('Ship it').closest('tr')!
    expect(within(other).queryByText('Stage:')).not.toBeInTheDocument()
  })

  it('formats a numeric summary field like the field', async () => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: TICKETS.map((t) =>
        t.short_id === 'T-12'
          ? {
              ...t,
              summary_fields: [
                {
                  key: 'done',
                  maximum: 100,
                  minimum: 0,
                  title: 'Done',
                  type: 'number',
                  value: 12.5,
                  'x-ui': { summary: true },
                },
              ],
            }
          : t,
      ),
    })
    render(<TodoTab orgSlug="acme" />)
    const row = (await screen.findByText('Decide on it')).closest('tr')!
    expect(within(row).getByTitle('Done: 12.50%')).toBeInTheDocument()
  })

  it('filters the Then rows by stage', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('radio', { name: 'Ship 1' }))
    expect(screen.getByText('Ship it')).toBeInTheDocument()
    expect(screen.queryByText('Decide on it')).not.toBeInTheDocument()
  })

  it('accepts and closes a ticket under review', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(
      within(await screen.findByRole('region', { name: 'Do next' })).getByRole(
        'button',
        { name: 'Accept and close' },
      ),
    )
    await waitFor(() =>
      expect(endpoints.setTicketStatus).toHaveBeenCalledWith('acme', 'T-10', {
        outcome: 'done_acted',
        status: 'closed',
      }),
    )
  })

  it('ranks in my backlog after the ticket above the default slot', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Rank' }))
    const panel = await screen.findByRole('group', {
      name: 'Rank T-12 in your backlog',
    })
    expect(endpoints.listAllTickets).toHaveBeenCalledWith(
      'acme',
      { group: 'queued', involved: true, limit: 100 },
      expect.anything(),
    )
    // Normal priority goes after First (high) and Second (normal).
    fireEvent.click(
      await within(panel).findByRole('button', { name: 'Rank at #3' }),
    )
    await waitFor(() =>
      expect(endpoints.rankTicket).toHaveBeenCalledWith('acme', 'T-12', 'T-31'),
    )
  })

  it('takes back a ticket from a person', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(
      (await screen.findAllByRole('button', { name: 'Take back' }))[0],
    )
    await waitFor(() =>
      expect(endpoints.handOffTicket).toHaveBeenCalledWith('acme', 'T-20', {
        assignee: 'me@x.com',
        assignee_kind: 'person',
      }),
    )
  })

  it('parks a Go / no-go ticket by adding the parked label', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Park' }))
    await waitFor(() =>
      expect(endpoints.updateTicket).toHaveBeenCalledWith('acme', 'T-12', {
        labels: ['bug', 'parked'],
      }),
    )
  })

  it('nudges only a Waiting person, and says when to nudge again', async () => {
    vi.mocked(endpoints.nudgeTicket).mockRejectedValue(
      new ApiError(
        429,
        'Too Many Requests',
        { detail: 'nudged recently' },
        new Headers({ 'Retry-After': '7000' }),
      ),
    )
    render(<TodoTab orgSlug="acme" />)
    const nudges = await screen.findAllByRole('button', { name: 'Nudge' })
    expect(nudges).toHaveLength(1)
    fireEvent.click(nudges[0])
    expect(
      await screen.findByText('Nudged; you can nudge again in 2 h'),
    ).toBeInTheDocument()
    expect(endpoints.nudgeTicket).toHaveBeenCalledWith('acme', 'T-22')
  })

  it('offers Undo after a rank, which unranks only that ticket', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Rank' }))
    fireEvent.click(await screen.findByRole('button', { name: 'Rank first' }))
    await waitFor(() => expect(toast).toHaveBeenCalled())
    const [message, options] = vi.mocked(toast).mock.calls[0] as unknown as [
      string,
      { action: { label: string; onClick: () => void } },
    ]
    expect(message).toBe('T-12 ranked in your backlog')
    expect(options.action.label).toBe('Undo')
    options.action.onClick()
    expect(endpoints.unrankTicket).toHaveBeenCalledWith('acme', 'T-12')
  })

  it('links each ticket title to its ticket', async () => {
    render(<TodoTab orgSlug="acme" />)
    const next = await screen.findByRole('region', { name: 'Do next' })
    expect(
      within(next).getByRole('link', { name: 'Review the result' }),
    ).toHaveAttribute('href', expect.stringContaining('T-10'))
    expect(
      await screen.findByRole('link', { name: 'With Pat' }),
    ).toHaveAttribute('href', expect.stringContaining('T-20'))
  })

  it('says a started person ticket is in progress', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Start' }))
    await waitFor(() =>
      expect(endpoints.setTicketStatus).toHaveBeenCalledWith('acme', 'T-12', {
        status: 'in_progress',
      }),
    )
    await waitFor(() =>
      expect(toast).toHaveBeenCalledWith('T-12 is in progress'),
    )
  })

  it('says a started agent ticket is ranked first, with Undo', async () => {
    vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
      targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
      tickets: [
        todo({ assignee: 'triage', assignee_kind: 'agent', short_id: 'T-40' }),
      ],
    })
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Start' }))
    await waitFor(() => expect(toast).toHaveBeenCalled())
    expect(endpoints.rankTicket).toHaveBeenCalledWith('acme', 'T-40', null)
    const [message, options] = vi.mocked(toast).mock.calls[0] as unknown as [
      string,
      { action: { label: string; onClick: () => void } },
    ]
    expect(message).toBe('T-40 ranked first in your backlog')
    options.action.onClick()
    expect(endpoints.unrankTicket).toHaveBeenCalledWith('acme', 'T-40')
  })

  it('explains the Go / no-go actions on hover', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.focus(await screen.findByRole('button', { name: 'Park' }))
    expect((await screen.findAllByText(/Set it aside/)).length).toBeGreaterThan(
      0,
    )
  })

  it('edits the progress note of a ticket assigned to me', async () => {
    render(<TodoTab orgSlug="acme" />)
    expect(await screen.findByText('reading logs')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Edit note' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Progress note' }), {
      target: { value: 'fix deployed' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(endpoints.setTicketProgressNote).toHaveBeenCalledWith(
        'acme',
        'T-14',
        'fix deployed',
      ),
    )
  })

  it('requests reviewers on the open pull request of a review row', async () => {
    render(<TodoTab orgSlug="acme" />)
    const next = await screen.findByRole('region', { name: 'Do next' })
    fireEvent.click(
      within(next).getByRole('button', { name: 'Request reviewer' }),
    )
    fireEvent.click(await screen.findByRole('option', { name: 'Ann' }))
    fireEvent.click(screen.getByRole('option', { name: 'Bob' }))
    fireEvent.click(screen.getByRole('button', { name: 'Request review' }))
    await waitFor(() =>
      expect(endpoints.requestPullRequestReviewers).toHaveBeenCalledWith(
        'acme',
        'p2',
        7,
        ['ann', 'bob'],
      ),
    )
    // Ship rows have a merged pull request: nothing to review.
    expect(
      screen.getAllByRole('button', { name: 'Request reviewer' }),
    ).toHaveLength(1)
  })
})
