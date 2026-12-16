import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { render, screen } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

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
  ZonePage: ({
    children,
    entity,
  }: {
    children: React.ReactNode
    entity?: string
  }) => (
    <div data-entity={entity} data-testid="zone">
      {children}
    </div>
  ),
}))
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/TasksPage', () => ({
  TasksPage: () => <div>tasks</div>,
}))

const useTicket = vi.hoisted(() => vi.fn())
// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/taskQueries', () => ({ useTicket }))

function renderAt(path: string) {
  render(
    <MemoryRouter initialEntries={[path]}>
      <Routes>
        <Route
          element={<TicketsPage />}
          path="/tickets/:slug?/:action?/:tab?"
        />
      </Routes>
    </MemoryRouter>,
  )
}

describe('TicketsPage', () => {
  beforeEach(() => {
    orgs.state.selected = orgs.a
    useTicket.mockReturnValue({ data: undefined })
  })

  it('names the open ticket in the page title', () => {
    useTicket.mockReturnValue({ data: { short_id: 'T-1', title: 'Fix it' } })
    renderAt('/tickets/a/T-1/links')
    expect(useTicket).toHaveBeenCalledWith('a', 'T-1')
    expect(screen.getByTestId('zone')).toHaveAttribute(
      'data-entity',
      'T-1: Fix it',
    )
  })

  it('shows the short id while the ticket loads', () => {
    renderAt('/tickets/a/T-1')
    expect(screen.getByTestId('zone')).toHaveAttribute('data-entity', 'T-1')
  })

  it('names no ticket on the inbox or on an old link', () => {
    renderAt('/tickets')
    renderAt('/tickets/T-1/links')
    for (const zone of screen.getAllByTestId('zone'))
      expect(zone).not.toHaveAttribute('data-entity')
  })

  it('selects the URL org before the page gate renders', () => {
    renderAt('/tickets/b/T-1')
    expect(orgs.setSelectedOrganization).toHaveBeenCalledWith(orgs.b)
    // The gate does not run against org a.
    expect(screen.queryByTestId('zone')).not.toBeInTheDocument()
  })
})
