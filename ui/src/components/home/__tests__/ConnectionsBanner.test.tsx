import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import { fireEvent, render, screen } from '@/test/utils'

import { ConnectionsBanner } from '../ConnectionsBanner'

// fallow-ignore-next-line unresolved-import
vi.mock('@/api/endpoints', () => ({
  getMyIdentities: vi.fn().mockResolvedValue([]),
}))

// fallow-ignore-next-line unresolved-import
vi.mock('@/hooks/useConnectableIdentities', () => ({
  useConnectableIdentities: () => ({
    connectable: [
      {
        integration: { id: 'gh', name: 'GitHub' },
        plugin: { capabilities: [], description: 'Code host' },
      },
      {
        integration: { id: 'jira', name: 'Jira' },
        plugin: { capabilities: [], description: 'Tickets' },
      },
    ],
  }),
}))

const KEY = 'imbi-home-connection-snooze'

const renderBanner = () =>
  render(
    <QueryClientProvider client={new QueryClient()}>
      <ConnectionsBanner orgSlug="acme" />
    </QueryClientProvider>,
  )

describe('ConnectionsBanner', () => {
  beforeEach(() => vi.mocked(localStorage.getItem).mockReturnValue(null))

  it('hides a row on Not now and saves the snooze', async () => {
    renderBanner()
    fireEvent.click(
      await screen.findByRole('button', {
        name: /Remind me later about GitHub/,
      }),
    )
    expect(screen.queryByText(/GitHub/)).not.toBeInTheDocument()
    const [key, value] = vi.mocked(localStorage.setItem).mock.calls.at(-1)!
    expect(key).toBe(KEY)
    expect(JSON.parse(value).gh).toBeGreaterThan(Date.now())
  })

  it('keeps a saved snooze hidden', async () => {
    vi.mocked(localStorage.getItem).mockImplementation((k) =>
      k === KEY ? JSON.stringify({ gh: Date.now() + 60_000 }) : null,
    )
    renderBanner()
    expect(await screen.findByText(/Connect Jira/)).toBeInTheDocument()
    expect(screen.queryByText(/GitHub/)).not.toBeInTheDocument()
  })
})
