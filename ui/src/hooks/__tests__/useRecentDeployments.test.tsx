import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { useRecentDeployments } from '../useRecentDeployments'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async () => {
  const actual =
    await vi.importActual<typeof import('@/api/endpoints')>('@/api/endpoints')
  return { ...actual, listOperationsLog: vi.fn() }
})

function wrapper({ children }: { children: ReactNode }) {
  const client = new QueryClient({
    defaultOptions: { queries: { gcTime: 0, retry: false } },
  })
  return <QueryClientProvider client={client}>{children}</QueryClientProvider>
}

describe('useRecentDeployments', () => {
  it('asks the server to drop rows with no environment before paging', async () => {
    vi.mocked(endpoints.listOperationsLog).mockResolvedValue({
      entries: [],
      metrics: undefined,
      nextCursor: undefined,
    })
    const { result } = renderHook(() => useRecentDeployments('acme', 5), {
      wrapper,
    })
    await waitFor(() => expect(result.current.isSuccess).toBe(true))
    expect(endpoints.listOperationsLog).toHaveBeenCalledOnce()
    expect(endpoints.listOperationsLog).toHaveBeenCalledWith(
      'acme',
      { filters: { entry_type: 'Deployed', has_environment: true }, limit: 5 },
      expect.anything(),
    )
  })
})
