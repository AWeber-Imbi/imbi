import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { act, renderHook, waitFor } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'
import { queryKeys } from '@/lib/queryKeys'
import type { Ticket, TicketEvent } from '@/types'

import { useTicket, useTicketEvents } from '../taskQueries'

const event = (seq: number, type = 'comment.added') =>
  ({ seq, type }) as unknown as TicketEvent
const ticket = (status: string) =>
  ({ agent_activity: 'working', last_seq: 0, status }) as unknown as Ticket

describe('useTicketEvents', () => {
  let qc: QueryClient
  // The server state. The test changes it between reads.
  let server: { events: TicketEvent[]; status: string }

  beforeEach(() => {
    vi.restoreAllMocks()
    qc = new QueryClient({ defaultOptions: { queries: { retry: false } } })
    server = { events: [event(1)], status: 'open' }
    vi.spyOn(endpoints, 'getTicket').mockImplementation(async () =>
      ticket(server.status),
    )
    vi.spyOn(endpoints, 'listTicketEvents').mockImplementation(
      async (_org, _id, after) => server.events.filter((e) => e.seq > after),
    )
  })

  it('reads the final events when the ticket poll sees the close first (UI-2)', async () => {
    // As in TaskDetail: live comes from the ticket cache.
    const { result } = renderHook(
      () => {
        const task = useTicket('o', 'T-1')
        const live = !!task.data && task.data.status !== 'closed'
        return useTicketEvents('o', 'T-1', live)
      },
      {
        wrapper: ({ children }) => (
          <QueryClientProvider client={qc}>{children}</QueryClientProvider>
        ),
      },
    )
    await waitFor(() => expect(result.current.data).toHaveLength(1))

    // The agent writes more events and closes the task in one commit.
    server = {
      events: [event(1), event(2), event(3, 'ticket.closed')],
      status: 'closed',
    }
    // The ticket poll lands before the next events poll.
    await act(() =>
      qc.refetchQueries({ queryKey: queryKeys.ticket('o', 'T-1') }),
    )

    await waitFor(() =>
      expect(result.current.data?.map((e) => e.seq)).toEqual([1, 2, 3]),
    )
  })

  it.each([
    [true, false, 3000],
    [false, true, 15_000],
    [false, false, false],
  ])('polls with live %s and slow %s every %s ms', (live, slow, interval) => {
    renderHook(() => useTicketEvents('o', 'T-1', live, slow), {
      wrapper: ({ children }) => (
        <QueryClientProvider client={qc}>{children}</QueryClientProvider>
      ),
    })
    const query = qc
      .getQueryCache()
      .find({ queryKey: queryKeys.ticketEvents('o', 'T-1') })
    expect(query?.observers[0].options.refetchInterval).toBe(interval)
  })
})
