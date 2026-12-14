import { screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it, vi } from 'vitest'

import { updateOrganization } from '@/api/endpoints'
import { render } from '@/test/utils'

import { OpsLogTicketSettings } from '../OpsLogTicketSettings'

// fallow-ignore-next-line unresolved-import
vi.mock('@/contexts/OrganizationContext', () => ({
  useOrganization: () => ({
    selectedOrganization: {
      opslog_ticket_required: ['Deployed'],
      slug: 'acme',
    },
  }),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  updateOrganization: vi.fn().mockResolvedValue({}),
}))

describe('OpsLogTicketSettings', () => {
  it('saves the entry types that need a ticket', async () => {
    const user = userEvent.setup()
    render(<OpsLogTicketSettings />)

    expect(screen.getByRole('checkbox', { name: 'Deployed' })).toBeChecked()
    await user.click(screen.getByRole('checkbox', { name: 'Released' }))

    expect(updateOrganization).toHaveBeenCalledWith('acme', [
      {
        op: 'replace',
        path: '/opslog_ticket_required',
        value: ['Deployed', 'Released'],
      },
    ])
  })
})
