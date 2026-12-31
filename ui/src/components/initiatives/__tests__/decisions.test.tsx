import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  acceptInitiativeProposal,
  countInitiativeProposals,
  getInitiativeProposal,
  listInitiativeProposals,
  rejectInitiativeProposal,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { Initiative, InitiativeProposal } from '@/types'

import { InitiativeDecisions } from '../InitiativeDecisions'
import { proposalTitle } from '../proposalParts'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  acceptInitiativeProposal: vi.fn(),
  countInitiativeProposals: vi.fn(),
  getInitiativeProposal: vi.fn(),
  listInitiativeProposals: vi.fn(),
  rejectInitiativeProposal: vi.fn(),
}))

const action = (title: string) => ({
  action: { action: 'create_ticket', reason: 'Needed.', title },
  reason: null,
  state: 'pending' as const,
  ticket: null,
})

const proposal: InitiativeProposal = {
  actions: [action('First'), action('Second'), action('Third')],
  automatic: false,
  cost_usd: '0.10',
  created_at: '2026-12-18T00:00:00Z',
  decided_at: null,
  decided_by: null,
  id: 'p1',
  may_decide: true,
  outcome: 'pending',
  proposed_by: 'imbi-pm',
  status: 'pending',
  summary: 'Plan the leads work',
}

const leads = { key: 'LEADS' } as Initiative

const show = () =>
  render(<InitiativeDecisions initiative={leads} open="p1" orgSlug="acme" />)

beforeEach(() => {
  vi.clearAllMocks()
  vi.mocked(listInitiativeProposals).mockResolvedValue({
    proposals: [proposal],
  })
  vi.mocked(countInitiativeProposals).mockResolvedValue({
    days: [],
    deciders: [],
    may_decide: false,
    outcomes: { pending: 1, refused: 1 },
    pending: 1,
  })
})

