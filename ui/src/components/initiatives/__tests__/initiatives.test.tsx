import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  addTicketsToInitiative,
  createTicket,
  getInitiativeNumbers,
  listAllTickets,
  listInitiatives,
  listPoolShares,
  patchInitiative,
  setInitiativeStatus,
} from '@/api/endpoints'
import { InitiativesPage } from '@/pages/InitiativesPage'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { Initiative } from '@/types'

import { AddToInitiativeDialog } from '../AddToInitiativeDialog'
import { InitiativeNumbers } from '../InitiativeNumbers'
import { InitiativeSettings } from '../InitiativeSettings'
import { InitiativeTickets } from '../InitiativeTickets'
import { StatusActions } from '../StatusActions'
import { TeamShares } from '../TeamShares'

const held = vi.hoisted(() => ({ permissions: new Set<string>() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  addTicketsToInitiative: vi.fn(),
  createTicket: vi.fn(),
  getInitiativeNumbers: vi.fn(),
  getTicketSchema: vi.fn(async () => ({ sections: [] })),
  listAgents: vi.fn(async () => []),
  listAllTickets: vi.fn(async () => []),
  listInitiatives: vi.fn(),
  listOrganizationMembers: vi.fn(async () => []),
  listPoolShares: vi.fn(),
  listTeams: vi.fn(async () => []),
  listTicketLabels: vi.fn(async () => []),
  listTickets: vi.fn(async () => []),
  patchInitiative: vi.fn(),
  setInitiativeStatus: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, isAdmin: false }),
}))

const initiative = (over: Partial<Initiative> = {}): Initiative => ({
  agents_answer_requests: false,
  approval: { agent: null, role: null },
  assignees: { agents: [], people: [], teams: [] },
  auto_approve: false,
  cost_total: '12.50',
  created_at: '2026-12-01T00:00:00Z',
  created_by: 'ada@example.com',
  daily_digest: true,
  depends_on: [],
  description: 'The outcome',
  guidance: '',
  health: 'on_track',
  id: over.key ?? 'LEADS',
  key: 'LEADS',
  kind: 'bounded',
  level: 'medium',
  name: 'Sales leads',
  open_tickets: 3,
  roles: {},
  start_date: null,
  status: 'active',
  target_date: '2027-01-31',
  tickets: 4,
  updated_at: '2026-12-01T00:00:00Z',
  ...over,
})

beforeEach(() => {
  vi.clearAllMocks()
  held.permissions = new Set([
    'initiative:cancel',
    'initiative:level',
    'initiative:read',
    'initiative:write',
  ])
  vi.mocked(listPoolShares).mockResolvedValue({
    days: 30,
    shares: [
      {
        actual_share: 0.75,
        due_share: 0.5,
        initiative: {
          key: 'LEADS',
          level: 'medium',
          name: 'Sales leads',
          status: 'active',
        },
        starts: 3,
      },
      { actual_share: 0.25, due_share: null, initiative: null, starts: 1 },
    ],
  })
  vi.mocked(listInitiatives).mockResolvedValue([
    initiative(),
    initiative({ key: 'BIG', level: 'high', name: 'Big work' }),
    initiative({ health: null, key: 'OLD', name: 'Old', status: 'done' }),
  ])
})

const names = () =>
  screen
    .getAllByRole('row')
    .slice(1)
    .map((r) => within(r).getAllByRole('cell')[0].textContent)

describe('InitiativesPage', () => {
  it('lists the active initiatives, highest level first', async () => {
    render(<InitiativesPage />)
    await screen.findByText('Sales leads')
    expect(names()).toEqual(['Big workBIG', 'Sales leadsLEADS'])
    expect(screen.getAllByText('1/4')).toHaveLength(2)
    fireEvent.click(screen.getByRole('radio', { name: 'Done 1' }))
    await waitFor(() => expect(names()).toEqual(['OldOLD']))
  })
})

