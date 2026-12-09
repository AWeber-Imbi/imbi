import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '@/api/client'

import { useBacklog, useHandedOffTickets } from './queries'

const auth = vi.hoisted(() => ({ email: 'a@x.com' }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { email: auth.email } }),
}))

const page = (n: number, from: number) =>
  Array.from({ length: n }, (_, i) => ({ short_id: `T-${from + i}` }))

function wrapperFor(client: QueryClient) {
  return ({ children }: { children: ReactNode }) => (
    <QueryClientProvider client={client}>{children}</QueryClientProvider>
  )
}

afterEach(() => vi.restoreAllMocks())

describe('caller-filtered ticket lists', () => {
  it('give each user a different query key', () => {
    vi.spyOn(apiClient, 'getWithHeaders').mockResolvedValue({
      data: [],
      headers: new Headers(),
    })
    const client = new QueryClient()
    for (const email of ['a@x.com', 'b@x.com']) {
      auth.email = email
      renderHook(
        () => {
          useBacklog('acme', true)
          useHandedOffTickets('acme', true)
        },
        { wrapper: wrapperFor(client) },
      )
    }
    const keys = client
      .getQueryCache()
      .getAll()
      .map((q) => JSON.stringify(q.queryKey))
    expect(new Set(keys).size).toBe(4)
    expect(keys.filter((k) => k.includes('b@x.com'))).toHaveLength(2)
  })

  it('reads every page of the backlog, by offset', async () => {
    const get = vi
      .spyOn(apiClient, 'getWithHeaders')
      .mockResolvedValueOnce({ data: page(100, 0), headers: new Headers() })
      .mockResolvedValueOnce({ data: page(1, 100), headers: new Headers() })
    const { result } = renderHook(() => useBacklog('acme', true), {
      wrapper: wrapperFor(new QueryClient()),
    })
    await waitFor(() => expect(result.current.data).toHaveLength(101))
    expect(get.mock.calls.map((c) => c[1]?.offset)).toEqual([0, 100])
  })

  it('reads every page of Handed off, by cursor', async () => {
    const get = vi
      .spyOn(apiClient, 'getWithHeaders')
      .mockResolvedValueOnce({
        data: page(100, 0),
        headers: new Headers({ link: '</api/x?cursor=c2>; rel="next"' }),
      })
      .mockResolvedValueOnce({ data: page(1, 100), headers: new Headers() })
    const { result } = renderHook(() => useHandedOffTickets('acme', true), {
      wrapper: wrapperFor(new QueryClient()),
    })
    await waitFor(() => expect(result.current.data).toHaveLength(101))
    expect(get.mock.calls.map((c) => c[1]?.cursor)).toEqual([undefined, 'c2'])
  })
})
