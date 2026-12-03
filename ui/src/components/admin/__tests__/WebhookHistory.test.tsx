import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Integration } from '@/types'

import { WebhookHistory } from '../WebhookHistory'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getEvent: vi.fn(),
  getProjectsSlim: vi.fn(),
  listAdminEvents: vi.fn(),
  listIntegrations: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({ selectedOrganization: { slug: 'acme' } }),
}))

describe('WebhookHistory', () => {
  beforeEach(() => {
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
    vi.mocked(endpoints.listIntegrations).mockResolvedValue([
      { name: 'GitHub', slug: 'github' },
      { name: 'Grafana', slug: 'grafana' },
    ] as Integration[])
  })

  it('offers integrations that have no loaded rows', async () => {
    render(<WebhookHistory />)
    await waitFor(() =>
      expect(endpoints.listIntegrations).toHaveBeenCalledWith(
        'acme',
        expect.anything(),
      ),
    )
    fireEvent.keyDown(screen.getByRole('combobox', { name: 'Integration' }), {
      key: 'ArrowDown',
    })
    expect(
      await screen.findByRole('option', { name: 'Grafana' }),
    ).toBeInTheDocument()
  })

  it('reports an integration list failure next to the selector', async () => {
    vi.mocked(endpoints.listIntegrations).mockRejectedValue(new Error('boom'))
    render(<WebhookHistory />)
    expect(await screen.findByRole('alert')).toHaveTextContent(
      'Could not load integrations',
    )
  })
})
