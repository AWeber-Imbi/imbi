import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { AppSidebar, LAST_PAGE_KEY } from '../AppSidebar'

const ui = vi.hoisted(() => ({
  prefs: {
    closed_groups: [] as string[],
    nav: 'side',
    rail: false,
    settings_open_groups: [] as string[],
  },
  set: vi.fn(),
  toggle: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useUiPreferences', () => ({ useUiPreferences: () => ui }))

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
  useAuth: () => ({
    logout: vi.fn(),
    user: { display_name: 'Ada', email: 'ada@example.com', is_admin: true },
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/components/agents/taskQueries', () => ({
  useWaitingTaskCount: () => ({ data: 4 }),
}))

function renderSidebar(
  props: Partial<{ rail: boolean; settings: boolean }> = {},
) {
  return render(
    <AppSidebar
      drawerOpen={false}
      onCloseDrawer={vi.fn()}
      onReplay={vi.fn()}
      rail={props.rail ?? false}
      settings={props.settings ?? false}
    />,
  )
}

describe('AppSidebar', () => {
  it('shows each zone as an open group with its pages', () => {
    ui.prefs.closed_groups = []
    renderSidebar()
    expect(
      screen.getByRole('link', { name: 'Home, 4 waiting on you' }),
    ).toHaveAttribute('href', '/dashboard')
    const reports = screen.getByRole('button', { name: 'Reports' })
    expect(reports).toHaveAttribute('aria-expanded', 'true')
    expect(screen.getByRole('link', { name: 'Team KPI' })).toHaveAttribute(
      'href',
      '/reports/team-kpi',
    )
    expect(screen.getByRole('link', { name: 'Settings' })).toHaveAttribute(
      'href',
      '/settings',
    )
  })

  it('hides the pages of a closed group and saves a toggle', () => {
    ui.prefs.closed_groups = ['catalog']
    renderSidebar()
    const catalog = screen.getByRole('button', { name: 'Catalog' })
    expect(catalog).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('link', { name: 'Projects' })).toBeNull()
    fireEvent.click(catalog)
    expect(ui.toggle).toHaveBeenCalledWith('closed_groups', 'catalog', false)
    ui.prefs.closed_groups = []
  })

  it('collapses to the rail', () => {
    renderSidebar()
    fireEvent.click(screen.getByRole('button', { name: 'Collapse sidebar' }))
    expect(ui.set).toHaveBeenCalledWith({ rail: true })
  })

  it('shows icons in the rail, and expands again', () => {
    renderSidebar({ rail: true })
    expect(screen.getByRole('button', { name: 'Catalog' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Projects' })).toBeNull()
    fireEvent.click(screen.getByRole('button', { name: 'Expand sidebar' }))
    expect(ui.set).toHaveBeenCalledWith({ rail: false })
  })

  it('holds the Settings nav in Settings, with a way back', () => {
    sessionStorage.setItem(LAST_PAGE_KEY, '/projects?team=pse')
    window.history.pushState({}, '', '/settings/personal/account')
    renderSidebar({ settings: true })
    expect(screen.getByRole('link', { name: 'Back to Imbi' })).toHaveAttribute(
      'href',
      '/projects?team=pse',
    )
    expect(screen.getByLabelText('Find a setting')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Catalog' })).toBeNull()
  })
})
