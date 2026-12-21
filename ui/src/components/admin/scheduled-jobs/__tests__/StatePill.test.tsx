import { describe, expect, it } from 'vitest'

import { render, screen } from '@/test/utils'
import type { ScheduledRun } from '@/types/scheduler'

import { RecentRuns } from '../StatePill'

function run(run_id: string, state: ScheduledRun['state']): ScheduledRun {
  return {
    attempt: 1,
    duration_ms: 10,
    error_message: '',
    error_type: '',
    finished_at: null,
    fired_at: '2026-12-21T00:00:00Z',
    http_status: 200,
    response_excerpt: '',
    run_id,
    state,
    task_slug: 'nightly',
  }
}

describe('RecentRuns', () => {
  it('gives each run dot a status icon for color vision modes', () => {
    render(<RecentRuns runs={[run('a', 'failed'), run('b', 'succeeded')]} />)
    for (const label of ['Failed', 'Succeeded']) {
      const marker = screen.getByTitle(label)
      expect(marker.querySelector('.status-dot')).toBeInTheDocument()
      expect(marker.querySelector('svg.status-icon')).toBeInTheDocument()
    }
  })
})
