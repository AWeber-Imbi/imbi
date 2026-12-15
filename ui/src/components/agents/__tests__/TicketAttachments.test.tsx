import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

import { TicketAttachmentsTab } from '../TicketAttachments'
import { task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  addTicketAttachment: vi.fn().mockResolvedValue({}),
  getTicketAttachmentUrl: (org: string, ticket: string, id: string) =>
    `/api/${org}/${ticket}/${id}`,
  listTicketAttachments: vi.fn(),
  removeTicketAttachment: vi.fn().mockResolvedValue(undefined),
}))

const auth = { email: 'x@example.com', permissions: ['ticket:manage'] }

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useAuth', () => ({
  useAuth: () => ({
    user: {
      email: auth.email,
      is_admin: false,
      organizations: [
        { organization_slug: 'acme', permissions: auth.permissions },
      ],
      permissions: auth.permissions,
    },
  }),
}))

describe('TicketAttachmentsTab', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    auth.email = 'x@example.com'
    auth.permissions = ['ticket:manage']
    vi.mocked(endpoints.listTicketAttachments).mockResolvedValue([
      {
        content_type: 'text/plain',
        created_at: '2026-10-08T12:00:00Z',
        filename: 'app.log',
        id: 'u1',
        size: 2048,
        uploaded_by: 'dev@example.com',
      },
    ])
  })

  it('lists, attaches, and removes files', async () => {
    render(<TicketAttachmentsTab orgSlug="acme" task={task()} />)
    expect(
      await screen.findByRole('link', { name: 'app.log' }),
    ).toHaveAttribute('href', '/api/acme/T-1/u1')
    expect(screen.getByText(/2\.0 KiB/)).toBeInTheDocument()

    const files = [new File(['a'], 'a.txt'), new File(['b'], 'b.txt')]
    fireEvent.change(screen.getByLabelText('Files to attach'), {
      target: { files },
    })
    await waitFor(() =>
      expect(endpoints.addTicketAttachment).toHaveBeenCalledTimes(2),
    )
    expect(endpoints.addTicketAttachment).toHaveBeenCalledWith(
      'acme',
      'T-1',
      files[1],
    )

    fireEvent.click(screen.getByRole('button', { name: 'Remove app.log' }))
    expect(endpoints.removeTicketAttachment).not.toHaveBeenCalled()
    fireEvent.click(screen.getByRole('button', { name: 'Remove file' }))
    await waitFor(() =>
      expect(endpoints.removeTicketAttachment).toHaveBeenCalledWith(
        'acme',
        'T-1',
        'u1',
      ),
    )
  })

  it('shows a failed removal after a failed upload', async () => {
    vi.mocked(endpoints.addTicketAttachment).mockRejectedValueOnce(
      new Error('upload failed'),
    )
    vi.mocked(endpoints.removeTicketAttachment).mockRejectedValueOnce(
      new Error('removal failed'),
    )
    render(<TicketAttachmentsTab orgSlug="acme" task={task()} />)
    fireEvent.change(await screen.findByLabelText('Files to attach'), {
      target: { files: [new File(['a'], 'a.txt')] },
    })
    await screen.findByText(/upload failed/)
    fireEvent.click(
      await screen.findByRole('button', { name: 'Remove app.log' }),
    )
    fireEvent.click(screen.getByRole('button', { name: 'Remove file' }))
    expect(await screen.findByText(/removal failed/)).toBeInTheDocument()
  })

  it('lets the owner change files, and nobody when archived', async () => {
    auth.permissions = []
    const owned = task({ owner: 'X@example.com' })
    const { unmount } = render(
      <TicketAttachmentsTab orgSlug="acme" task={owned} />,
    )
    await screen.findByRole('button', { name: 'Attach files' })
    unmount()
    for (const t of [
      task({ assignee: null, owner: 'other@example.com' }),
      task({ log_archived_at: '2026-10-09T12:00:00Z', owner: auth.email }),
    ]) {
      const view = render(<TicketAttachmentsTab orgSlug="acme" task={t} />)
      await screen.findByRole('link', { name: 'app.log' })
      expect(screen.queryByRole('button')).toBeNull()
      view.unmount()
    }
  })
})
