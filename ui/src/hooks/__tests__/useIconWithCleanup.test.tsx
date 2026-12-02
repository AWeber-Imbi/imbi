import type { ReactNode } from 'react'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { describe, expect, it, vi } from 'vitest'

import { deleteUpload } from '@/api/endpoints'
import { useIconWithCleanup } from '@/hooks/useIconWithCleanup'
import { act, renderHook, waitFor } from '@/test/utils'

vi.mock('@/api/endpoints', () => ({ deleteUpload: vi.fn() }))

describe('useIconWithCleanup', () => {
  it('deletes the replaced upload in its organization', async () => {
    const setIcon = vi.fn()
    const client = new QueryClient()
    const { result } = renderHook(
      () => useIconWithCleanup('/organizations/acme/uploads/abc123', setIcon),
      {
        wrapper: ({ children }: { children: ReactNode }) => (
          <QueryClientProvider client={client}>{children}</QueryClientProvider>
        ),
      },
    )
    act(() => result.current('lucide-bot'))
    await waitFor(() =>
      expect(vi.mocked(deleteUpload).mock.calls[0]?.[0]).toEqual({
        id: 'abc123',
        orgSlug: 'acme',
      }),
    )
    expect(setIcon).toHaveBeenCalledWith('lucide-bot')
  })
})
