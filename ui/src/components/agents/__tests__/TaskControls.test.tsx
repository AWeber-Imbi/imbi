import { fireEvent, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render, screen } from '@/test/utils'

import { TaskControls } from '../TaskDetail'
import { task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', async (importOriginal) => ({
  ...(await importOriginal<typeof import('@/api/endpoints')>()),
  listOrganizationMembers: vi.fn(),
  reassignTicket: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      email: 'lead@example.com',
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: ['ticket:manage'] },
      ],
      permissions: [],
    },
  }),
}))

describe('TaskControls reassign', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.reassignTicket).mockResolvedValue(task())
    vi.mocked(endpoints.listOrganizationMembers).mockResolvedValue([
      { display_name: 'Ops Person', email: 'ops@example.com', is_active: true },
    ] as unknown as Awaited<
      ReturnType<typeof endpoints.listOrganizationMembers>
    >)
  })

  it('reassigns to an org member picked by name', async () => {
    render(<TaskControls orgSlug="acme" task={task()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Reassign ticket' }))
    const submit = screen.getByRole('button', { name: 'Reassign' })
    expect(submit).toHaveProperty('disabled', true)
    fireEvent.click(screen.getByRole('button', { name: 'New owner' }))
    fireEvent.click(await screen.findByRole('option', { name: /Ops Person/ }))
    fireEvent.click(submit)
    await waitFor(() =>
      expect(endpoints.reassignTicket).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'ops@example.com',
      ),
    )
  })

  it('reassigns to a typed email when the roster cannot load', async () => {
    vi.mocked(endpoints.listOrganizationMembers).mockRejectedValue(
      new Error('403'),
    )
    render(<TaskControls orgSlug="acme" task={task()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Reassign ticket' }))
    fireEvent.click(screen.getByRole('button', { name: 'New owner' }))
    await screen.findByText('Could not load the people. Type an email address.')
    fireEvent.change(screen.getByPlaceholderText(/Search people/), {
      target: { value: 'dev@example.com' },
    })
    fireEvent.click(
      await screen.findByRole('option', { name: 'Use dev@example.com' }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Reassign' }))
    await waitFor(() =>
      expect(endpoints.reassignTicket).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'dev@example.com',
      ),
    )
  })

  it('shows a loading state while the roster loads', async () => {
    vi.mocked(endpoints.listOrganizationMembers).mockReturnValue(
      new Promise(() => {}),
    )
    render(<TaskControls orgSlug="acme" task={task()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Reassign ticket' }))
    fireEvent.click(screen.getByRole('button', { name: 'New owner' }))
    expect(await screen.findByText('Loading people…')).toBeTruthy()
    expect(screen.queryByText('No people match.')).toBeNull()
  })
})
