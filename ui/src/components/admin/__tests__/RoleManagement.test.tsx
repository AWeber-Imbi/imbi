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

import { getRoles } from '@/api/endpoints'

import { RoleManagement } from '../RoleManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  createRole: vi.fn(),
  deleteRole: vi.fn(),
  getRole: vi.fn(),
  getRoles: vi.fn(),
  grantPermission: vi.fn(),
  revokePermission: vi.fn(),
  updateRole: vi.fn(),
}))

type Role = Awaited<ReturnType<typeof getRoles>>[number]

function renderPage() {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <MemoryRouter initialEntries={['/settings/platform/roles']}>
        <Routes>
          <Route
            element={<RoleManagement />}
            path="/settings/:scope/:section"
          />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  )
}

const role = (name: string, isSystem: boolean) =>
  ({
    description: null,
    is_system: isSystem,
    name,
    slug: name.toLowerCase(),
    updated_at: null,
  }) as unknown as Role

const names = () =>
  within(screen.getAllByRole('rowgroup')[1])
    .getAllByRole('row')
    .map((r) => r.textContent?.match(/Alpha|Beta/)?.[0])

describe('RoleManagement', () => {
  beforeEach(() => {
    vi.mocked(localStorage.getItem).mockReturnValue(null)
    vi.mocked(getRoles).mockResolvedValue([
      role('Alpha', false),
      role('Beta', true),
    ])
  })

  it('sorts from a header', async () => {
    renderPage()
    await screen.findByText('Beta')
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /^Type/ }))
    expect(names()).toEqual(['Alpha', 'Beta'])
    fireEvent.click(screen.getByRole('button', { name: /^Type/ }))
    expect(names()).toEqual(['Beta', 'Alpha'])
  })

  it('filters by type from the header', async () => {
    renderPage()
    await screen.findByText('Beta')
    fireEvent.click(screen.getByRole('button', { name: 'Filter by Type' }))
    fireEvent.click(
      within(await screen.findByRole('dialog')).getByText('System'),
    )
    await waitFor(() => expect(names()).toEqual(['Beta']))
  })

  it('links each row to the role page', async () => {
    renderPage()
    await screen.findByText('Alpha')
    expect(screen.getByRole('link', { name: 'Open Alpha' })).toHaveAttribute(
      'href',
      '/settings/platform/roles/alpha',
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
      await screen.findByRole('menuitemcheckbox', { name: 'Slug' }),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.settings-roles',
      '["slug"]',
    )
  })
})
