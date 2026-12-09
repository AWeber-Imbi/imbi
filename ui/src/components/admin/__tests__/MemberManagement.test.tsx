import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { useHasPermission } from '@/hooks/useHasPermission'
import { fireEvent, render, screen, waitFor, within } from '@/test/utils'
import type { OrganizationMember, Role } from '@/types'

import { MemberManagement } from '../MemberManagement'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getRoles: vi.fn(),
  inviteOrganizationMember: vi.fn(),
  listOrganizationMembers: vi.fn(),
  removeOrganizationMember: vi.fn(),
  updateOrganizationMemberRole: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOptionalOrganization: () => null,
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: vi.fn(() => true),
}))

const member = (email: string, role: string): OrganizationMember => ({
  display_name: email.split('@')[0],
  email,
  id: email,
  is_active: true,
  role,
})

describe('MemberManagement', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(useHasPermission).mockReturnValue(true)
    vi.mocked(endpoints.listOrganizationMembers).mockResolvedValue([
      member('ana@example.com', 'admin'),
      member('bo@example.com', 'developer'),
    ])
    vi.mocked(endpoints.getRoles).mockResolvedValue([
      { name: 'Admin', slug: 'admin' } as Role,
      { name: 'Developer', slug: 'developer' } as Role,
      { name: 'Imbi Scheduler', slug: 'imbi-scheduler' } as Role,
      { name: 'Operator', platform: true, slug: 'operator' } as Role,
    ])
  })

  it('changes a role with the organization route', async () => {
    vi.mocked(endpoints.updateOrganizationMemberRole).mockResolvedValue()
    render(<MemberManagement />)
    const select = await screen.findByRole('combobox', {
      name: 'Role for bo@example.com',
    })
    fireEvent.keyDown(select, { key: 'ArrowDown' })
    fireEvent.click(await screen.findByRole('option', { name: 'Admin' }))
    await waitFor(() =>
      expect(endpoints.updateOrganizationMemberRole).toHaveBeenCalledWith(
        'acme',
        'bo@example.com',
        [{ op: 'replace', path: '/role_slug', value: 'admin' }],
      ),
    )
  })

  it('hides the service account and platform roles', async () => {
    render(<MemberManagement />)
    fireEvent.keyDown(
      await screen.findByRole('combobox', { name: 'Role for bo@example.com' }),
      { key: 'ArrowDown' },
    )
    expect(await screen.findByRole('option', { name: 'Admin' })).toBeVisible()
    expect(screen.queryByRole('option', { name: 'Imbi Scheduler' })).toBeNull()
    expect(screen.queryByRole('option', { name: 'Operator' })).toBeNull()
  })

  it('removes a member with the organization route', async () => {
    vi.mocked(endpoints.removeOrganizationMember).mockResolvedValue()
    render(<MemberManagement />)
    const row = (await screen.findByText('bo@example.com')).closest('tr')!
    fireEvent.click(within(row).getByRole('button', { name: /delete/i }))
    fireEvent.click(await screen.findByRole('button', { name: /^delete$/i }))
    await waitFor(() =>
      expect(endpoints.removeOrganizationMember).toHaveBeenCalledWith(
        'acme',
        'bo@example.com',
      ),
    )
  })

  it('invites a user', async () => {
    vi.mocked(endpoints.inviteOrganizationMember).mockResolvedValue({
      email: 'new@example.com',
    })
    render(<MemberManagement />)
    fireEvent.click(
      await screen.findByRole('button', { name: 'Invite member' }),
    )
    fireEvent.change(screen.getByLabelText(/Email/), {
      target: { value: 'new@example.com' },
    })
    fireEvent.change(screen.getByLabelText(/Display name/), {
      target: { value: 'New' },
    })
    const dialog = screen.getByRole('dialog')
    fireEvent.keyDown(within(dialog).getByRole('combobox', { name: 'Role' }), {
      key: 'ArrowDown',
    })
    fireEvent.click(await screen.findByRole('option', { name: 'Developer' }))
    fireEvent.click(within(dialog).getByRole('button', { name: 'Invite' }))
    await waitFor(() =>
      expect(endpoints.inviteOrganizationMember).toHaveBeenCalledWith('acme', {
        display_name: 'New',
        email: 'new@example.com',
        role_slug: 'developer',
      }),
    )
  })

  it('is read-only without organization:members:manage', async () => {
    vi.mocked(useHasPermission).mockReturnValue(false)
    render(<MemberManagement />)
    expect(await screen.findByText('bo@example.com')).toBeInTheDocument()
    expect(screen.getByText('developer')).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Invite member' })).toBeNull()
    expect(screen.queryByRole('combobox')).toBeNull()
  })

  it('disables the controls until the roles load', async () => {
    let resolveRoles: (roles: Role[]) => void = () => {}
    vi.mocked(endpoints.getRoles).mockReturnValue(
      new Promise((resolve) => {
        resolveRoles = resolve
      }),
    )
    render(<MemberManagement />)
    const select = await screen.findByRole('combobox', {
      name: 'Role for bo@example.com',
    })
    expect(select).toBeDisabled()
    expect(screen.queryByRole('button', { name: 'Invite member' })).toBeNull()
    resolveRoles([{ name: 'Admin', slug: 'admin' } as Role])
    await waitFor(() => expect(select).toBeEnabled())
    expect(screen.getByRole('button', { name: 'Invite member' })).toBeVisible()
  })

  it('shows a roles failure instead of controls with no roles', async () => {
    vi.mocked(endpoints.getRoles).mockRejectedValue(new Error('boom'))
    render(<MemberManagement />)
    expect(await screen.findByText('Failed to load roles')).toBeInTheDocument()
    expect(screen.queryByRole('combobox')).toBeNull()
  })

  const names = () =>
    screen
      .getAllByRole('row')
      .slice(1)
      .map((r) => within(r).getAllByRole('cell')[0].textContent)

  it.each([
    ['Role', 'Developer'],
    ['Status', 'Inactive'],
  ])('filters by %s from the header', async (label, option) => {
    vi.mocked(endpoints.listOrganizationMembers).mockResolvedValue([
      member('ana@example.com', 'admin'),
      { ...member('bo@example.com', 'developer'), is_active: false },
    ])
    render(<MemberManagement />)
    await screen.findByText('bo@example.com')
    fireEvent.click(screen.getByRole('button', { name: `Filter by ${label}` }))
    fireEvent.click(within(await screen.findByRole('dialog')).getByText(option))
    await waitFor(() =>
      expect(screen.queryByText('ana@example.com')).not.toBeInTheDocument(),
    )
    expect(screen.getByText('bo@example.com')).toBeInTheDocument()
  })

  it('sorts by member name and links each row to the profile', async () => {
    render(<MemberManagement />)
    await screen.findByText('bo@example.com')
    const member = () => screen.getByRole('button', { name: /^Member/ })
    fireEvent.click(member())
    await waitFor(() => expect(names()[0]).toContain('ana'))
    fireEvent.click(member())
    await waitFor(() => expect(names()[0]).toContain('bo'))
    expect(screen.getByRole('link', { name: 'Open bo' })).toHaveAttribute(
      'href',
      '/users/bo%40example.com',
    )
  })

  it('hides a column from the column picker', async () => {
    render(<MemberManagement />)
    await screen.findByText('bo@example.com')
    fireEvent.pointerDown(screen.getByRole('button', { name: 'Columns' }), {
      button: 0,
      ctrlKey: false,
    })
    fireEvent.click(
      await screen.findByRole('menuitemcheckbox', { name: 'Status' }),
    )
    await waitFor(() =>
      expect(
        screen.queryByRole('columnheader', { name: /Status/ }),
      ).not.toBeInTheDocument(),
    )
    expect(localStorage.setItem).toHaveBeenCalledWith(
      'columns.members',
      '["status"]',
    )
  })
})
