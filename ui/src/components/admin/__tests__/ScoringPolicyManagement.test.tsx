import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listScoringPolicies } from '@/api/endpoints'
import type { ScoringPolicy } from '@/types'

import { ScoringPolicyManagement } from '../ScoringPolicyManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createScoringPolicy: vi.fn(),
  deleteScoringPolicy: vi.fn(),
  listScoringPolicies: vi.fn(),
  rescoreAll: vi.fn(),
  updateScoringPolicy: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false }),
}))

function policy(
  name: string,
  category: string,
  priority: number,
): ScoringPolicy {
  return {
    attribute_name: 'language',
    category,
    description: null,
    enabled: true,
    name,
    priority,
    slug: name.toLowerCase(),
    targets: [],
    weight: 10,
  } as unknown as ScoringPolicy
}

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter
        initialEntries={['/settings/organization/scoring-policies']}
      >
        <Routes>
          <Route
            element={<ScoringPolicyManagement />}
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

describe('ScoringPolicyManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listScoringPolicies).mockResolvedValue([
      policy('Alpha', 'attribute', 1),
      policy('Beta', 'presence', 5),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /Priority/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('filters by the Category header facet', async () => {
    renderPage()
    await screen.findByText('Beta')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Category' }))
    fireEvent.click(await screen.findByRole('checkbox', { name: /^Presence/ }))
    expect(names()).toEqual(['Beta'])
  })

  it('links each row to the policy form', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(
      screen
        .getAllByRole('link')
        .some(
          (l) =>
            l.getAttribute('href') ===
            '/settings/organization/scoring-policies/alpha/edit',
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
      await screen.findByRole('menuitemcheckbox', { name: 'Subject' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.scoring-policies',
      '["subject"]',
    )
  })
})
