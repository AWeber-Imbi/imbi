import { describe, expect, it, vi } from 'vitest'

import { getServiceAccount, listServiceAccounts } from '@/api/endpoints'
import { render, screen } from '@/test/utils'
import type { ServiceAccount } from '@/types'

import { ServiceAccountManagement } from './ServiceAccountManagement'

const routeParams = vi.hoisted(
  () => ({}) as { action?: string; section?: string; slug?: string },
)

vi.mock('react-router-dom', async (importOriginal) => ({
  ...(await importOriginal<typeof import('react-router-dom')>()),
  useParams: () => routeParams,
}))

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

  it('shows an error, not skeletons, when the account fails to load', async () => {
    Object.assign(routeParams, { action: 'edit', slug: 'other-bot' })
    vi.mocked(listServiceAccounts).mockResolvedValue([])
    vi.mocked(getServiceAccount).mockRejectedValue(new Error('Not found'))
    render(<ServiceAccountManagement />)
    expect(
      await screen.findByText('Failed to load service account'),
    ).toBeInTheDocument()
    expect(
      screen.getByRole('button', { name: 'Back to service accounts' }),
    ).toBeInTheDocument()
  })
})
