import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  acceptInitiativeProposal,
  listInitiativeProposals,
  rejectInitiativeProposal,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Initiative, InitiativeProposal } from '@/types'

import { InitiativeDecisions } from '../InitiativeDecisions'

const held = vi.hoisted(() => ({
  email: '',
  permissions: new Set<string>(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  acceptInitiativeProposal: vi.fn(),
  listInitiativeProposals: vi.fn(),
  rejectInitiativeProposal: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { email: held.email } }),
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
  proposed_by: 'imbi-pm',
  status: 'pending',
  summary: 'Plan the leads work',
}

const leads = (approval: Initiative['approval'] = {}) =>
  ({
    approval,
    key: 'LEADS',
    roles: { lead: 'ada@example.com' },
  }) as unknown as Initiative

beforeEach(() => {
  vi.clearAllMocks()
  held.email = 'ada@example.com'
  held.permissions = new Set(['initiative:read'])
  vi.mocked(listInitiativeProposals).mockResolvedValue({
    proposals: [proposal],
  })
})

describe('InitiativeDecisions', () => {
  it('accepts the actions that the person did not clear', async () => {
    vi.mocked(acceptInitiativeProposal).mockResolvedValue(proposal)
    render(
      <InitiativeDecisions
        initiative={leads({ role: 'lead' })}
        open="p1"
        orgSlug="acme"
      />,
    )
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

  it('rejects with no body', async () => {
    held.permissions.add('initiative:process')
    vi.mocked(rejectInitiativeProposal).mockResolvedValue(proposal)
    render(
      <InitiativeDecisions initiative={leads()} open="p1" orgSlug="acme" />,
    )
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
    // The role has a different person: initiative:process does not decide.
    held.email = 'bob@example.com'
    held.permissions.add('initiative:process')
    render(
      <InitiativeDecisions
        initiative={leads({ role: 'lead' })}
        open="p1"
        orgSlug="acme"
      />,
    )
    expect(await screen.findByText('First')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull()
    expect(screen.queryByRole('button', { name: 'Reject' })).toBeNull()
    expect(screen.queryByLabelText('Clear action 1')).toBeNull()
  })

  it('needs initiative:process when nobody has the role', async () => {
    render(
      <InitiativeDecisions initiative={leads()} open="p1" orgSlug="acme" />,
    )
    expect(await screen.findByText('Second')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Accept' })).toBeNull()
  })
})
