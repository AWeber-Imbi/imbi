import { Route, Routes } from 'react-router-dom'

import { describe, expect, it, vi } from 'vitest'

import { SETTINGS_PAGES } from '@/lib/nav'
import { render, screen, waitFor } from '@/test/utils'

import { SETTINGS_COMPONENTS, SettingsArea } from '../SettingsArea'

// fallow-ignore-next-line unresolved-import
const state = vi.hoisted(() => ({
  org: { name: 'Acme', slug: 'acme' } as null | { name: string; slug: string },
}))

vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: state.org }),
}))

vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({
    can: (p: string) => p === 'team:read',
    hasLogSources: false,
    isAdmin: false,
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/admin/TeamManagement', () => ({
  TeamManagement: () => <div>teams page</div>,
}))

// fallow-ignore-next-line unresolved-import
vi.mock('../SettingsAccount', () => ({
  SettingsAccount: () => <div>account page</div>,
}))

function renderAt(path: string) {
  window.history.pushState({}, '', path)
  render(
    <Routes>
      <Route
        element={<SettingsArea />}
        path="/settings/:scope?/:section?/:slug?/:action?"
      />
    </Routes>,
  )
}

describe('SettingsArea', () => {
  it('gives every Settings entry a page', () => {
    for (const page of SETTINGS_PAGES) {
      expect(SETTINGS_COMPONENTS[page.id], page.id).toBeDefined()
    }
  })

  it('opens an organization page by its own permission, not admin', () => {
    renderAt('/settings/organization/teams')
    expect(screen.getByText('teams page')).toBeInTheDocument()
    const nav = screen.getByRole('navigation', { name: 'Settings' })
    expect(nav).toHaveTextContent('Organization · Acme')
    expect(nav).not.toHaveTextContent('Platform')
    expect(nav).not.toHaveTextContent('Blueprints')
  })

  it('sends a page the user cannot open to the first page', async () => {
    renderAt('/settings/platform/users')
    await waitFor(() =>
      expect(window.location.pathname).toBe('/settings/personal/account'),
    )
  })

  it('does not show an organization page without an organization', () => {
    state.org = null
    try {
      renderAt('/settings/organization/teams')
      expect(screen.queryByText('teams page')).not.toBeInTheDocument()
      expect(
        screen.getByText('Select an organization to manage teams.'),
      ).toBeInTheDocument()
    } finally {
      state.org = { name: 'Acme', slug: 'acme' }
    }
  })
})