describe('the share of an initiative', () => {
  it('shows in the list, with the due share', async () => {
    render(<InitiativesPage />)
    expect(await screen.findByText('of 50% due')).toBeInTheDocument()
    expect(listPoolShares).toHaveBeenCalledWith(
      'acme',
      undefined,
      expect.anything(),
    )
  })

  it('shows on the team, with the tickets that have no initiative', async () => {
    render(<TeamShares orgSlug="acme" team="platform" />)
    expect(await screen.findByText('No initiative')).toBeInTheDocument()
    expect(names()).toEqual(['Sales leads', 'No initiative'])
    expect(screen.getByText('75%')).toBeInTheDocument()
  })
})

describe('InitiativeNumbers', () => {
  it('shows the cost, the split, and the time in stage', async () => {
    const day = new Date().toISOString().slice(0, 10)
    vi.mocked(getInitiativeNumbers).mockResolvedValue({
      costs: [{ cost_total: '12.50', short_id: 'T-1', title: 'Costly' }],
      done: [{ agents: 2, day, people: 1 }],
      end: day,
      pools: [
        {
          actual_share: 0.4,
          by_day: [{ day, starts: 2, total: 5 }],
          due_share: 0.5,
          kind: 'agents',
          starts: 2,
          team: null,
        },
      ],
      stages: [{ hours: 72, stage: 'code_review', tickets: 2 }],
      start: day,
    })
    render(<InitiativeNumbers initiative={initiative()} orgSlug="acme" />)
    expect(
      await screen.findByText('2 starts · 40% of all · 50% due now'),
    ).toBeInTheDocument()
    expect(screen.getAllByText('$12.50')).toHaveLength(2)
    expect(screen.getByText('Code review')).toBeInTheDocument()
    expect(screen.getByText('3d')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('radio', { name: '90 days' }))
    await waitFor(() =>
      expect(getInitiativeNumbers).toHaveBeenLastCalledWith(
        'acme',
        'LEADS',
        90,
        expect.anything(),
      ),
    )
  })
})

