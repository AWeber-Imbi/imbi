import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { TicketTitle } from '../TicketText'
import { task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ updateTicket: vi.fn() }))

const auth = vi.hoisted(() => ({ email: 'dev@example.com', manage: false }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({ user: { email: auth.email } }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: () => auth.manage,
}))

describe('TicketTitle', () => {
  beforeEach(() => {
    auth.email = 'dev@example.com'
    auth.manage = false
    vi.mocked(endpoints.updateTicket).mockReset()
  })

  it('lets the owner edit the title of an unclaimed ticket', async () => {
    const queued = task({ short_id: 'T-1' })
    vi.mocked(endpoints.updateTicket).mockResolvedValue({
      ...queued,
      title: 'Fix the flaky build',
    })
    render(<TicketTitle orgSlug="acme" task={queued} />)
    fireEvent.click(screen.getByRole('button', { name: 'Edit title' }))
    fireEvent.change(screen.getByRole('textbox', { name: 'Title' }), {
      target: { value: '  Fix the flaky build ' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save' }))
    await waitFor(() =>
      expect(endpoints.updateTicket).toHaveBeenCalledWith('acme', 'T-1', {
        title: 'Fix the flaky build',
      }),
    )
  })

  it('hides the edit control once the agent claims the ticket', () => {
    auth.manage = true
    render(
      <TicketTitle
        orgSlug="acme"
        task={task({ short_id: 'T-1', status: 'running' })}
      />,
    )
    expect(screen.queryByRole('button', { name: 'Edit title' })).toBeNull()
  })

  it('hides the edit control from others without ticket:manage', () => {
    auth.email = 'pat@example.com'
    render(<TicketTitle orgSlug="acme" task={task({ short_id: 'T-1' })} />)
    expect(screen.queryByRole('button', { name: 'Edit title' })).toBeNull()
  })
})
