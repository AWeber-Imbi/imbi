import { beforeEach, describe, expect, it, vi } from 'vitest'

import {
  getInitiativeProposal,
  listInitiativeProposals,
  listPMRuns,
  postInitiativeMessage,
  runPMAgent,
} from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Initiative, InitiativeProposal, PMMessage } from '@/types'

import { InitiativePM } from '../InitiativePM'

const held = vi.hoisted(() => ({ permissions: new Set<string>() }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  getInitiativeProposal: vi.fn(),
  listInitiativeProposals: vi.fn(),
  listPMRuns: vi.fn(),
  postInitiativeMessage: vi.fn(),
  runPMAgent: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) => held.permissions.has(name),
}))

const fleet = { id: 'i1', key: 'FLEET', status: 'active' } as Initiative

beforeEach(() => {
  vi.clearAllMocks()
  held.permissions = new Set(['initiative:process', 'initiative:write'])
  vi.mocked(listInitiativeProposals).mockResolvedValue({ proposals: [] })
  localStorage.clear()
  vi.mocked(listPMRuns).mockResolvedValue({
    messages: [
      {
        author: 'imbi-pm',
        body: 'All is on track.',
        claim: 'c1',
        created_at: '2026-12-25T12:00:00Z',
        id: 'm1',
        kind: 'pm',
        reasoning: 'No ticket waits.',
      } as PMMessage,
    ],
  })
  vi.mocked(postInitiativeMessage).mockResolvedValue({} as PMMessage)
  vi.mocked(runPMAgent).mockResolvedValue({} as PMMessage)
})

describe('InitiativePM', () => {
  it('shows the reply and sends a message', async () => {
    render(<InitiativePM initiative={fleet} orgSlug="acme" />)
    expect(await screen.findByText('All is on track.')).toBeInTheDocument()
    expect(screen.getByText('No ticket waits.')).toBeInTheDocument()
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'Audit billing' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() =>
      expect(runPMAgent).toHaveBeenCalledWith('acme', 'FLEET', 'Audit billing'),
    )
  })

  it('sends the attached decision with an empty draft', async () => {
    window.history.pushState({}, '', '?about=p1')
    vi.mocked(getInitiativeProposal).mockResolvedValue({
      actions: [],
      id: 'p1',
      summary: 'Ask the owner',
    } as unknown as InitiativeProposal)
    render(<InitiativePM initiative={fleet} orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Send' }))
    await waitFor(() =>
      expect(runPMAgent).toHaveBeenCalledWith(
        'acme',
        'FLEET',
        expect.stringMatching(/^About the decision .*\(p1\):$/),
      ),
    )
    window.history.pushState({}, '', '/')
  })

  it('keeps a decision that was attached while the run was pending', async () => {
    window.history.pushState({}, '', '?about=p1')
    vi.mocked(getInitiativeProposal).mockImplementation(
      async (_org, _key, id) =>
        ({
          actions: [],
          id,
          summary: id,
        }) as unknown as InitiativeProposal,
    )
    let finish = () => {}
    vi.mocked(runPMAgent).mockReturnValue(
      new Promise((resolve) => {
        finish = () => resolve({} as PMMessage)
      }),
    )
    render(<InitiativePM initiative={fleet} orgSlug="acme" />)
    await screen.findByText('About: p1')
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    window.history.pushState({}, '', '?about=p2')
    fireEvent.popState(window)
    await screen.findByText('About: p2')
    finish()
    await waitFor(() =>
      expect(screen.getByRole('button', { name: 'Send' })).toBeEnabled(),
    )
    expect(window.location.search).toBe('?about=p2')
    window.history.pushState({}, '', '/')
  })

  it('runs and posts to people without initiative:process', async () => {
    held.permissions.delete('initiative:process')
    render(<InitiativePM initiative={fleet} orgSlug="acme" />)
    fireEvent.click(await screen.findByRole('button', { name: 'Run PM agent' }))
    expect(
      screen.queryByRole('radio', { name: 'Ask the PM' }),
    ).not.toBeInTheDocument()
    await waitFor(() =>
      expect(runPMAgent).toHaveBeenCalledWith('acme', 'FLEET', ''),
    )
    fireEvent.change(screen.getByRole('textbox'), {
      target: { value: 'Are these archived?' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Send' }))
    await waitFor(() =>
      expect(postInitiativeMessage).toHaveBeenCalledWith(
        'acme',
        'FLEET',
        'Are these archived?',
      ),
    )
  })

  it('shows the decision of a reply in its message', async () => {
    vi.mocked(listInitiativeProposals).mockResolvedValue({
      proposals: [
        {
          actions: [
            {
              action: {
                action: 'close_ticket',
                ticket: 'FLEET-1',
                title: 'Rank the fix',
              },
            },
          ],
          claim: 'c1',
          created_at: '2026-12-25T12:00:00Z',
          id: 'p1',
          may_decide: true,
          outcome: 'pending',
        } as unknown as InitiativeProposal,
      ],
    })
    render(<InitiativePM initiative={fleet} orgSlug="acme" />)
    const reply = (await screen.findByText('All is on track.')).closest(
      'article',
    )
    expect(reply).toHaveTextContent('Rank the fix')
    expect(reply).toHaveTextContent(/close.ticket FLEET-1/i)
    expect(screen.getAllByRole('article')).toHaveLength(1)
    expect(screen.getByRole('button', { name: 'Accept' })).toBeInTheDocument()
  })
})
