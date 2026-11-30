import { beforeEach, describe, expect, it, vi } from 'vitest'

import type { ServicePause } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getServicePauses: vi.fn(),
  pauseService: vi.fn(),
  resumeService: vi.fn(),
}))

vi.mock('sonner', () => ({ toast: { error: vi.fn() } }))

const state = (overrides: Partial<ServicePause> = {}): ServicePause => ({
  in_flight: 0,
  paused: false,
  service: 'workflows',
  ...overrides,
})

const rows: ServicePause[] = [
  state({ in_flight: 2 }),
  state({
    in_flight: 3,
    paused: true,
    paused_by: 'ops@example.com',
    reason: 'deploy',
    service: 'scheduler',
  }),
  state({ paused: true, service: 'harness' }),
]

const renderPauses = async () => {
  const { ServicePauses } = await import('../ServicePauses')
  render(<ServicePauses />)
  await waitFor(() =>
    expect(screen.getByText('Workflow engine')).toBeInTheDocument(),
  )
}

describe('ServicePauses', () => {
  beforeEach(async () => {
    const endpoints = await import('@/api/endpoints')
    vi.mocked(endpoints.getServicePauses).mockResolvedValue(rows)
    vi.mocked(endpoints.pauseService).mockResolvedValue(rows)
    vi.mocked(endpoints.resumeService).mockResolvedValue(rows)
  })

  it('shows the drain state of each service', async () => {
    await renderPauses()
    expect(screen.getByText('Running — 2 in progress')).toBeInTheDocument()
    expect(screen.getByText('Draining — 3 in progress')).toBeInTheDocument()
    expect(screen.getByText('Drained')).toBeInTheDocument()
    expect(screen.getByText(/by ops@example.com — deploy/)).toBeInTheDocument()
  })

  it('pauses with a reason', async () => {
    const endpoints = await import('@/api/endpoints')
    await renderPauses()
    fireEvent.click(screen.getByRole('button', { name: /pause/i }))
    fireEvent.change(await screen.findByLabelText(/reason/i), {
      target: { value: ' deploy 2.67.0 ' },
    })
    fireEvent.click(screen.getByRole('button', { name: /^pause$/i }))
    await waitFor(() =>
      expect(endpoints.pauseService).toHaveBeenCalledWith(
        'workflows',
        'deploy 2.67.0',
      ),
    )
  })

  it('resumes a paused service', async () => {
    const endpoints = await import('@/api/endpoints')
    await renderPauses()
    fireEvent.click(screen.getAllByRole('button', { name: /resume/i })[0])
    await waitFor(() =>
      expect(endpoints.resumeService).toHaveBeenCalledWith(
        'scheduler',
        expect.anything(),
      ),
    )
  })
})
