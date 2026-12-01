import { fireEvent, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { render, screen } from '@/test/utils'

import { TicketSlackChannel } from '../TicketSlackChannel'
import { task } from './taskFixtures'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({ startTicketSlackChannel: vi.fn() }))

describe('TicketSlackChannel', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    vi.mocked(endpoints.startTicketSlackChannel).mockResolvedValue(undefined)
  })

  it('asks the Slack bot for a channel', async () => {
    render(<TicketSlackChannel orgSlug="acme" task={task()} />)
    fireEvent.click(screen.getByRole('button', { name: 'Start in Slack' }))
    await waitFor(() =>
      expect(endpoints.startTicketSlackChannel).toHaveBeenCalledWith(
        'acme',
        'T-1',
      ),
    )
    expect(
      await screen.findByText('Check Slack for the channel.'),
    ).toBeInTheDocument()
    // A failed channel in Slack can be asked for again.
    expect(screen.getByRole('button', { name: 'Start in Slack' })).toBeEnabled()
  })

  it('opens the channel of a ticket that has one', () => {
    render(
      <TicketSlackChannel
        orgSlug="acme"
        task={task({ slack_channel_id: 'C123' })}
      />,
    )
    expect(screen.getByRole('link', { name: 'Open in Slack' })).toHaveAttribute(
      'href',
      'https://slack.com/app_redirect?channel=C123',
    )
  })
})
