import { describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { fireEvent, render, screen } from '@/test/utils'
import type { IncidentView } from '@/types'

import { IncidentsTab } from '../IncidentsTab'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ searchProjectIncidents: vi.fn() }))

const incident = (id: string, title: string, created_at: string) =>
  ({
    created_at,
    id,
    status: 'resolved',
    title,
    url: `https://pd.example/${id}`,
  }) as IncidentView

describe('IncidentsTab', () => {
  it('sorts the incidents by a column header', async () => {
    vi.mocked(endpoints.searchProjectIncidents).mockResolvedValue({
      incidents: [
        incident('P1', 'Disk full', '2026-12-01T10:00:00Z'),
        incident('P2', 'API down', '2026-12-02T10:00:00Z'),
      ],
      next_cursor: null,
      total: 2,
    })
    render(<IncidentsTab orgSlug="acme" projectId="p-1" />)
    await screen.findByText('Disk full')
    const titles = () =>
      screen
        .getAllByRole('link')
        .map((a) => a.textContent)
        .filter((t) => t === 'Disk full' || t === 'API down')
    expect(titles()).toEqual(['Disk full', 'API down'])
    fireEvent.click(screen.getByRole('button', { name: 'Incident' }))
    expect(titles()).toEqual(['API down', 'Disk full'])
    fireEvent.click(screen.getByRole('button', { name: 'Opened' }))
    expect(titles()).toEqual(['API down', 'Disk full'])
  })
})
