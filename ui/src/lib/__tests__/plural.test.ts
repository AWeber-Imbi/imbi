import { describe, expect, it } from 'vitest'

import { plural } from '@/lib/plural'

const TICKETS = { one: '# ticket', other: '# tickets' }

describe('plural', () => {
  it('uses one for 1', () => {
    expect(plural(1, TICKETS)).toBe('1 ticket')
  })

  it('uses other for anything else', () => {
    expect(plural(0, TICKETS)).toBe('0 tickets')
    expect(plural(2, TICKETS)).toBe('2 tickets')
  })

  it('uses zero for 0 when given', () => {
    expect(plural(0, { ...TICKETS, zero: 'No tickets' })).toBe('No tickets')
  })

  it('falls back to other without one', () => {
    expect(plural(1, { other: '# sheep' })).toBe('1 sheep')
  })

  it('formats the count with thousands separators', () => {
    expect(plural(32873, TICKETS)).toBe('32,873 tickets')
  })

  it('replaces only the first #', () => {
    expect(plural(3, { other: '# items in #general' })).toBe(
      '3 items in #general',
    )
  })

  it('leaves a pattern without # as is', () => {
    expect(plural(5, { one: 'view', other: 'views' })).toBe('views')
  })

  it('does not treat $ in a pattern as a replacement token', () => {
    expect(plural(2, { other: '# $& costs' })).toBe('2 $& costs')
  })
})
