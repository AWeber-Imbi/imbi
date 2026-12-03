import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { renderHook, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { updateServiceAccount, updateServiceAccountRole } from '@/api/endpoints'
import type { ServiceAccount } from '@/types'

import { useServiceAccountMutations } from '../useServiceAccountMutations'

vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  updateServiceAccount: vi.fn().mockResolvedValue({}),
  updateServiceAccountRole: vi.fn().mockResolvedValue({}),
}))

function renderMutations() {
  const client = new QueryClient({
    defaultOptions: { mutations: { retry: false } },
  })
  return renderHook(
    () =>
      useServiceAccountMutations('acme', {
        slug: 'deploy-bot',
      } as ServiceAccount),
    {
      wrapper: ({ children }) => (
        <QueryClientProvider client={client}>{children}</QueryClientProvider>
      ),
    },
  )
}

describe('useServiceAccountMutations', () => {
  it('changes the role with the route of the organization', async () => {
    const { result } = renderMutations()
    result.current.updateRoleMutation.mutate('developer')
    await waitFor(() =>
      expect(updateServiceAccountRole).toHaveBeenCalledWith(
        'acme',
        'deploy-bot',
        [{ op: 'replace', path: '/role_slug', value: 'developer' }],
      ),
    )
  })

  it('saves an uploaded avatar as the account avatar URL', async () => {
    const { result } = renderMutations()
    result.current.setAvatarMutation.mutate('/api/uploads/abc')
    await waitFor(() =>
      expect(updateServiceAccount).toHaveBeenCalledWith('acme', 'deploy-bot', [
        { op: 'replace', path: '/avatar_url', value: '/api/uploads/abc' },
      ]),
    )
  })
})
