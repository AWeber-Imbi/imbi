import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { render, screen } from '@/test/utils'

const auth = vi.hoisted(() => ({
  user: {
    display_name: 'Admin',
    email: 'admin@example.com',
    is_admin: true,
    organizations: [] as {
      organization_slug: string
      permissions: string[]
    }[],
    permissions: ['prompt:read'],
  },
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({
    organizations: [{ name: 'Acme', slug: 'acme' }],
    selectedOrganization: { name: 'Acme', slug: 'acme' },
    setSelectedOrganization: vi.fn(),
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/ThemeContext', () => ({
  useTheme: () => ({ isDarkMode: false, toggleTheme: vi.fn() }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ logout: vi.fn(), user: auth.user }),
}))

const ADMIN = auth.user

describe('Navigation', () => {
  it('shows the zones and links Settings to the Settings area', async () => {
    auth.user = ADMIN
    const { Navigation } = await import('../Navigation')
    render(<Navigation />)
    for (const zone of ['Catalog', 'Work', 'Automate', 'Reports']) {
      expect(screen.getAllByText(zone).length).toBeGreaterThan(0)
    }
    // The logo is the Home link.
    expect(screen.getByRole('link', { name: 'Home' })).toHaveAttribute(
      'href',
      '/dashboard',
    )
    expect(screen.queryByText('Admin')).not.toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute(
      'href',
      '/settings',
    )
  })

  it('hides the organization picker when there is only one org', async () => {
    auth.user = ADMIN
    const { Navigation } = await import('../Navigation')
    render(<Navigation />)
    expect(screen.queryByText('Acme')).not.toBeInTheDocument()
  })

  it('opens a zone menu on click', async () => {
    auth.user = ADMIN
    const { Navigation } = await import('../Navigation')
    render(<Navigation />)
    const [catalog] = screen.getAllByRole('button', { name: /Catalog/ })
    await userEvent.click(catalog)
    expect(
      await screen.findByRole('menuitem', { name: /Projects/ }),
    ).toBeInTheDocument()
    expect(screen.getByRole('menuitem', { name: /Graph/ })).toBeInTheDocument()
  })

  it('hides a zone with no page the user can open', async () => {
    auth.user = {
      ...ADMIN,
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['ticket:read'] },
      ],
    }
    const { Navigation } = await import('../Navigation')
    render(<Navigation />)
    expect(screen.queryByText('Automate')).not.toBeInTheDocument()
    expect(screen.getByRole('button', { name: /Work/ })).toBeInTheDocument()
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute(
      'href',
      '/settings',
    )
  })
})
