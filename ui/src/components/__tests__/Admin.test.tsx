import { Route, Routes } from 'react-router-dom'

import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { Admin } from '../Admin'

// fallow-ignore-next-line unresolved-import
const org = vi.hoisted(() => ({
  selected: { name: 'Acme' } as null | { name: string },
}))

vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: org.selected }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('../admin/AdminOverview', () => ({
  AdminOverview: () => <div>overview</div>,
}))

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  render(
    <Routes>
      <Route element={<Admin />} path="/admin/:section?/:slug?/:action?" />
      <Route element={<div>agents</div>} path="/agents/*" />
    </Routes>,
  )
}

describe('Admin', () => {
  it('sends a moved section to its Agents page', async () => {
    renderAt('/admin/egress-destinations/pg-main/edit')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/agents/egress/pg-main/edit'),
    )
  })

  it('keeps the query string when it sends a moved section', async () => {
    renderAt('/admin/secrets/grants?tab=p1')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/agents/secrets/grants'),
    )
    expect(window.location.search).toBe('?tab=p1')
  })

  it('shows the sections under their groups', () => {
    renderAt('/admin/overview')
    const nav = screen.getByRole('navigation')
    const text = nav.textContent ?? ''
    const order = ['Overview', 'AI', 'AI Models', 'MCP Servers', 'Catalog']
    const positions = order.map((t) => text.indexOf(t))
    expect(positions).toEqual([...positions].sort((a, b) => a - b))
    for (const group of ['Connections', 'Access', 'System']) {
      expect(nav).toHaveTextContent(group)
    }
    expect(nav).not.toHaveTextContent('Agent Runners')
  })

  it('scrolls to the top when a section is clicked', () => {
    const scrollTo = vi.spyOn(window, 'scrollTo').mockImplementation(() => {})
    renderAt('/admin/overview')
    fireEvent.click(screen.getByRole('link', { name: 'Overview' }))
    expect(scrollTo).toHaveBeenCalledWith({ behavior: 'instant', top: 0 })
    scrollTo.mockRestore()
  })

  it('does not show an organization section without an organization', () => {
    org.selected = null
    try {
      renderAt('/admin/overview')
      expect(screen.queryByText('overview')).not.toBeInTheDocument()
      expect(
        screen.getByText('Select an organization to manage overview.'),
      ).toBeInTheDocument()
    } finally {
      org.selected = { name: 'Acme' }
    }
  })
})
