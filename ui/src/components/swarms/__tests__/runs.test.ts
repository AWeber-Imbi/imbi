import { describe, expect, it } from 'vitest'

import {
  capabilities,
  lastAttempts,
  resultText,
  retryable,
  targetLabel,
} from '../runs'
import type { ProjectRun } from '../types'

describe('swarm run helpers', () => {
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
      capabilities({
        actions: [
          { type: 'shell' },
          { type: 'claude' },
          { type: 'claude' },
          { type: 'jira' },
          {},
        ],
        github: { create_pull_request: false },
      }),
    ).toEqual([
      'Runs shell commands',
      'Runs Python callables',
      'Runs 2 Claude prompts',
      'Pushes to the default branch with no review',
      'Creates Jira tickets',
    ])
    // No clone: no push and no pull request.
    expect(
      capabilities({ actions: [{ type: 'imbi' }], git: { clone: false } }),
    ).toEqual(['Writes to the Imbi API'])
  })

  it('keeps the last attempt of each project', () => {
    const row = (project_id: string, attempt: number) =>
      ({ attempt, id: `${project_id}${attempt}`, project_id }) as ProjectRun
    expect(
      lastAttempts([row('a', 1), row('a', 2), row('b', 1)]).map((r) => r.id),
    ).toEqual(['a2', 'b1'])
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

  it('counts the project runs that a retry starts', () => {
    expect(retryable({ failed: 9, interrupted: 1, succeeded: 3 })).toBe(10)
  })
})
