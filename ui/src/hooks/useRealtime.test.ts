import { act, renderHook } from '@testing-library/react'
import { describe, expect, it } from 'vitest'

import { usePresence } from '@/hooks/useRealtime'
import { useRealtimeStore } from '@/lib/realtime'

const topic = 'initiative:acme:LEADS'
const member = (user: string, typing: boolean, changed_at: string) => ({
  changed_at,
  state: { typing },
  user,
})

describe('usePresence', () => {
  it('lists each other person once, with the state that has content', () => {
    const { result } = renderHook(() => usePresence(topic, { typing: false }))
    act(() =>
      useRealtimeStore.setState({
        presence: {
          [topic]: [
            member('a@x.io', true, '2026-12-31T10:00:00Z'),
            member('a@x.io', false, '2026-12-31T11:00:00Z'),
            member('b@x.io', false, '2026-12-31T10:00:00Z'),
          ],
        },
      }),
    )
    expect(result.current.map((m) => [m.user, m.state.typing])).toEqual([
      ['a@x.io', true],
      ['b@x.io', false],
    ])
  })
})
