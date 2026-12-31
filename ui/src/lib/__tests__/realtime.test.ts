import { QueryClient, QueryObserver } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import {
  connect,
  FALLBACK_MS,
  PAUSED_AFTER_MS,
  setPresence,
  SILENT_MS,
  subscribe,
  useRealtimeStore,
} from '@/lib/realtime'

class FakeSocket {
  static all: FakeSocket[] = []
  static OPEN = 1
  onclose: ((e: { code: number }) => void) | null = null
  onmessage: ((e: { data: string }) => void) | null = null
  onopen: (() => void) | null = null
  readyState = 1
  sent: Record<string, unknown>[] = []
  constructor() {
    FakeSocket.all.push(this)
  }
  close() {}
  receive(message: object) {
    this.onmessage?.({ data: JSON.stringify(message) })
  }
  send(text: string) {
    this.sent.push(JSON.parse(text) as Record<string, unknown>)
  }
}

const topic = 'initiative:acme:LEADS'
const current = () => FakeSocket.all[FakeSocket.all.length - 1]

describe('realtime', () => {
  const queryClient = new QueryClient()
  const invalidate = vi.spyOn(queryClient, 'invalidateQueries')
  const refreshToken = vi.fn(() => Promise.resolve())
  let disconnect: () => void

  beforeEach(() => {
    vi.useFakeTimers()
    vi.stubGlobal('WebSocket', FakeSocket)
    FakeSocket.all = []
    invalidate.mockClear()
    refreshToken.mockClear()
    disconnect = connect({ queryClient, refreshToken, url: 'ws://x' })
  })
  afterEach(() => {
    disconnect()
    vi.useRealTimers()
    vi.unstubAllGlobals()
  })

  const keys = () => invalidate.mock.calls.map((c) => c[0]?.queryKey)

  // The refetch starts after the cancel of the reads in flight.
  const flush = () => vi.advanceTimersByTimeAsync(0)

  it('subscribes once and refetches the resource of an event', async () => {
    const first = subscribe(topic)
    const second = subscribe(topic)
    expect(current().sent).toEqual([{ topic, type: 'subscribe' }])
    current().receive({ resource: 'messages', topic, type: 'invalidate' })
    await flush()
    expect(keys()).toEqual([['initiatives', 'acme', 'LEADS']])
    first()
    expect(current().sent).toHaveLength(1)
    second()
    expect(current().sent[1]).toEqual({ topic, type: 'unsubscribe' })
  })

  it('refetches and sends its presence again when subscribed', async () => {
    const leave = subscribe(topic)
    setPresence(topic, { typing: true })
    current().sent.length = 0
    current().receive({ topic, type: 'subscribed' })
    await flush()
    expect(keys()).toEqual([
      ['initiatives', 'acme', 'LEADS'],
      ['tickets', 'acme'],
      ['ticket', 'acme'],
    ])
    expect(current().sent).toEqual([
      { state: { typing: true }, topic, type: 'presence' },
    ])
    leave()
  })

  it('does not take a read from before the event', async () => {
    let answer = (_: string) => {}
    const queryFn = vi
      .fn(() => Promise.resolve('after'))
      .mockImplementationOnce(() => new Promise((r) => (answer = r)))
    const queryKey = ['initiatives', 'acme', 'LEADS', 'proposals']
    const observer = new QueryObserver(queryClient, { queryFn, queryKey })
    const unwatch = observer.subscribe(() => {})
    const leave = subscribe(topic)
    current().receive({ resource: 'proposals', topic, type: 'invalidate' })
    await flush()
    answer('before')
    await flush()
    expect(queryClient.getQueryData(queryKey)).toBe('after')
    unwatch()
    leave()
  })

  it('polls while the socket is down, and connects again', async () => {
    const leave = subscribe(topic)
    current().receive({ type: 'ping' })
    current().onclose?.({ code: 1013 })
    vi.advanceTimersByTime(PAUSED_AFTER_MS)
    expect(useRealtimeStore.getState().paused).toBe(true)
    expect(FakeSocket.all.length).toBeGreaterThan(1)
    await vi.advanceTimersByTimeAsync(FALLBACK_MS)
    expect(keys()).toContainEqual(['initiatives', 'acme', 'LEADS'])
    current().onopen?.()
    current().receive({ type: 'ping' })
    expect(useRealtimeStore.getState().paused).toBe(true)
    current().receive({ topic, type: 'subscribed' })
    expect(useRealtimeStore.getState().paused).toBe(false)
    leave()
  })

  it('takes a silent socket as closed', () => {
    vi.advanceTimersByTime(SILENT_MS + 2000)
    expect(FakeSocket.all).toHaveLength(2)
  })

  it('refreshes the token when it expired', async () => {
    current().onclose?.({ code: 4401 })
    expect(refreshToken).toHaveBeenCalled()
    await vi.advanceTimersByTimeAsync(2000)
    expect(FakeSocket.all).toHaveLength(2)
  })
})
