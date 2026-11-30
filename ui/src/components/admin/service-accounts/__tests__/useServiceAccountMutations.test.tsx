import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { updateServiceAccount } from '@/api/endpoints'
import type { ServiceAccount } from '@/types'

import { useServiceAccountMutations } from '../useServiceAccountMutations'

vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  updateServiceAccount: vi.fn().mockResolvedValue({}),
}))

function renderMutations() {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  })
  return renderHook(
    () => useServiceAccountMutations({ slug: 'deploy-bot' } as ServiceAccount),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  )
}

describe('useServiceAccountMutations', () => {
  it('saves an uploaded avatar as the account avatar URL', async () => {
    const { result } = renderMutations()
    result.current.setAvatarMutation.mutate('/api/uploads/abc')
    await waitFor(() =>
      expect(updateServiceAccount).toHaveBeenCalledWith('deploy-bot', [
        { op: 'replace', path: '/avatar_url', value: '/api/uploads/abc' },
      ]),
    )
  })
})
