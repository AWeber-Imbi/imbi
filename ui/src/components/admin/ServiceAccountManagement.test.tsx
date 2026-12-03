import { describe, expect, it, vi } from 'vitest'

import { listServiceAccounts } from '@/api/endpoints'
import { render, screen } from '@/test/utils'
import type { ServiceAccount } from '@/types'

import { ServiceAccountManagement } from './ServiceAccountManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createServiceAccount: vi.fn(),
  deleteServiceAccount: vi.fn(),
  getServiceAccount: vi.fn(),
  listServiceAccounts: vi.fn(),
  updateServiceAccount: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({
    organizations: [],
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

describe('ServiceAccountManagement', () => {
  it('lists the service accounts of the selected organization', async () => {
    vi.mocked(listServiceAccounts).mockResolvedValue([
      {
        created_at: '2026-12-01T00:00:00Z',
        display_name: 'Deploy Bot',
        is_active: true,
        slug: 'deploy-bot',
      } as ServiceAccount,
    ])
    render(<ServiceAccountManagement />)
    expect(await screen.findByText('Deploy Bot')).toBeInTheDocument()
    expect(listServiceAccounts).toHaveBeenCalledWith(
      'acme',
      expect.any(AbortSignal),
    )
  })
})
