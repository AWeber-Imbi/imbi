import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listLinkDefinitions } from '@/api/endpoints'
import type { LinkDefinition } from '@/types'

import { LinkDefinitionManagement } from '../LinkDefinitionManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createLinkDefinition: vi.fn(),
  deleteLinkDefinition: vi.fn(),
  listLinkDefinitions: vi.fn(),
  updateLinkDefinition: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

function linkDefinition(name: string, projects: number): LinkDefinition {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    name,
    organization: { slug: 'acme' },
    relationships: { projects: { count: projects } },
    slug: name.toLowerCase(),
    updated_at: null,
  } as unknown as LinkDefinition
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={['/settings/organization/link-definitions']}
      >
        <Routes>
          <Route
            element={<LinkDefinitionManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const names = () =>
  within(screen.getAllByRole('rowgroup')[1])
    .getAllByRole('row')
    .map((r) => r.textContent?.match(/Alpha|Beta/)?.[0])

describe('LinkDefinitionManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listLinkDefinitions).mockResolvedValue([
      linkDefinition('Alpha', 1),
      linkDefinition('Beta', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Projects/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the link definition form', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/link-definitions/alpha/edit',
        ),
    ).toBe(true)
  })

  it('hides a column from the column picker', async () => {
    renderPage()
    await screen.findByText('Alpha')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Slug' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.link-definitions',
      '["slug"]',
    )
  })
})
