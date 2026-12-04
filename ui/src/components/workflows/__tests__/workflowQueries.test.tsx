import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { useOrgRuns } from '../workflowQueries'
import { orgRun, runCount } from './fixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  countWorkflowOrgRuns: vi.fn(),
  listWorkflowOrgRuns: vi.fn(),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => true }))

describe('useOrgRuns', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.useFakeTimers({ shouldAdvanceTime: true })
  })
  afterEach(() => {
    vi.useRealTimers()
  })

  it('polls the list only and refreshes the counts when it changes', async () => {
    const open = orgRun(null, { closed_at: null, status: 'running' })
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([open])
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount(null, { status: 'running' }),
    ])
    const { result } = render('deploy-guard')
    await waitFor(() => expect(result.current.counts.data).toHaveLength(1))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledWith(
      'acme',
      7,
      'deploy-guard',
      expect.anything(),
    )
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledWith(
      'acme',
      7,
      'deploy-guard',
      expect.anything(),
      undefined,
    )

    // The first list reads the counts again.
    await waitFor(() =>
      expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2),
    )

    // One poll: the list did not change, so the counts are not read.
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(2)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2)

    // The run closed: the list changes and the counts follow.
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([orgRun('x')])
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount(null, { status: 'completed' }),
    ])
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    await waitFor(() =>
      expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(3),
    )
    // No run is open: nothing polls.
    await act(() => vi.advanceTimersByTimeAsync(30_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(3)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(3)
  })

  it('polls the counts when they show an open run the list does not', async () => {
    // The open run is older than the list limit.
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([orgRun('x')])
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount(null, { status: 'running' }),
    ])
    const { result } = render('deploy-guard')
    await waitFor(() =>
      expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2),
    )
    await waitFor(() => expect(result.current.counts.data).toHaveLength(1))

    // The counts poll by themselves; the list does not.
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    await waitFor(() =>
      expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(3),
    )
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(1)

    // The run closed: no open run in the list or the counts.
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([
      runCount(null, { status: 'failed' }),
    ])
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    await waitFor(() =>
      expect(result.current.counts.data?.[0].status).toBe('failed'),
    )
    await act(() => vi.advanceTimersByTimeAsync(30_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(1)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(4)
  })

  it('reads the counts again when the first list arrives', async () => {
    // The run fails between the first counts read and the first list
    // read.
    vi.mocked(endpoints.countWorkflowOrgRuns)
      .mockResolvedValueOnce([runCount(null, { status: 'running' })])
      .mockResolvedValue([runCount(null, { status: 'failed' })])
    vi.mocked(endpoints.listWorkflowOrgRuns).mockImplementation(
      () =>
        new Promise((resolve) =>
          setTimeout(() => resolve([orgRun('x', { status: 'failed' })]), 100),
        ),
    )
    const { result } = render('deploy-guard')
    await waitFor(() =>
      expect(result.current.counts.data?.[0].status).toBe('running'),
    )
    await act(() => vi.advanceTimersByTimeAsync(100))
    await waitFor(() =>
      expect(result.current.counts.data?.[0].status).toBe('failed'),
    )
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2)
    // Nothing is open: nothing polls.
    await act(() => vi.advanceTimersByTimeAsync(30_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(1)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2)
  })

  it('reads the counts once when the filter goes back to a cached list', async () => {
    vi.useRealTimers()
    vi.mocked(endpoints.listWorkflowOrgRuns).mockImplementation(
      async (_org, _days, workflow) => [
        orgRun('x', { workflow_slug: workflow }),
      ],
    )
    vi.mocked(endpoints.countWorkflowOrgRuns).mockResolvedValue([])
    const { rerender, result } = render('deploy-guard')
    await waitFor(() => expect(result.current.counts.isSuccess).toBe(true))
    rerender({ workflow: 'other' })
    await waitFor(() => expect(result.current.counts.isSuccess).toBe(true))
    rerender({ workflow: 'deploy-guard' })
    await waitFor(() =>
      expect(result.current.runs.data?.[0].workflow_slug).toBe('deploy-guard'),
    )
    // Let an extra refetch, if any, start.
    await new Promise((resolve) => setTimeout(resolve, 100))
    // Two reads for each new key (the first read and one on its first
    // list), and one read on the switch back to the cached list.
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(5)
  })
})

function render(workflow: string) {
  const client = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  })
  return renderHook(
    (props: { workflow: string }) => useOrgRuns('acme', 7, props.workflow),
    {
      initialProps: { workflow },
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  )
}
