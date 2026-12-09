import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listDocumentTemplates } from '@/api/endpoints'
import type { DocumentTemplate } from '@/types'

import { DocumentTemplateManagement } from '../DocumentTemplateManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createDocumentTemplate: vi.fn(),
  deleteDocumentTemplate: vi.fn(),
  listDocumentTemplates: vi.fn(),
  updateDocumentTemplate: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: { name: 'Acme', slug: 'acme' },
  }),
}))

function documentTemplate(name: string, projects: number): DocumentTemplate {
  return {
    created_at: '2026-01-01T00:00:00Z',
    description: null,
    icon: null,
    name,
    organization: { slug: 'acme' },
    project_type_slugs: Array.from({ length: projects }, (_, i) => `pt${i}`),
    slug: name.toLowerCase(),
    tags: [],
    updated_at: null,
  } as unknown as DocumentTemplate
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={['/settings/organization/document-templates']}
      >
        <Routes>
          <Route
            element={<DocumentTemplateManagement />}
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

describe('DocumentTemplateManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listDocumentTemplates).mockResolvedValue([
      documentTemplate('Alpha', 1),
      documentTemplate('Beta', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Project types/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('links each row to the document template form', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/document-templates/alpha/edit',
        ),
    ).toBe(true)
  })

  it('shows the New document template button', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen.getByRole('button', { name: 'New document template' }),
    ).toBeInTheDocument()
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
      'columns.document-templates',
      '["slug"]',
    )
  })
})