describe('InitiativeSettings', () => {
  it('sends only the fields that changed', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(initiative({ name: 'New' }))
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    const save = screen.getByRole('button', { name: 'Save changes' })
    expect(save).toBeDisabled()
    fireEvent.change(screen.getByLabelText(/^Name/), {
      target: { value: ' New ' },
    })
    fireEvent.click(screen.getByRole('radio', { name: 'High' }))
    fireEvent.click(save)
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/level', value: 'high' },
        { op: 'replace', path: '/name', value: 'New' },
      ]),
    )
  })

  it('gives a stream no target date', async () => {
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.click(screen.getByRole('radio', { name: 'Stream' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/kind', value: 'stream' },
        { op: 'replace', path: '/target_date', value: null },
      ]),
    )
  })

  it('refuses a key that the API refuses', () => {
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.change(screen.getByLabelText(/^Key/), {
      target: { value: '1X' },
    })
    expect(screen.getByRole('alert')).toHaveTextContent('2 to 10 letters')
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
  })

  it('locks the limits of the PM agent without initiative:process', () => {
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    expect(screen.getByLabelText(/^Spending cap/)).toBeDisabled()
    expect(screen.getByLabelText(/^Propose only/)).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Save PM agent' })).toBeNull()
  })

  it('saves the limits of the PM agent; blank is null', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    render(
      <InitiativeSettings
        initiative={initiative({ ticket_limit: 5 })}
        orgSlug="acme"
      />,
    )
    fireEvent.change(screen.getByLabelText(/^Spending cap/), {
      target: { value: '50' },
    })
    fireEvent.change(screen.getByLabelText(/^Ticket limit/), {
      target: { value: '' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/spending_cap', value: '50' },
        { op: 'replace', path: '/ticket_limit', value: null },
      ]),
    )
  })

  it('turns on agents answer requests', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.click(screen.getByLabelText(/^Agents answer requests/))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/agents_answer_requests', value: true },
      ]),
    )
  })

  it('turns on auto-approve and turns off the digest', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.click(screen.getByLabelText(/^Auto-approve proposals/))
    expect(screen.getByLabelText(/^Propose only/)).toBeDisabled()
    fireEvent.click(screen.getByLabelText(/^Post the daily digest/))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/auto_approve', value: true },
        { op: 'replace', path: '/daily_digest', value: false },
      ]),
    )
  })

  it('saves the role that approves proposals', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    render(
      <InitiativeSettings
        initiative={initiative({
          approval: { agent: 'reviewer', role: null },
          roles: { lead: 'ada@example.com' },
        })}
        orgSlug="acme"
      />,
    )
    // The agent list does not have the saved agent.
    expect(screen.getByLabelText('Approver agent')).toHaveTextContent(
      'reviewer',
    )
    fireEvent.click(screen.getByLabelText('Approver role'))
    fireEvent.click(screen.getByRole('option', { name: 'lead' }))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/approval/role', value: 'lead' },
      ]),
    )
  })

  it('sends only the PM fields that the person changed', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(patchInitiative).mockResolvedValue(initiative())
    const { rerender } = render(
      <InitiativeSettings initiative={initiative()} orgSlug="acme" />,
    )
    // A refetch brings a change by a different person.
    rerender(
      <InitiativeSettings
        initiative={initiative({ slack_channel: 'C0123456789' })}
        orgSlug="acme"
      />,
    )
    fireEvent.change(screen.getByLabelText(/^Spending cap/), {
      target: { value: '5' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(patchInitiative).toHaveBeenCalledWith('acme', 'LEADS', [
        { op: 'replace', path: '/spending_cap', value: '5' },
      ]),
    )
  })

  it('refuses a limit that is not a whole number', () => {
    held.permissions.add('initiative:process')
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.change(screen.getByLabelText(/^Ticket limit/), {
      target: { value: 'abc' },
    })
    expect(screen.getByRole('alert')).toHaveTextContent('whole number')
    expect(screen.getByRole('button', { name: 'Save PM agent' })).toBeDisabled()
  })

  it.each([
    ['Ticket limit', '1001'],
    ['Spending cap', '1.1234567'],
    ['Spending cap', '100000000'],
  ])('refuses a %s of %s that the API refuses', (label, value) => {
    held.permissions.add('initiative:process')
    render(<InitiativeSettings initiative={initiative()} orgSlug="acme" />)
    fireEvent.change(screen.getByLabelText(new RegExp(`^${label}`)), {
      target: { value },
    })
    expect(screen.getByRole('button', { name: 'Save PM agent' })).toBeDisabled()
  })
})

