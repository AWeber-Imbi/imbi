import { describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { SettingsNav } from '../SettingsNav'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { name: 'Acme' } }),
}))

// The `ui` preference, in React state: `ui.saved` is its last value.
const ui = vi.hoisted(() => ({
  initial: [] as string[],
  saved: [] as string[],
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useUiPreferences', async () => {
  const React = await import('react')
  return {
    useUiPreferences: () => {
      const [prefs, setPrefs] = React.useState({
        closed_groups: [],
        nav: 'side',
        rail: false,
        settings_open_groups: ui.initial,
      })
      return {
        prefs,
        toggle: (_field: string, id: string, on: boolean) =>
          setPrefs((p) => {
            const open = on
              ? [...p.settings_open_groups, id]
              : p.settings_open_groups.filter((g) => g !== id)
            ui.saved = open
            return { ...p, settings_open_groups: open }
          }),
      }
    },
  }
})

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useNavAccess', () => ({
  useNavAccess: () => ({ can: () => true, hasLogSources: true, isAdmin: true }),
}))

describe('SettingsNav', () => {
  it('opens only the group of the current page', () => {
    window.history.pushState({}, '', '/settings/organization/environments')
    render(<SettingsNav />)
    expect(screen.getByRole('button', { name: 'Delivery' })).toHaveAttribute(
      'aria-expanded',
      'true',
    )
    expect(screen.getByRole('link', { name: 'Environments' })).toHaveAttribute(
      'aria-current',
      'page',
    )
    const general = screen.getByRole('button', { name: 'General' })
    expect(general).toHaveAttribute('aria-expanded', 'false')
    expect(screen.queryByRole('link', { name: 'Teams' })).toBeNull()
    fireEvent.click(general)
    expect(screen.getByRole('link', { name: 'Teams' })).toBeInTheDocument()
    // Personal pages have no group.
    expect(screen.getByRole('link', { name: 'Account' })).toBeInTheDocument()
  })

  it('opens every matching group while filtering', () => {
    window.history.pushState({}, '', '/settings/personal/account')
    render(<SettingsNav />)
    fireEvent.change(screen.getByLabelText('Find a setting'), {
      target: { value: 'tags' },
    })
    expect(screen.getByRole('link', { name: 'Tags' })).toBeInTheDocument()
    expect(screen.queryByRole('link', { name: 'Account' })).toBeNull()
  })

  it('opens the saved groups, and saves a toggle', () => {
    ui.initial = ['organization.General']
    window.history.pushState({}, '', '/settings/personal/account')
    render(<SettingsNav />)
    expect(screen.getByRole('button', { name: 'General' })).toHaveAttribute(
      'aria-expanded',
      'true',
    )
    fireEvent.click(screen.getByRole('button', { name: 'Delivery' }))
    expect(ui.saved).toEqual(['organization.General', 'organization.Delivery'])
    fireEvent.click(screen.getByRole('button', { name: 'General' }))
    expect(ui.saved).toEqual(['organization.Delivery'])
    ui.initial = []
  })
})
