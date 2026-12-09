import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listIntegrations, listPluginPackages } from '@/api/endpoints'
import type { Integration } from '@/types'

import { IntegrationsManagement } from '../IntegrationsManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  deleteIntegration: vi.fn(),
  listIntegrations: vi.fn(),
  listPluginPackages: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

const integration = (
  name: string,
  plugin: string,
  kind: string,
  status: string,
) =>
  ({
    capabilities: { [kind]: { enabled: true } },
    name,
    plugin,
    slug: name.toLowerCase(),
    status,
  }) as unknown as Integration

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/integrations']}>
        <Routes>
          <Route
            element={<IntegrationsManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('IntegrationsManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listPluginPackages).mockResolvedValue([
      { capabilities: ['deployment'], enabled: true, slug: 'github' },
      { capabilities: ['configuration'], enabled: true, slug: 'aws' },
    ] as never)
    vi.mocked(listIntegrations).mockResolvedValue([
      integration('Hub', 'github', 'deployment', 'active'),
      integration('Cloud', 'aws', 'configuration', 'error'),
    ])
  })

  it.each([
    ['Plugin', /aws/, 'Cloud', 'Hub'],
    ['Capability', /Configuration store/, 'Cloud', 'Hub'],
    ['Status', /error/, 'Cloud', 'Hub'],
  ])('filters by the %s header facet', async (label, option, kept, gone) => {
    renderPage()
    await screen.findByText(gone)
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(await screen.findByRole('checkbox', { name: option }))
    expect(screen.getByText(kept)).toBeInTheDocument()
    expect(screen.queryByText(gone)).not.toBeInTheDocument()
  })

  it('hides a column from the column picker', async () => {
    renderPage()
    await screen.findByText('Hub')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Status' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-integrations',
      '["status"]',
    )
  })
})
