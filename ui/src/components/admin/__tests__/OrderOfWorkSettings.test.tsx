import { describe, expect, it, vi } from 'vitest'

import { setPmAgent, updateOrganization } from '@/api/endpoints'
import { fireEvent, render, screen, waitFor } from '@/test/utils'
import type { Organization } from '@/types'

import { OrderOfWorkSettings } from '../OrderOfWorkSettings'

const held = vi.hoisted(() => ({ weights: true }))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getPmAgent: vi.fn().mockResolvedValue({
    enabled: false,
    paused: false,
    propose_only: true,
    ticket_limit: 20,
  }),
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
    vi.mocked(setPmAgent).mockResolvedValue({ enabled: false, paused: true })
    render(<OrderOfWorkSettings />)
    fireEvent.click(await screen.findByLabelText('Paused'))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(setPmAgent).toHaveBeenCalledWith('acme', {
        enabled: false,
        paused: true,
        propose_only: true,
        ticket_limit: 20,
      }),
    )
  })

  it('turns the PM agent on', async () => {
    vi.mocked(setPmAgent).mockResolvedValue({ enabled: true, paused: false })
    render(<OrderOfWorkSettings />)
    fireEvent.click(await screen.findByLabelText('On'))
    fireEvent.click(screen.getByRole('button', { name: 'Save PM agent' }))
    await waitFor(() =>
      expect(setPmAgent).toHaveBeenCalledWith('acme', {
        enabled: true,
        paused: false,
        propose_only: true,
        ticket_limit: 20,
      }),
    )
  })

  it('refuses a blank ticket limit', async () => {
    render(<OrderOfWorkSettings />)
    fireEvent.change(await screen.findByLabelText('Ticket limit'), {
      target: { value: '' },
    })
    expect(screen.getByRole('button', { name: 'Save PM agent' })).toBeDisabled()
  })

  it('locks the weights without initiative:weights', () => {
    held.weights = false
    render(<OrderOfWorkSettings />)
    expect(screen.getAllByLabelText('High')[0]).toBeDisabled()
    expect(screen.getAllByLabelText('High')[1]).toBeEnabled()
  })
})
