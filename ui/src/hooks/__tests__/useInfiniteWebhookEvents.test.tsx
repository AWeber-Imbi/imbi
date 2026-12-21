import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { useInfiniteWebhookEvents } from '../useInfiniteWebhookEvents'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return { ...actual, listAdminEvents: vi.fn() }
})

describe('useInfiniteWebhookEvents', () => {
  it('starts from one page and resumes polling on return to a filter', async () => {
    vi.mocked(endpoints.listAdminEvents).mockImplementation(async (params) => ({
      entries: [],
      nextCursor: params.cursor ? undefined : 'older',
    }))
    // A nonzero default gcTime, so only the hook option removes the
    // cache entry of an unused filter.
    const client = new QueryClient({
      defaultOptions: { queries: { gcTime: 5 * 60_000, retry: false } },
    })
    function wrapper({ children }: { children: ReactNode }) {
      return (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      )
    }
    const filterA = { type: 'webhook' }
    const filterB = { event_type: 'push', type: 'webhook' }
    // Polling stays off while pages load, so a poll cannot race the
    // second page.
    const { rerender, result } = renderHook(
      ({ filters, interval }) =>
        useInfiniteWebhookEvents('acme', filters, interval),
      {
        initialProps: { filters: filterA, interval: false as false | number },
        wrapper,
      },
    )
    await waitFor(() => expect(result.current.hasNextPage).toBe(true))
    await act(() => result.current.fetchNextPage())
    await waitFor(() => expect(result.current.data?.pages).toHaveLength(2))

    rerender({ filters: filterB, interval: false })
    await waitFor(() =>
      expect(
        client
          .getQueryCache()
          .find({ queryKey: ['webhookEvents', 'infinite', 'acme', filterA] }),
      ).toBeUndefined(),
    )

    rerender({ filters: filterA, interval: 50 })
    await waitFor(() => expect(result.current.data?.pages).toHaveLength(1))
    const calls = vi.mocked(endpoints.listAdminEvents).mock.calls.length
    await waitFor(() =>
      expect(
        vi.mocked(endpoints.listAdminEvents).mock.calls.length,
      ).toBeGreaterThan(calls),
    )
    expect(result.current.data?.pages).toHaveLength(1)
  })
})
