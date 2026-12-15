import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import type { WorkflowSummary } from '@/components/workflows/types'
import { render, screen, within } from '@/test/utils'

import { AgentUsedByCard } from '../AgentUsedByCard'
import { agent } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listAgentDelegators: vi.fn(),
  listWorkflowsUsingAgent: vi.fn(),
}))

const permission = vi.hoisted(() => ({ workflowRead: true }))
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => permission.workflowRead,
}))

function workflow(overrides: Partial<WorkflowSummary> = {}): WorkflowSummary {
  return {
    active_trigger_types: ['manual'],
    active_version: 1,
    agent_ids: ['agt-1'],
    created_at: '2026-10-01T12:00:00Z',
    created_by: 'gavin@example.com',
    description: '',
    id: 'wf-1',
    latest_version: 1,
    name: 'Sentry triage',
    owner_team_name: 'Platform',
    owner_team_slug: 'platform',
    slug: 'sentry-triage',
    starred: false,
    status: 'active',
    tags: [],
    trigger_types: ['manual'],
    updated_at: '2026-10-01T12:00:00Z',
    ...overrides,
  }
}

describe('AgentUsedByCard', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    permission.workflowRead = true
  })

  it('shows the agents and hides workflows without workflow:read', async () => {
    permission.workflowRead = false
    vi.mocked(endpoints.listAgentDelegators).mockResolvedValue([
      agent({ id: 'agt-2', name: 'Dispatcher', slug: 'dispatcher' }),
    ])
    render(<AgentUsedByCard agent={agent()} />)
    expect(await screen.findByText('Dispatcher')).toBeInTheDocument()
    expect(endpoints.listWorkflowsUsingAgent).not.toHaveBeenCalled()
    expect(
      screen.getByText(/Workflows that use this agent are hidden/),
    ).toBeInTheDocument()
    expect(
      screen.queryByText('Could not load what uses this agent.'),
    ).not.toBeInTheDocument()
  })

  it('lists the workflows with their status and the parent agents', async () => {
    vi.mocked(endpoints.listWorkflowsUsingAgent).mockResolvedValue([
      workflow(),
      workflow({
        id: 'wf-2',
        name: 'Nightly sweep',
        owner_team_name: 'Ops',
        slug: 'nightly-sweep',
        status: 'paused',
      }),
    ])
    vi.mocked(endpoints.listAgentDelegators).mockResolvedValue([
      agent({ id: 'agt-2', name: 'Dispatcher', slug: 'dispatcher' }),
      // The agent itself, as its own subagent, is left out.
      agent(),
    ])
    render(<AgentUsedByCard agent={agent()} />)

    const flows = await screen.findByRole('region', { name: 'Workflows' })
    const triage = within(flows).getByRole('link', { name: 'Sentry triage' })
    expect(triage).toHaveAttribute('href', '/agents/workflows/sentry-triage')
    expect(within(flows).getByText('Active')).toBeInTheDocument()
    expect(within(flows).getByText('Platform')).toBeInTheDocument()
    expect(
      within(flows).getByRole('link', { name: 'Nightly sweep' }),
    ).toHaveAttribute('href', '/agents/workflows/nightly-sweep')
    expect(within(flows).getByText('Paused')).toBeInTheDocument()
    expect(within(flows).getByText('Ops')).toBeInTheDocument()

    const agents = screen.getByRole('region', { name: 'Agents' })
    expect(
      within(agents).getByRole('link', { name: 'Dispatcher' }),
    ).toHaveAttribute('href', '/agents/manage/dispatcher')
    expect(
      within(agents).queryByRole('link', { name: 'Mender' }),
    ).not.toBeInTheDocument()
    expect(screen.getByText('3')).toBeInTheDocument()

    expect(endpoints.listWorkflowsUsingAgent).toHaveBeenCalledWith(
      'acme',
      'agt-1',
      expect.anything(),
    )
    expect(endpoints.listAgentDelegators).toHaveBeenCalledWith(
      'acme',
      'agt-1',
      expect.anything(),
    )
  })

  it('shows the empty state when nothing uses the agent', async () => {
    vi.mocked(endpoints.listWorkflowsUsingAgent).mockResolvedValue([])
    vi.mocked(endpoints.listAgentDelegators).mockResolvedValue([agent()])
    render(<AgentUsedByCard agent={agent()} />)
    expect(
      await screen.findByText('Not used by any workflow or agent.'),
    ).toBeInTheDocument()
    expect(screen.queryByRole('region')).not.toBeInTheDocument()
  })

  it('shows an error when a list does not load', async () => {
    vi.mocked(endpoints.listWorkflowsUsingAgent).mockRejectedValue(
      new Error('boom'),
    )
    vi.mocked(endpoints.listAgentDelegators).mockResolvedValue([])
    render(<AgentUsedByCard agent={agent()} />)
    expect(
      await screen.findByText('Could not load what uses this agent.'),
    ).toBeInTheDocument()
  })
})
