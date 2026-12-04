import { describe, expect, it } from 'vitest'

import {
  attemptActions,
  capabilities,
  hasFollowup,
  isRunLive,
  lastAttempts,
  noticeText,
  resultText,
  targetLabel,
} from '../runs'
import type { ProjectRun, SwarmRun } from '../types'

describe('swarm run helpers', () => {
  it('shows the last notice, else the outcome and its reason', () => {
    const row = { last_notice: null, outcome: null, outcome_reason: null }
    expect(noticeText(row)).toBeNull()
    expect(noticeText({ ...row, outcome: 'done_acted' })).toBe('done_acted')
    expect(
      noticeText({
        ...row,
        outcome: 'failed_external',
        outcome_reason: 'selection_failed',
      }),
    ).toBe('failed_external: selection_failed')
    expect(
      noticeText({
        last_notice: 'FileNotFoundError: workflow/Analyze this project',
        outcome: 'failed_external',
        outcome_reason: 'selection_failed',
      }),
    ).toBe('FileNotFoundError: workflow/Analyze this project')
  })

  it('keeps a failed run live while a project run runs', () => {
    const run = { counts: { active: 1 }, state: 'failed' } as SwarmRun
    expect(isRunLive(run)).toBe(true)
    expect(isRunLive({ ...run, counts: { pending: 2 } })).toBe(true)
    expect(isRunLive({ ...run, counts: { failed: 1 } })).toBe(false)
    expect(isRunLive({ ...run, state: 'cancelled' })).toBe(false)
    expect(isRunLive({ ...run, counts: {}, state: 'running' })).toBe(true)
  })

  it('names each target', () => {
    expect(targetLabel({ all_projects: true })).toBe('All projects')
    expect(targetLabel({ project_type: 'api' })).toBe('Type: api')
    expect(targetLabel({ project_ids: ['a', 'b', 'c'] })).toBe('3 projects')
    expect(targetLabel({ project_ids: ['a'] })).toBe('1 project')
    expect(targetLabel({ repository_url: 'https://github.com/o/r' })).toBe(
      'https://github.com/o/r',
    )
  })

  it('lists what a definition can do', () => {
    expect(
      capabilities(
        {
          actions: [
            { type: 'shell' },
            { type: 'claude' },
            { type: 'claude' },
            { type: 'jira' },
            {},
          ],
        },
        true,
      ),
    ).toEqual([
      'Runs shell commands',
      'Runs Python callables',
      'Runs 2 Claude prompts',
      'Pushes to the default branch with no review',
      'Creates Jira tickets',
    ])
    // No clone: no push and no pull request.
    expect(
      capabilities(
        { actions: [{ type: 'imbi' }], git: { clone: false } },
        false,
      ),
    ).toEqual(['Writes to the Imbi API'])
  })

  it('keeps the last attempt of each project', () => {
    const row = (project_id: string, attempt: number) =>
      ({ attempt, id: `${project_id}${attempt}`, project_id }) as ProjectRun
    expect(
      lastAttempts([row('a', 1), row('a', 2), row('b', 1)]).map((r) => r.id),
    ).toEqual(['a2', 'b1'])
  })

  it('offers resume and followup re-run', () => {
    const now = Date.parse('2026-12-01T00:00:00Z')
    const kept = {
      expires_at: '2026-12-02T00:00:00Z',
    } as ProjectRun['workspace']
    const failed = { result: null, state: 'failed', workspace: kept }
    const pr = {
      result: { pull_request_number: 1, pull_request_url: 'https://x/pull/1' },
      state: 'succeeded',
      workspace: null,
    }
    const run = (row: object, extra: object = {}) =>
      attemptActions(
        row as ProjectRun,
        { hasFollowup: true, isLast: true, runState: 'finished', ...extra },
        now,
      )
    expect(run(failed)).toEqual({ rerunFollowup: false, resume: true })
    expect(run(pr)).toEqual({ rerunFollowup: true, resume: false })
    expect(run(pr, { hasFollowup: false }).rerunFollowup).toBe(false)
    expect(run({ ...pr, state: 'active' }).rerunFollowup).toBe(false)
    expect(run(failed, { isLast: false }).resume).toBe(false)
    expect(run(failed, { runState: 'cancelled' }).resume).toBe(false)
    expect(
      run({ ...failed, workspace: { expires_at: '2026-11-30T00:00:00Z' } })
        .resume,
    ).toBe(false)
    expect(hasFollowup({ actions: [{ stage: 'followup' }] })).toBe(true)
    expect(hasFollowup({ actions: [{}] })).toBe(false)
  })

  it('describes a result', () => {
    expect(resultText({ pull_request_url: 'https://x' }, false)).toBe(
      'Pull request opened',
    )
    expect(resultText({ pushed_commit: 'abcdef123' }, false)).toBe(
      'Pushed abcdef1 to the default branch',
    )
    expect(resultText({ diff_stat: '3 files, +12 -40' }, true)).toBe(
      'Would change: 3 files, +12 -40',
    )
    expect(resultText({ no_change: true }, false)).toBe('No change')
    expect(resultText(null, false)).toBeNull()
  })
})
