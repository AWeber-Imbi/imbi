import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  acceptInitiativeProposal,
  listInitiativeProposals,
  rejectInitiativeProposal,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Initiative, InitiativeProposal } from '@/types'

import { InitiativeDecisions } from '../InitiativeDecisions'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  acceptInitiativeProposal: vi.fn(),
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
  cost_usd: '0.10',
  created_at: '2026-12-18T00:00:00Z',
  decided_at: null,
  decided_by: null,
  id: 'p1',
  may_decide: true,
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
    expect(await screen.findByText('First')).toBeInTheDocument()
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
    expect(
      await screen.findByRole('link', { name: 'LEADS-9' }),
    ).toHaveAttribute('href', '/tickets/acme/LEADS-9')
    expect(screen.getByText('New title')).toBeInTheDocument()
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
          may_decide: false,
          status: 'applied',
        },
      ],
    })
    show()
    expect(await screen.findByText('Unknown action')).toBeInTheDocument()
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
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Gateway timeout',
    )
    expect(screen.getByText('Plan the leads work')).toBeInTheDocument()
  })
})
