import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { useBacklog, useHandedOffTickets } from './queries'

const auth = vi.hoisted(() => ({ email: 'a@x.com' }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { email: auth.email } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  listTickets: vi.fn(() => Promise.resolve([])),
}))

describe('caller-filtered ticket lists', () => {
  it('give each user a different query key', () => {
    const client = new QueryClient()
    const wrapper = ({ children }: { children: ReactNode }) => (
      <QueryClientProvider client={client}>{children}</QueryClientProvider>
    )
    for (const email of ['a@x.com', 'b@x.com']) {
      auth.email = email
      renderHook(
        () => {
          useBacklog('acme', true)
          useHandedOffTickets('acme', true)
        },
        { wrapper },
      )
    }
    const keys = client
      .getQueryCache()
      .getAll()
      .map((q) => JSON.stringify(q.queryKey))
    expect(new Set(keys).size).toBe(4)
    expect(keys.filter((k) => k.includes('b@x.com'))).toHaveLength(2)
  })
})
