import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Webhook } from '@/types'

import { WebhookHistory } from '../WebhookHistory'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getEvent: vi.fn(),
  getProjectsSlim: vi.fn(),
  listAdminEvents: vi.fn(),
  listWebhooks: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

describe('WebhookHistory', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.getProjectsSlim).mockResolvedValue([])
    vi.mocked(endpoints.listAdminEvents).mockResolvedValue({
      entries: [
        {
          attributed_to: '',
          id: 'e1',
          integration: 'github',
          metadata: {},
          payload: {},
          project_id: 'p1',
          recorded_at: '2026-12-02T00:00:00Z',
          type: 'webhook',
        },
      ],
      nextCursor: undefined,
    })
    // Front has no integration: an organization webhook.
    vi.mocked(endpoints.listWebhooks).mockResolvedValue([
      { id: 'wh-gh', integration: { name: 'GitHub' }, name: 'GitHub' },
      { id: 'wh-front', name: 'Front' },
    ] as Webhook[])
  })

  it('filters by a webhook that has no integration', async () => {
    render(<WebhookHistory />)
    fireEvent.keyDown(screen.getByRole('combobox', { name: 'Webhook' }), {
      key: 'ArrowDown',
    })
    fireEvent.click(await screen.findByRole('option', { name: 'Front' }))
    await waitFor(() =>
      expect(endpoints.listAdminEvents).toHaveBeenLastCalledWith(
        expect.objectContaining({
          filters: expect.objectContaining({ webhook_id: 'wh-front' }),
          orgSlug: 'acme',
        }),
        expect.anything(),
      ),
    )
  })

  it('reports a webhook list failure next to the selector', async () => {
    vi.mocked(endpoints.listWebhooks).mockRejectedValue(new Error('boom'))
    render(<WebhookHistory />)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Could not load webhooks',
    )
  })

  it('reloads on demand and on the chosen interval', async () => {
    vi.useFakeTimers({ shouldAdvanceTime: true })
    try {
      render(<WebhookHistory />)
      await waitFor(() =>
        expect(endpoints.listAdminEvents).toHaveBeenCalledTimes(1),
      )
      fireEvent.click(screen.getByRole('button', { name: 'Refresh now' }))
      await waitFor(() =>
        expect(endpoints.listAdminEvents).toHaveBeenCalledTimes(2),
      )
      fireEvent.pointerDown(
        screen.getByRole('button', { name: 'Auto-refresh interval' }),
        { button: 0, ctrlKey: false },
      )
      fireEvent.click(await screen.findByRole('menuitemradio', { name: '30s' }))
      await vi.advanceTimersByTimeAsync(30_000)
      await waitFor(() =>
        expect(endpoints.listAdminEvents).toHaveBeenCalledTimes(3),
      )
    } finally {
      vi.useRealTimers()
    }
  })

  it('shows that auto-refresh is paused after loading more', async () => {
    vi.mocked(endpoints.listAdminEvents).mockResolvedValueOnce({
      entries: [],
      nextCursor: 'c1',
    })
    render(<WebhookHistory />)
    fireEvent.pointerDown(
      screen.getByRole('button', { name: 'Auto-refresh interval' }),
      { button: 0, ctrlKey: false },
    )
    fireEvent.click(await screen.findByRole('menuitemradio', { name: '30s' }))
    expect(screen.queryByText(/Auto-refresh paused/)).toBeNull()
    fireEvent.click(await screen.findByRole('button', { name: 'Load more' }))
    expect(await screen.findByText(/Auto-refresh paused/)).toBeInTheDocument()
  })
})
