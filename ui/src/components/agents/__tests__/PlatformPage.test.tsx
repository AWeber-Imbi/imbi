import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen } from '@/test/utils'
import type { AgentMarketplace } from '@/types'

import { PlatformPage } from '../PlatformPage'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createAgentMarketplace: vi.fn(),
  deleteAgentMarketplace: vi.fn(),
  getAgentPlatformConfig: vi.fn(),
  listAgentMarketplaces: vi.fn(),
  putAgentPlatformConfig: vi.fn(),
  setAgentMarketplaceBinding: vi.fn(),
  syncAgentMarketplace: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({ useHasPermission: () => true }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/admin/secrets/BindingReferenceSelect', () => ({
  BindingReferenceSelect: () => null,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/admin/ServicePromptTab', () => ({
  ServicePromptTab: () => null,
}))

const marketplace = (slug: string, sync_error: null | string) =>
  ({
    plugins: [],
    slug,
    sync_error,
    synced_at: '2026-01-01T00:00:00Z',
    url: `https://github.com/acme/${slug}`,
  }) as unknown as AgentMarketplace

describe('PlatformPage', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(endpoints.getAgentPlatformConfig).mockReturnValue(
      new Promise(() => {}),
    )
    vi.mocked(endpoints.listAgentMarketplaces).mockResolvedValue([
      marketplace('alpha', null),
      marketplace('beta', 'clone failed'),
    ])
  })

  it('shows a skeleton while the configuration loads', () => {
    const { container } = render(<PlatformPage />)
    expect(container.querySelector('[aria-busy]')).toBeInTheDocument()
  })

  it('filters marketplaces by the Sync header facet', async () => {
    render(<PlatformPage />)
    await screen.findByText('beta')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Sync' }))
    fireEvent.click(
      await screen.findByRole('checkbox', { name: /Sync failed/ }),
    )
    expect(screen.getByText('beta')).toBeInTheDocument()
    expect(screen.queryByText('alpha')).not.toBeInTheDocument()
  })

  it('hides a marketplace column from the column picker', async () => {
    render(<PlatformPage />)
    await screen.findByText('alpha')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Head' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-marketplaces',
      '["head"]',
    )
  })
})
