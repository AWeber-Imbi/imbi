import { MemoryRouter } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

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

const feed = vi.hoisted(() => ({ loaded: true }))
const scrollToIndex = vi.hoisted(() => vi.fn())

// Every row is in the window, and the scroll is a spy.
vi.mock('@tanstack/react-virtual', () => ({
  useWindowVirtualizer: ({ count }: { count: number }) => ({
    getTotalSize: () => 0,
    getVirtualItems: () =>
      Array.from({ length: count }, (_, index) => ({
        index,
        key: index,
        start: 0,
      })),
    measureElement: () => {},
    scrollToIndex,
  }),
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
      data: feed.loaded ? data : undefined,
      hasNextPage: false,
      isError: false,
      isLoading: false,
    }),
  }
})

vi.mock('../operations-log/OperationsLogFeedItem', () => ({
  OperationsLogFeedItem: ({
    toggleOpen,
    vi: item,
  }: {
    toggleOpen: (id: string) => void
    vi: { id?: string; isOpen?: boolean }
  }) =>
    item.id ? (
      <button aria-expanded={item.isOpen} onClick={() => toggleOpen(item.id!)}>
        Row {item.id}
      </button>
    ) : null,
}))

vi.mock('../operations-log/OperationsLogLinkedEntry', () => ({
  OperationsLogLinkedEntry: ({ id }: { id: string }) => <p>Linked {id}</p>,
}))

const show = (query: string) => {
  const client = new QueryClient()
  const ui = () => (
    <QueryClientProvider client={client}>
      <MemoryRouter initialEntries={[`/operations-log${query}`]}>
        <OperationsLog showSummary={false} />
      </MemoryRouter>
    </QueryClientProvider>
  )
  const { rerender } = render(ui())
  return () => rerender(ui())
}

describe('OperationsLog linked entry', () => {
  beforeEach(() => {
    feed.loaded = true
    scrollToIndex.mockClear()
  })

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
      expect(scrollToIndex).toHaveBeenCalledOnce()
    },
  )

  it('keeps the entry above the log when it enters the feed', async () => {
    show('?entry=new&type=Restarted')
    await screen.findByText('Linked new')
    fireEvent.click(screen.getByRole('button', { name: 'Clear all' }))
    const row = await screen.findByRole('button', { name: 'Row new' })
    expect(screen.getByText('Linked new')).toBeInTheDocument()
    expect(scrollToIndex).not.toHaveBeenCalled()

    // Closed and then opened in the feed, it shows only there.
    fireEvent.click(row)
    expect(screen.queryByText('Linked new')).not.toBeInTheDocument()
    fireEvent.click(row)
    expect(row).toHaveAttribute('aria-expanded', 'true')
    expect(screen.queryByText('Linked new')).not.toBeInTheDocument()
  })

  it('waits for the first page before it looks for the entry', async () => {
    feed.loaded = false
    const update = show('?entry=new')
    feed.loaded = true
    update()
    await screen.findByRole('button', { name: 'Row new' })
    expect(screen.queryByText(/^Linked/)).not.toBeInTheDocument()
    expect(scrollToIndex).toHaveBeenCalledOnce()
  })
})
