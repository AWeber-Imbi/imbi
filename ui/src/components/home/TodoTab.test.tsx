import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { TicketListItem, TicketTodoItem } from '@/types'

import { TodoTab } from './TodoTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  controlTicket: vi.fn(() => Promise.resolve({})),
  handOffTicket: vi.fn(() => Promise.resolve({})),
  listTickets: vi.fn(),
  listTicketTodo: vi.fn(),
  rankTicket: vi.fn(() => Promise.resolve({})),
  setTicketStatus: vi.fn(() => Promise.resolve({})),
}))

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
        number: 10,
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
        name: 'Testing',
        slug: 'testing',
        tag: '2.4.1',
      },
      {
        deployed_at: '2026-12-01T00:00:00Z',
        name: 'Staging',
        slug: 'staging',
        tag: '2.3.0',
      },
    ],
    waited_hours: 960,
  }),
  todo({ short_id: 'T-12', title: 'Decide on it' }),
  todo({
    short_id: 'T-13',
    stage: 'held',
    target_hours: null,
    title: 'Held one',
  }),
]

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(endpoints.listTicketTodo).mockResolvedValue({
    targets: { answer: 4, go_no_go: 168, review: 24, ship: 24 },
    tickets: TICKETS,
  })
  vi.mocked(endpoints.listTickets).mockImplementation((_org, params) =>
    Promise.resolve(
      params.mine
        ? [
            listed({
              assignee: 'pat@x.com',
              short_id: 'T-20',
              status: 'in_progress',
              title: 'With Pat',
            }),
            listed({
              assignee_kind: 'agent',
              short_id: 'T-21',
              status: 'running',
              title: 'With an agent',
            }),
          ]
        : [
            listed({
              backlog_rank: 2,
              priority: 'normal',
              short_id: 'T-31',
              title: 'Second',
            }),
            listed({
              backlog_rank: 1,
              priority: 'high',
              short_id: 'T-30',
              title: 'First',
            }),
            listed({
              backlog_rank: 3,
              owner: 'pat@x.com',
              short_id: 'T-32',
              title: 'Not mine',
            }),
          ],
    ),
  )
})

describe('TodoTab', () => {
  it('shows Do next, the Then rows, Held and Handed off', async () => {
    render(<TodoTab orgSlug="acme" />)
    const next = await screen.findByRole('region', { name: 'Do next' })
    expect(within(next).getByText('Review the result')).toBeInTheDocument()
    expect(within(next).getByText('urgent')).toBeInTheDocument()
    expect(screen.getByText(/3 tickets wait/)).toBeInTheDocument()
    expect(screen.getByRole('button', { name: 'All 2' })).toBeInTheDocument()
    expect(screen.getByText('40× its target')).toBeInTheDocument()
    expect(screen.getByText(/Promote 2.4.1 to staging/)).toBeInTheDocument()
    expect(
      screen.getByRole('link', { name: 'Promote to staging' }),
    ).toHaveAttribute('href', '/projects/p1/deployments')
    const held = screen.getByRole('region', { name: 'Held' })
    expect(within(held).getByText('Held one')).toBeInTheDocument()
    const off = await screen.findByRole('region', { name: 'Handed off' })
    expect(within(off).getByText('In flight')).toBeInTheDocument()
    expect(within(off).getByText('Coming back')).toBeInTheDocument()
  })

  it('filters the Then rows by stage', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Ship 1' }))
    expect(screen.getByText('Ship it')).toBeInTheDocument()
    expect(screen.queryByText('Decide on it')).not.toBeInTheDocument()
  })

  it('accepts and closes a ticket under review', async () => {
    render(<TodoTab orgSlug="acme" />)
    fireEvent.click(
      await screen.findByRole('button', { name: 'Accept and close' }),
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
    expect(within(panel).queryByText('Not mine')).not.toBeInTheDocument()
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
    fireEvent.click(await screen.findByRole('button', { name: 'Take back' }))
    await waitFor(() =>
      expect(endpoints.handOffTicket).toHaveBeenCalledWith('acme', 'T-20', {
        assignee: 'me@x.com',
        assignee_kind: 'person',
      }),
    )
  })
})
