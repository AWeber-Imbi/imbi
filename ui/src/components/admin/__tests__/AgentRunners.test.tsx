import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen } from '@/test/utils'
import type { HarnessPool } from '@/types'

import { AgentRunners } from '../AgentRunners'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getEgressSyncStatus: vi.fn(),
  listHarnessPools: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { is_admin: true } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const NOW = new Date().toISOString()
const THREE_HOURS_AGO = new Date(Date.now() - 3 * 3_600_000).toISOString()

function pool(): HarnessPool {
  return {
    created_at: NOW,
    description: null,
    labels: ['general'],
    name: 'general',
    organizations: [],
    runners: [
      {
        chain: {
          attempt: 2,
          egress: [
            {
              cidrs: ['10.20.0.0/16'],
              generation: 3,
              ports: [{ port: 5432, protocol: 'TCP' }],
              slug: 'pg-main',
            },
          ],
          fence_error: 'fencers failed: release',
          organization_slug: 'acme',
          root_task_id: 'c-1',
          short_id: 'T-7',
          state: 'stuck',
        },
        id: 'r-1',
        image_version: '1.2.0',
        instance: 'general-abc',
        labels: ['general'],
        last_heartbeat: NOW,
        lease_expires_at: NOW,
        registered_at: THREE_HOURS_AGO,
        state: 'fenced',
      },
      {
        chain: null,
        id: 'r-3',
        image_version: null,
        instance: 'general-ghi',
        labels: ['general'],
        last_heartbeat: NOW,
        lease_expires_at: NOW,
        registered_at: NOW,
        state: 'fenced',
      },
      {
        chain: null,
        id: 'r-2',
        image_version: null,
        instance: 'general-def',
        labels: ['general'],
        last_heartbeat: NOW,
        lease_expires_at: NOW,
        registered_at: NOW,
        state: 'busy',
      },
    ],
    service_account: 'pool-general',
    updated_at: NOW,
  }
}

describe('AgentRunners', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getEgressSyncStatus).mockResolvedValue({
      synced_at: NOW,
      synced_by: 'pool-general',
    })
  })

  it('lists the pools and runners of the organization', async () => {
    vi.mocked(endpoints.listHarnessPools).mockResolvedValue([pool()])
    render(<AgentRunners />)
    expect(await screen.findByText('general-abc')).toBeInTheDocument()
    expect(endpoints.listHarnessPools).toHaveBeenCalledWith(
      'acme',
      expect.anything(),
    )
    expect(screen.getByText('all organizations', { exact: false }))
    expect(screen.getByRole('link', { name: 'T-7' })).toHaveAttribute(
      'href',
      '/tickets/acme/T-7',
    )
    expect(screen.getByText('stuck')).toBeInTheDocument()
    expect(screen.getByText('attempt 2')).toBeInTheDocument()
    expect(screen.getByText('pg-main g3')).toBeInTheDocument()
    expect(screen.getByText('3h')).toBeInTheDocument()
    expect(await screen.findByText(/Last egress sync/)).toBeInTheDocument()
    // A busy runner with a chain of another organization.
    expect(screen.getAllByText('Another organization')).toHaveLength(1)
  })

  it('keeps the last data when a refresh fails', async () => {
    vi.mocked(endpoints.listHarnessPools)
      .mockResolvedValueOnce([pool()])
      .mockRejectedValue(new Error('down'))
    const queryClient = new QueryClient({
      defaultOptions: { queries: { retry: false } },
    })
    render(
      <QueryClientProvider client={queryClient}>
        <AgentRunners />
      </QueryClientProvider>,
    )
    expect(await screen.findByText('general-abc')).toBeInTheDocument()
    await queryClient.refetchQueries()
    expect(
      await screen.findByText(/Failed to refresh runners/),
    ).toBeInTheDocument()
    expect(screen.getByText('general-abc')).toBeInTheDocument()
  })

  it('filters runners by the State header facet', async () => {
    vi.mocked(endpoints.listHarnessPools).mockResolvedValue([pool()])
    render(<AgentRunners />)
    await screen.findByText('general-def')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by State' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /busy/ }))
    expect(screen.getByText('general-def')).toBeInTheDocument()
    expect(screen.queryByText('general-abc')).not.toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(endpoints.listHarnessPools).mockResolvedValue([pool()])
    render(<AgentRunners />)
    await screen.findByText('general-abc')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Egress' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-runners',
      '["egress"]',
    )
  })
})
