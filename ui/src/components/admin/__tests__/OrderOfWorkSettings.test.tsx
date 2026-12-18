import { describe, expect, it, vi } from 'vitest'

import { getPmAgent, setPmAgent, updateOrganization } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Organization } from '@/types'

import { OrderOfWorkSettings } from '../OrderOfWorkSettings'

const held = vi.hoisted(() => ({ weights: true }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getPmAgent: vi.fn().mockResolvedValue({ agent: null, paused: false }),
  listAgents: vi.fn().mockResolvedValue([]),
  setPmAgent: vi.fn(),
  updateOrganization: vi.fn(),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: {
      initiative_weights: { high: 4, low: 1, medium: 2, no_initiative: 'low' },
      slug: 'acme',
      stage_targets: {
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      },
    },
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useHasPermission', () => ({
  useHasPermission: (name: string) =>
    name !== 'initiative:weights' || held.weights,
}))

describe('OrderOfWorkSettings', () => {
  it('saves only the group that changed', async () => {
    vi.mocked(updateOrganization).mockResolvedValue({} as Organization)
    render(<OrderOfWorkSettings />)
    // The first High is the weight; the second one is the target factor.
    fireEvent.change(screen.getAllByLabelText('High')[0], {
      target: { value: '5' },
    })
    fireEvent.click(screen.getByRole('button', { name: 'Save changes' }))
    await waitFor(() =>
      expect(updateOrganization).toHaveBeenCalledWith('acme', [
        {
          op: 'replace',
          path: '/initiative_weights',
          value: { high: 5, low: 1, medium: 2, no_initiative: 'low' },
        },
      ]),
    )
  })

  it('refuses a weight of zero', () => {
    render(<OrderOfWorkSettings />)
    fireEvent.change(screen.getAllByLabelText('Low')[0], {
      target: { value: '0' },
    })
    expect(screen.getByRole('button', { name: 'Save changes' })).toBeDisabled()
  })

  it('pauses the PM agent', async () => {
    vi.mocked(setPmAgent).mockResolvedValue({ agent: null, paused: true })
    render(<OrderOfWorkSettings />)
    fireEvent.click(await screen.findByLabelText('Paused'))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(setPmAgent).toHaveBeenCalledWith('acme', {
        agent: null,
        paused: true,
      }),
    )
  })

  it('keeps a deleted PM agent when the pause changes', async () => {
    vi.mocked(getPmAgent).mockResolvedValueOnce({
      agent: 'agent-id',
      paused: false,
    })
    vi.mocked(setPmAgent).mockResolvedValue({
      agent: 'agent-id',
      paused: true,
    })
    render(<OrderOfWorkSettings />)
    expect(await screen.findByText('agent-id (deleted)')).toBeInTheDocument()
    fireEvent.click(screen.getByLabelText('Paused'))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(setPmAgent).toHaveBeenCalledWith('acme', {
        agent: 'agent-id',
        paused: true,
      }),
    )
  })

  it('locks the weights without initiative:weights', () => {
    held.weights = false
    render(<OrderOfWorkSettings />)
    expect(screen.getAllByLabelText('High')[0]).toBeDisabled()
    expect(screen.getAllByLabelText('High')[1]).toBeEnabled()
  })
})
