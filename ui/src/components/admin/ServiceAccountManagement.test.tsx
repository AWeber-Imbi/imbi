import { describe, expect, it, vi } from 'vitest'

import { getServiceAccount, listServiceAccounts } from '@/api/endpoints'
import { fireEvent, render, screen } from '@/test/utils'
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

  const accounts = [
    {
      created_at: '2026-12-01T00:00:00Z',
      display_name: 'Deploy Bot',
      is_active: true,
      slug: 'deploy-bot',
    },
    {
      created_at: '2026-12-01T00:00:00Z',
      display_name: 'Audit Bot',
      is_active: false,
      slug: 'audit-bot',
    },
  ] as ServiceAccount[]

  const names = () =>
    screen
      .getAllByRole('row')
      .slice(1)
      .map((r) => r.textContent ?? '')
      .map((t) => (t.includes('Deploy Bot') ? 'Deploy Bot' : 'Audit Bot'))

  it('sorts by a column header', async () => {
    vi.mocked(listServiceAccounts).mockResolvedValue(accounts)
    render(<ServiceAccountManagement />)
    await screen.findByText('Audit Bot')
    expect(names()).toEqual(['Deploy Bot', 'Audit Bot'])
    fireEvent.click(screen.getByRole('button', { name: 'Service account' }))
    expect(names()).toEqual(['Audit Bot', 'Deploy Bot'])
  })

  it('filters by the Status header facet', async () => {
    vi.mocked(listServiceAccounts).mockResolvedValue(accounts)
    render(<ServiceAccountManagement />)
    await screen.findByText('Audit Bot')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Status' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^Inactive/ }))
    expect(screen.getByText('Audit Bot')).toBeInTheDocument()
    expect(screen.queryByText('Deploy Bot')).not.toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    vi.mocked(listServiceAccounts).mockResolvedValue(accounts)
    render(<ServiceAccountManagement />)
    await screen.findByText('Audit Bot')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Slug' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.service-accounts',
      JSON.stringify(['slug']),
    )
    expect(
      screen.queryByRole('columnheader', { name: 'Slug' }),
    ).not.toBeInTheDocument()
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
