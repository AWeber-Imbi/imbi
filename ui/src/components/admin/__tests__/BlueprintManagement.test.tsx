import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listBlueprints } from '@/api/endpoints'
import type { Blueprint } from '@/types'

import { BlueprintManagement } from '../BlueprintManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createBlueprint: vi.fn(),
  deleteBlueprint: vi.fn(),
  listBlueprints: vi.fn(),
  updateBlueprint: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

function blueprint(name: string, type: string, priority: number): Blueprint {
  return {
    description: null,
    enabled: true,
    filter: null,
    json_schema: {},
    kind: 'node',
    name,
    priority,
    slug: name.toLowerCase(),
    type,
    version: 1,
  } as unknown as Blueprint
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/organization/blueprints']}>
        <Routes>
          <Route
            element={<BlueprintManagement />}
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

describe('BlueprintManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listBlueprints).mockResolvedValue([
      blueprint('Alpha', 'Project', 1),
      blueprint('Beta', 'Team', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Priority/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('filters by the Type header facet', async () => {
    renderPage()
    await screen.findByText('Beta')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Type' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^Team/ }))
    expect(names()).toEqual(['Beta'])
  })

  it('links each row to the blueprint page', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/blueprints/Project%3Aalpha',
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
      'columns.blueprints',
      '["slug"]',
    )
  })
})