describe('StatusActions', () => {
  it('says how many tickets a cancel closes, and confirms that number', async () => {
    vi.mocked(setInitiativeStatus).mockResolvedValue(initiative())
    render(<StatusActions initiative={initiative()} orgSlug="acme" />)
    // It has open tickets, so it cannot be done.
    expect(screen.queryByRole('button', { name: 'Mark as done' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Cancel initiative' }))
    const dialog = await screen.findByRole('alertdialog')
    expect(dialog).toHaveTextContent('This closes 3 open tickets as cancelled')
    expect(setInitiativeStatus).not.toHaveBeenCalled()
    fireEvent.click(
      within(dialog).getByRole('button', { name: 'Cancel initiative' }),
    )
    await waitFor(() =>
      expect(setInitiativeStatus).toHaveBeenCalledWith(
        'acme',
        'LEADS',
        'cancelled',
        3,
      ),
    )
  })

  it('shows no cancel without initiative:cancel', () => {
    held.permissions.delete('initiative:cancel')
    render(<StatusActions initiative={initiative()} orgSlug="acme" />)
    expect(screen.queryByRole('button')).toBeNull()
  })
})

describe('InitiativeTickets', () => {
  it('lists closed children under their parent', async () => {
    const row = (short_id: string, parent_short_id: null | string = null) =>
      ({
        id: short_id,
        parent_short_id,
        priority: 'normal',
        short_id,
        status: parent_short_id ? 'closed' : 'open',
        title: short_id,
        updated_at: '2026-12-01T00:00:00Z',
      }) as Awaited<ReturnType<typeof listAllTickets>>[number]
    vi.mocked(listAllTickets).mockResolvedValueOnce([
      row('T-4', 'T-1'),
      row('T-3', 'T-1'),
      row('T-2'),
      row('T-1'),
    ])
    render(<InitiativeTickets initiative={initiative()} orgSlug="acme" />)
    await screen.findAllByText('T-4')
    expect(
      screen.getAllByRole('link', { name: /^Open T-/ }).map((l) => l.ariaLabel),
    ).toEqual(['Open T-2', 'Open T-1', 'Open T-3', 'Open T-4'])
    expect(screen.getAllByText(/child of T-1/)).toHaveLength(2)
  })

  const newTicket = () => screen.queryByRole('button', { name: 'New ticket' })

  it('makes a ticket in the initiative, and refreshes its counts', async () => {
    held.permissions.add('ticket:create')
    vi.mocked(createTicket).mockResolvedValue({
      short_id: 'LEADS-5',
    } as Awaited<ReturnType<typeof createTicket>>)
    render(<InitiativeTickets initiative={initiative()} orgSlug="acme" />)
    fireEvent.click(newTicket()!)
    expect(
      await screen.findByRole('button', { name: /^Initiative\s*Sales leads/ }),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('radio', { name: 'Person' }))
    fireEvent.change(screen.getByLabelText(/Describe the work/), {
      target: { value: 'Sync leads' },
    })
    const lists = vi.mocked(listInitiatives).mock.calls.length
    fireEvent.click(screen.getByRole('button', { name: 'Create ticket' }))
    await waitFor(() =>
      expect(createTicket).toHaveBeenCalledWith(
        'acme',
        expect.objectContaining({ initiative: 'LEADS' }),
      ),
    )
    await waitFor(() =>
      expect(vi.mocked(listInitiatives).mock.calls.length).toBeGreaterThan(
        lists,
      ),
    )
  })

  it('offers no new ticket without ticket:create', () => {
    render(<InitiativeTickets initiative={initiative()} orgSlug="acme" />)
    expect(newTicket()).toBeNull()
  })

  it('offers no new ticket when the initiative has ended', () => {
    held.permissions.add('ticket:create')
    render(
      <InitiativeTickets
        initiative={initiative({ status: 'done' })}
        orgSlug="acme"
      />,
    )
    expect(newTicket()).toBeNull()
  })
})

describe('AddToInitiativeDialog', () => {
  it('moves the tickets that the filters find', async () => {
    vi.mocked(addTicketsToInitiative).mockResolvedValue({
      moved: 2,
      skipped: 0,
    })
    const onClose = vi.fn()
    render(
      <AddToInitiativeDialog
        count={2}
        filters={{ label: ['crm'] }}
        onClose={onClose}
        orgSlug="acme"
      />,
    )
    expect(
      screen.getByText('Add 2 tickets to an initiative'),
    ).toBeInTheDocument()
    fireEvent.click(screen.getByRole('combobox', { name: 'Initiative' }))
    // A done initiative takes no tickets.
    await screen.findByText('Sales leads (LEADS)')
    expect(screen.queryByText('Old (OLD)')).toBeNull()
    fireEvent.click(screen.getByText('Sales leads (LEADS)'))
    fireEvent.click(screen.getByRole('button', { name: 'Add to initiative' }))
    await waitFor(() => expect(onClose).toHaveBeenCalled())
    expect(addTicketsToInitiative).toHaveBeenCalledWith('acme', 'LEADS', {
      label: ['crm'],
    })
  })
})
