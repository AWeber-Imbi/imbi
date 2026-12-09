import { describe, expect, it } from 'vitest'

import { openTickets, trendsByTeam } from '../teamData'

describe('trendsByTeam', () => {
  it('gives the change from the first to the last point', () => {
    const trends = trendsByTeam([
      { key: 'platform', points: [{ score: 80.4 }, { score: 83.6 }] },
      { key: 'data', points: [{ score: 90 }, { score: 88 }, { score: 86 }] },
      { key: 'qa', points: [{ score: 70 }] },
    ])
    expect(trends.get('platform')).toBe(3)
    expect(trends.get('data')).toBe(-4)
    expect(trends.has('qa')).toBe(false)
  })
})

describe('openTickets', () => {
  it('counts every group but closed', () => {
    expect(
      openTickets({ closed: 9, input: 1, paused: 2, queued: 3, running: 4 }),
    ).toBe(10)
  })
})