describe('InitiativeDecisions', () => {
  it('accepts the actions that the person did not clear', async () => {
    vi.mocked(acceptInitiativeProposal).mockResolvedValue(proposal)
    show()
    fireEvent.click(await screen.findByLabelText('Clear action 2'))
    fireEvent.click(screen.getByRole('button', { name: 'Accept the others' }))
    await waitFor(() =>
      expect(acceptInitiativeProposal).toHaveBeenCalledWith(
        'acme',
        'LEADS',
        'p1',
        [1],
      ),
    )
  })

  it('shows the stage of an action', async () => {
    vi.mocked(listInitiativeProposals).mockResolvedValue({
      proposals: [
        {
          ...proposal,
          actions: [
            {
              ...action('First'),
              action: { ...action('First').action, stage: 'implementing' },
            },
          ],
        },
      ],
    })
    show()
    expect(await screen.findByText('implementing')).toBeInTheDocument()
  })

  it('rejects with no body', async () => {
    vi.mocked(rejectInitiativeProposal).mockResolvedValue(proposal)
    show()
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }))
    await waitFor(() =>
      expect(rejectInitiativeProposal).toHaveBeenCalledWith(
        'acme',
        'LEADS',
        'p1',
      ),
    )
  })

  it('shows no buttons to a person who cannot decide', async () => {
    vi.mocked(listInitiativeProposals).mockResolvedValue({
      proposals: [{ ...proposal, may_decide: false }],
    })
    show()
    expect(await screen.findByRole('complementary')).toHaveTextContent('First')
    expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Reject' })).toBeNull()
    expect(screen.queryByLabelText('Clear action 1')).toBeNull()
  })

  it('shows the ticket and the new values of a pending change', async () => {
    vi.mocked(listInitiativeProposals).mockResolvedValue({
      proposals: [
        {
          ...proposal,
          actions: [
            {
              action: {
                action: 'change_ticket',
                reason: 'Clearer.',
                ticket: 'LEADS-9',
                title: 'New title',
              },
              reason: null,
              state: 'pending',
              ticket: null,
            },
          ],
        },
      ],
    })
    show()
    const panel = within(await screen.findByRole('complementary'))
    expect(panel.getByRole('link', { name: 'LEADS-9' })).toHaveAttribute(
      'href',
      '/tickets/acme/LEADS-9',
    )
    expect(panel.getAllByText('New title')).not.toHaveLength(0)
    expect(screen.getByText('1 action')).toBeInTheDocument()
  })

  it('shows a malformed refused action as unknown', async () => {
    vi.mocked(listInitiativeProposals).mockResolvedValue({
      proposals: [
        {
          ...proposal,
          actions: [
            {
              action: {},
              reason: 'Not an action of the PM agent.',
              state: 'refused',
              ticket: null,
            },
          ],
          automatic: true,
          may_decide: false,
          outcome: 'failed',
          status: 'applied',
        },
      ],
    })
    show()
    expect(await screen.findAllByText('Unknown action')).not.toHaveLength(0)
    expect(
      screen.getByText('Not an action of the PM agent.'),
    ).toBeInTheDocument()
    expect(screen.getByText('Applied at once')).toBeInTheDocument()
  })

  it('keeps the loaded proposals when the next page fails', async () => {
    vi.mocked(listInitiativeProposals)
      .mockResolvedValueOnce({ nextCursor: 'c2', proposals: [proposal] })
      .mockRejectedValueOnce(new Error('Gateway timeout'))
    show()
    const older = screen.findByRole('button', { name: 'Older' })
    await waitFor(async () => expect(await older).toBeEnabled())
    fireEvent.click(await older)
    expect(await screen.findByText(/Gateway timeout/)).toBeInTheDocument()
    expect(screen.getByRole('table')).toHaveTextContent('First +2 more')
  })

  it('moves the focus with the arrows and survives a lost page', async () => {
    const second = { ...proposal, id: 'p2', summary: 'Two' }
    // A full first page, with p1 as its last row.
    const first = Array.from({ length: 50 }, (_, i) =>
      i < 49 ? { ...proposal, id: `q${i}` } : proposal,
    )
    vi.mocked(listInitiativeProposals)
      .mockResolvedValueOnce({ nextCursor: 'c2', proposals: first })
      .mockResolvedValueOnce({ proposals: [second] })
      .mockResolvedValue({ proposals: first })
    vi.mocked(rejectInitiativeProposal).mockResolvedValue(second)
    vi.mocked(getInitiativeProposal).mockResolvedValue(second)
    render(<InitiativeDecisions initiative={leads} open="p1" orgSlug="acme" />)
    const older = await screen.findByRole('button', { name: 'Older' })
    await waitFor(() => expect(older).toBeEnabled())
    fireEvent.click(older)
    expect(await screen.findByText('51 to 51 of 2')).toBeInTheDocument()
    // `open` stays p1 here, so ArrowDown goes to p2 on the second page.
    fireEvent.click(screen.getByRole('button', { name: 'Newer' }))
    fireEvent.keyDown(screen.getByRole('table'), { key: 'ArrowDown' })
    const row = screen.getByRole('table').querySelector('[data-id="p2"] a')
    expect(row).toHaveFocus()
    // The refetch after a decision returns one page only.
    fireEvent.click(await screen.findByRole('button', { name: 'Reject' }))
    expect(await screen.findByText('1 to 50 of 2')).toBeInTheDocument()
  })

  it('titles a proposal from its first action', () => {
    expect(proposalTitle(proposal)).toBe('First +2 more')
    expect(proposalTitle({ ...proposal, actions: [] })).toBe(
      'Plan the leads work',
    )
  })

  it('says Waiting to a person who cannot decide', async () => {
    show()
    expect(await screen.findByText('Waiting 1')).toBeInTheDocument()
    expect(screen.queryByText(/Needs you 1/)).toBeNull()
  })

  it('opens a proposal that is not in the list', async () => {
    vi.mocked(getInitiativeProposal).mockResolvedValue({
      ...proposal,
      actions: [
        {
          ...action('Old one'),
          reason: 'create_ticket.after: Input should be a valid string',
          state: 'refused',
        },
      ],
      id: 'p2',
    })
    render(<InitiativeDecisions initiative={leads} open="p2" orgSlug="acme" />)
    expect(
      await screen.findByText(
        'The PM sent fields that this action does not accept.',
      ),
    ).toBeInTheDocument()
  })

  it('keeps the applied filter of an old link', async () => {
    window.history.pushState({}, '', '/?status=applied')
    render(<InitiativeDecisions initiative={leads} orgSlug="acme" />)
    await waitFor(() =>
      expect(listInitiativeProposals).toHaveBeenLastCalledWith(
        'acme',
        'LEADS',
        expect.objectContaining({ status: 'applied' }),
        expect.anything(),
      ),
    )
    window.history.pushState({}, '', '/')
  })

  it('sends the outcome tab to the API', async () => {
    render(<InitiativeDecisions initiative={leads} orgSlug="acme" />)
    fireEvent.click(await screen.findByText('Refused 1'))
    await waitFor(() =>
      expect(listInitiativeProposals).toHaveBeenLastCalledWith(
        'acme',
        'LEADS',
        expect.objectContaining({ outcome: ['refused'] }),
        expect.anything(),
      ),
    )
  })
})
