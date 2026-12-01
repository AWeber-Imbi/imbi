import { afterEach, describe, expect, it, vi } from 'vitest'

import { apiClient } from '../client'
import {
  getMonthlyImprovement,
  getScoreHistoryByTeam,
  getScoreHistoryFeed,
  getScoreRollup,
} from '../endpoints'

describe('organization score reports', () => {
  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('put the organization in the path, not the query', async () => {
    const get = vi.spyOn(apiClient, 'get').mockResolvedValue([])
    await getScoreRollup('a b', 'team')
    await getScoreHistoryFeed({ limit: 5, org: 'a b' })
    await getScoreHistoryByTeam({ granularity: 'day', org: 'a b' })
    await getMonthlyImprovement({ month: 4, org: 'a b', year: 2026 })
    expect(get.mock.calls.map(([path, query]) => [path, query])).toEqual([
      ['/organizations/a%20b/scores/rollup', { dimension: 'team' }],
      ['/organizations/a%20b/scores/history-feed', { limit: 5 }],
      ['/organizations/a%20b/scores/history-by-team', { granularity: 'day' }],
      [
        '/organizations/a%20b/scores/monthly-improvement',
        { dimension: 'team', month: 4, year: 2026 },
      ],
    ])
  })
})
