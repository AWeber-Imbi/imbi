import { act, fireEvent, render } from '@testing-library/react'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

import * as endpoints from '@/api/endpoints'

import { DeviceCodePollingDialog } from '../DeviceCodePollingDialog'

type Poll = { resolve: (v: { status: string }) => void; state: string }

const polling = {
  expires_in: 600,
  interval: 5,
  user_code: 'ABCD',
  verification_uri: 'https://example.invalid/device',
  verification_uri_complete: null,
}

describe('DeviceCodePollingDialog (UI-3)', () => {
  let polls: Poll[]
  const onComplete = vi.fn()
  const props = (over: Record<string, unknown> = {}) => ({
    onComplete,
    onDismiss: vi.fn(),
    open: true,
    pluginLabel: 'AWS',
    pluginSlug: 'aws',
    pokeNonce: 0,
    polling,
    state: 's1',
    ...over,
  })

  beforeEach(() => {
    vi.useFakeTimers()
    polls = []
    onComplete.mockReset()
    vi.spyOn(endpoints, 'pollMyIdentity').mockImplementation(
      (_slug, state) =>
        new Promise((resolve) => {
          polls.push({ resolve: resolve as Poll['resolve'], state })
        }) as never,
    )
  })

  afterEach(() => {
    vi.useRealTimers()
    vi.restoreAllMocks()
  })

  it('does not start a 2nd poll while one is in flight', () => {
    const { rerender } = render(<DeviceCodePollingDialog {...props()} />)
    expect(polls).toHaveLength(1)
    // The popup closes: a nonce bump and a window focus, both at once.
    rerender(<DeviceCodePollingDialog {...props({ pokeNonce: 1 })} />)
    fireEvent.focus(window)
    expect(polls).toHaveLength(1)
  })

  it('ignores a poll result from a dismissed session', async () => {
    const { rerender } = render(<DeviceCodePollingDialog {...props()} />)
    rerender(<DeviceCodePollingDialog {...props({ open: false })} />)
    // Session 2 starts with a new descriptor and state.
    rerender(
      <DeviceCodePollingDialog
        {...props({ polling: { ...polling }, state: 's2' })}
      />,
    )
    const stale = polls.find((p) => p.state === 's1')!
    await act(async () => stale.resolve({ status: 'complete' }))
    await act(async () => vi.advanceTimersByTime(1000))
    expect(onComplete).not.toHaveBeenCalled()
  })

  it('calls onComplete once when 2 polls complete', async () => {
    const { rerender } = render(<DeviceCodePollingDialog {...props()} />)
    rerender(<DeviceCodePollingDialog {...props({ pokeNonce: 1 })} />)
    await act(async () => {
      for (const p of polls) p.resolve({ status: 'complete' })
    })
    // A poke after success must not poll again.
    rerender(<DeviceCodePollingDialog {...props({ pokeNonce: 2 })} />)
    await act(async () => {
      for (const p of polls) p.resolve({ status: 'complete' })
    })
    await act(async () => vi.advanceTimersByTime(1000))
    expect(onComplete).toHaveBeenCalledTimes(1)
  })
})
