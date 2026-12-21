import { describe, expect, it } from 'vitest'

import { parseAvailability } from '@/lib/availability'

describe('parseAvailability', () => {
  it('keeps a stored value', () => {
    const stored = {
      days: [1, 3],
      end: '16:00:00',
      start: '08:00:00',
      time_off: [{ end: '2026-12-26', start: '2026-12-24' }],
      timezone: 'Europe/Berlin',
    }
    expect(parseAvailability(stored)).toEqual(stored)
  })

  it('gives the defaults for missing or bad fields', () => {
    const parsed = parseAvailability({ days: [0, 2, 8], time_off: [{}] })
    expect(parsed.days).toEqual([2])
    expect(parsed.time_off).toEqual([])
    expect(parseAvailability(null).days).toEqual([1, 2, 3, 4, 5])
    expect(parseAvailability(undefined).start).toBe('09:00')
  })
})
