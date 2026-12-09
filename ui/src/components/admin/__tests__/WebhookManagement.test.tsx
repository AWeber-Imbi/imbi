import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listWebhooks } from '@/api/endpoints'
import type { Webhook } from '@/types'

import { WebhookManagement } from '../WebhookManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createWebhook: vi.fn(),
  deleteWebhook: vi.fn(),
  listWebhooks: vi.fn(),
  updateWebhook: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

const webhook = (name: string, integration: null | string, rules: number) =>
  ({
    description: null,
    integration: integration ? { name: integration } : null,
    name,
    notification_path: `/hooks/${name.toLowerCase()}`,
    rules: Array.from({ length: rules }, () => ({})),
    slug: name.toLowerCase(),
  }) as unknown as Webhook

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/webhooks']}>
        <Routes>
          <Route
            element={<WebhookManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

describe('WebhookManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listWebhooks).mockResolvedValue([
      webhook('Alpha', 'GitHub', 1),
      webhook('Beta', null, 3),
    ])
  })

  it('filters by the Integration header facet', async () => {
    renderPage()
    await screen.findByText('Beta')
    fireEvent.click(
      screen.getByRole('button', { name: 'Filter by Integration' }),
    )
    fireEvent.click(await screen.findByRole('checkbox', { name: /GitHub/ }))
    expect(screen.getByText('Alpha')).toBeInTheDocument()
    expect(screen.queryByText('Beta')).not.toBeInTheDocument()
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    fireEvent.click(screen.getByRole('button', { name: /Rules/ }))
    expect(screen.getByRole('columnheader', { name: /Rules/ })).toHaveAttribute(
      'aria-sort',
      'descending',
    )
  })

  it('hides a column from the column picker', async () => {
    renderPage()
    await screen.findByText('Alpha')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Path' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-webhooks',
      '["path"]',
    )
  })
})
