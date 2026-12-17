import { MemoryRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { OperationsLog } from '../OperationsLog'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (original) => ({
  ...(await original<object>()),
  getProjects: async () => [],
}))

vi.mock('@/hooks/useOrgResources', () => ({
  useEnvironments: () => ({ data: [], isError: false }),
}))

vi.mock('@/hooks/useUserDisplayNames', () => ({
  useUserDisplayNames: () => ({ displayNames: new Map(), isError: false }),
}))

vi.mock('@/components/agents/agentQueries', () => ({
  useAgentLookup: () => ({ agentMap: new Map() }),
}))

// Three deploys of one release to one environment: the grouped view keeps
// only the first and the last.
vi.mock('@/hooks/useInfiniteOperationsLog', () => {
  const entry = (id: string, minutesAgo: number) => ({
    description: 'Deployed 1.2.3',
    entry_type: 'Deployed',
    environment_slug: 'production',
    id,
    occurred_at: new Date(Date.now() - minutesAgo * 60_000).toISOString(),
    project_slug: 'webform',
    recorded_by: 'ana',
    version: '1.2.3',
  })
  const data = { entries: [entry('new', 1), entry('mid', 2), entry('old', 3)] }
  return {
    useInfiniteOperationsLog: () => ({
      data,
      hasNextPage: false,
      isError: false,
      isLoading: false,
    }),
  }
})

vi.mock('../operations-log/OperationsLogFeedItem', () => ({
  OperationsLogFeedItem: () => null,
}))

vi.mock('../operations-log/OperationsLogLinkedEntry', () => ({
  OperationsLogLinkedEntry: ({ id }: { id: string }) => <p>Linked {id}</p>,
}))

const show = (query: string) =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={[`/operations-log${query}`]}>
        <OperationsLog showSummary={false} />
      </MemoryRouter>
    </QueryClientProvider>,
  )

describe('OperationsLog linked entry', () => {
  it.each([
    ['a filter removes it', '?entry=new&type=Restarted', 'new'],
    ['the grouping removes it', '?entry=mid', 'mid'],
    ['it is not loaded', '?entry=other', 'other'],
  ])('shows the entry above the log when %s', async (_case, query, id) => {
    show(query)
    expect(await screen.findByText(`Linked ${id}`)).toBeInTheDocument()
  })

  it.each([['?entry=new'], ['?entry=old'], ['?entry=mid&view=stream']])(
    'does not show an entry of the feed two times (%s)',
    async (query) => {
      show(query)
      await screen.findByText(/End of log/)
      expect(screen.queryByText(/^Linked/)).not.toBeInTheDocument()
    },
  )
})
