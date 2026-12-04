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
    const client = new QueryClient({
      defaultOptions: { queries: { gcTime: 0, retry: false } },
    })
    const { result } = renderHook(() => useOrgRuns('acme', 7, 'deploy-guard'), {
      wrapper: ({ children }: { children: ReactNode }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    })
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
    )

    // One poll: the list did not change, so the counts are not read.
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(2)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(1)

    // The run closed: the list changes and the counts follow.
    vi.mocked(endpoints.listWorkflowOrgRuns).mockResolvedValue([orgRun('x')])
    await act(() => vi.advanceTimersByTimeAsync(15_000))
    await waitFor(() =>
      expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2),
    )
    // No run is open: nothing polls.
    await act(() => vi.advanceTimersByTimeAsync(30_000))
    expect(endpoints.listWorkflowOrgRuns).toHaveBeenCalledTimes(3)
    expect(endpoints.countWorkflowOrgRuns).toHaveBeenCalledTimes(2)
  })
})
