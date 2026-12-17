import { MemoryRouter, Route, Routes } from 'react-router-dom'

import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import {
  fireEvent,
  render,
  screen,
  waitFor,
  within,
} from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { listAdminUsers, updateAdminUser } from '@/api/endpoints'
import type { AdminUser } from '@/types'

import { UserManagement } from '../UserManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createAdminUser: vi.fn(),
  deleteAdminUser: vi.fn(),
  getAdminUser: vi.fn(),
  listAdminUsers: vi.fn(),
  updateAdminUser: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
}))

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/platform/users']}>
        <Routes>
          <Route
            element={<UserManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

function user(name: string, extra: Partial<AdminUser> = {}): AdminUser {
  return {
    display_name: name,
    email: `${name.toLowerCase()}@example.com`,
    is_active: true,
    is_admin: false,
    is_service_account: false,
    last_login: null,
    ...extra,
  } as AdminUser
}

const toggleInactive = () =>
  fireEvent.click(screen.getByRole('switch', { name: 'Show inactive users' }))

const names = () =>
  within(screen.getAllByRole('rowgroup')[1])
    .getAllByRole('row')
    .map((r) => r.textContent?.match(/Alpha|Beta|Robot/)?.[0])

describe('UserManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(listAdminUsers).mockResolvedValue([
      user('Alpha'),
      user('Beta', { is_active: false, is_admin: true }),
      user('Robot', { is_service_account: true }),
    ])
  })

  it('hides inactive users until the switch is on', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(names()).toEqual(['Alpha'])
    toggleInactive()
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Status' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Inactive'),
    )
    await waitFor(() => expect(names()).toEqual(['Beta']))
    // The Status filter that stays set does not empty the table.
    toggleInactive()
    expect(names()).toEqual(['Alpha'])
  })

  it('hides service accounts and sorts from a header', async () => {
    renderPage()
    await screen.findByText('Alpha')
    toggleInactive()
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /^Type/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('filters by type from the header', async () => {
    renderPage()
    await screen.findByText('Alpha')
    toggleInactive()
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Type' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('Admin'),
    )
    await waitFor(() => expect(names()).toEqual(['Beta']))
  })

  it('links each row to the user and keeps the active toggle', async () => {
    vi.mocked(updateAdminUser).mockResolvedValue({} as AdminUser)
    renderPage()
    await screen.findByText('Alpha')
    expect(screen.getByRole('link', { name: 'Open Alpha' })).toHaveAttribute(
      'href',
      '/settings/platform/users/alpha%40example.com',
    )
    fireEvent.click(
      screen.getByRole('button', { name: 'Deactivate alpha@example.com' }),
    )
    await waitFor(() =>
      expect(updateAdminUser).toHaveBeenCalledWith('alpha@example.com', [
        { op: 'replace', path: '/is_active', value: false },
      ]),
    )
  })

  it('hides a column from the column picker', async () => {
    renderPage()
    await screen.findByText('Alpha')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Email' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-users',
      '["email"]',
    )
  })
})
