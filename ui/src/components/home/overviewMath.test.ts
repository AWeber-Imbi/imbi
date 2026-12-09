import { describe, expect, it } from 'vitest'

import {
  buildSummary,
  healthChanges,
  linePath,
  previousMonth,
} from './overviewMath'

describe('buildSummary', () => {
  it('writes one sentence per figure', () => {
    expect(
      buildSummary({
        health: {
          fell: { points: -21.2, team: 'PSE' },
          month: 'November',
          rose: { points: 21.3, team: 'DBA' },
        },
        releases: { top: { name: 'Staging', total: 52 }, total: 189 },
        running: 7,
        runs: 7479,
        unshipped: { oldestDays: 40, total: 147 },
        waiting: 5,
      }),
    ).toBe(
      'Agents ran 7,479 tickets in 30 days. 7 agents are running and 5 ' +
        'tickets wait on people. 147 merged agent PRs are not in ' +
        'production, the oldest for 40 days. Staging took 52 of the ' +
        "week's 189 releases. Stack health fell 21 points for PSE in " +
        'November and rose 21 for DBA.',
    )
  })

  it('leaves out the figures the user cannot read', () => {
    expect(buildSummary({ runs: 1 })).toBe('Agents ran 1 ticket in 30 days.')
    expect(buildSummary({})).toBe('')
  })

  it('handles zero and singular counts', () => {
    expect(
      buildSummary({
        health: { month: 'May', rose: { points: 1, team: 'QA' } },
        releases: { total: 0 },
        running: 1,
        unshipped: { oldestDays: null, total: 0 },
        waiting: 1,
      }),
    ).toBe(
      '1 agent is running and 1 ticket waits on people. Every merged ' +
        'agent PR is in production. Nothing was released this week. ' +
        'Stack health rose 1 point for QA in May.',
    )
  })
})

describe('healthChanges', () => {
  const row = (name: string, prev: number, cur: number) => ({
    count: 1,
    cur,
    key: name,
    last: null,
    name,
    now: cur,
    prev,
  })

  it('ignores changes that round to 0 points', () => {
    expect(healthChanges([row('A', 50, 49.7), row('B', 50, 50.3)])).toEqual({})
    expect(healthChanges([row('A', 50, 48), row('B', 50, 52)])).toEqual({
      fell: { points: -2, team: 'A' },
      rose: { points: 2, team: 'B' },
    })
  })
})

describe('linePath', () => {
  it('scales to the largest value and ends at the last point', () => {
    expect(linePath([0, 10], 104, 22)).toEqual({
      cx: 102,
      cy: 2,
      d: 'M2 20 L102 2',
    })
  })

  it('draws a flat line for all zeros', () => {
    expect(linePath([0, 0], 104, 22).d).toBe('M2 20 L102 20')
  })
})

describe('previousMonth', () => {
  it('wraps January to December of the year before', () => {
    expect(previousMonth(new Date(2027, 0, 15))).toEqual({
      month: 12,
      year: 2026,
    })
  })
})
