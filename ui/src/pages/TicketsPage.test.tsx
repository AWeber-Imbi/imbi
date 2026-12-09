import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'

import { TicketsPage } from './TicketsPage'

const orgs = vi.hoisted(() => {
  const a = { slug: 'a' }
  const b = { slug: 'b' }
  const state = { selected: a as { slug: string } }
  return {
    a,
    b,
    setSelectedOrganization: vi.fn((o: { slug: string }) => {
      state.selected = o
    }),
    state,
  }
})
// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    organizations: [orgs.a, orgs.b],
    selectedOrganization: orgs.state.selected,
    setSelectedOrganization: orgs.setSelectedOrganization,
  }),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/ZonePage', () => ({
  ZonePage: ({ children }: { children: React.ReactNode }) => (
    <div data-testid="zone">{children}</div>
  ),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/TasksPage', () => ({
  TasksPage: () => <div>tasks</div>,
}))

describe('TicketsPage', () => {
  it('selects the URL org before the page gate renders', () => {
    render(
      <MemoryRouter initialEntries={['/tickets/b/T-1']}>
        <Routes>
          <Route
            element={<TicketsPage />}
            path="/tickets/:slug?/:action?/:tab?"
          />
        </Routes>
      </MemoryRouter>,
    )
    expect(orgs.setSelectedOrganization).toHaveBeenCalledWith(orgs.b)
    // The gate does not run against org a.
    expect(screen.queryByTestId('zone')).not.toBeInTheDocument()
  })
})
