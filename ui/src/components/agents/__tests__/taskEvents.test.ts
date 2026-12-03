import { describe, expect, it } from 'vitest'

import {
  agentVersions,
  checksFrom,
  formatElapsed,
  groupTasks,
  phaseTimeline,
  requestsFrom,
} from '../taskEvents'
import { event, task } from './taskFixtures'

describe('groupTasks', () => {
  it('groups waiting tasks, paused too, oldest block first (O2)', () => {
    const groups = groupTasks([
      task({ short_id: 'T-6', status: 'queued' }),
      task({
        blocked_since: '2026-10-08T12:05:00Z',
        short_id: 'T-5',
        status: 'blocked',
      }),
      task({ short_id: 'T-4', status: 'paused' }),
      task({
        blocked_since: '2026-10-08T11:30:00Z',
        short_id: 'T-7',
        status: 'paused',
      }),
      task({
        blocked_since: '2026-10-08T11:00:00Z',
        short_id: 'T-3',
        status: 'blocked',
      }),
      task({ short_id: 'T-2', status: 'running' }),
      task({
        closed_at: '2026-10-08T10:00:00Z',
        short_id: 'T-1',
        status: 'closed',
      }),
      task({
        closed_at: '2026-10-08T13:00:00Z',
        short_id: 'T-0',
        status: 'closed',
      }),
    ])
    expect(
      groups.map((g) => [g.label, g.tasks.map((t) => t.short_id)]),
    ).toEqual([
      ['Human input required', ['T-3', 'T-7', 'T-5']],
      ['Running', ['T-2']],
      ['Paused', ['T-4']],
      ['Queued', ['T-6']],
      ['Recently closed', ['T-0', 'T-1']],
    ])
  })

  it('groups the statuses of a later release (ADR 0028)', () => {
    const groups = groupTasks([
      task({ short_id: 'T-3', status: 'held' }),
      task({ short_id: 'T-2', status: 'open' }),
      task({ short_id: 'T-1', status: 'in_progress' }),
    ])
    expect(groups.map((g) => [g.id, g.tasks.map((t) => t.short_id)])).toEqual([
      ['running', ['T-1']],
      ['queued', ['T-3', 'T-2']],
    ])
  })

  it('leaves out empty groups', () => {
    expect(groupTasks([task()]).map((g) => g.id)).toEqual(['queued'])
  })
})

describe('requestsFrom', () => {
  const opened = (seq: number, id: string, extra = {}) =>
    event(seq, 'request.opened', {
      kind: 'feedback',
      options: ['yes', 'no'],
      request_id: id,
      title: `Ask ${id}`,
      ...extra,
    })

  it('folds opened, resolved, and expired requests', () => {
    const requests = requestsFrom(
      [
        opened(1, 'a'),
        opened(2, 'b'),
        opened(3, 'c', { expires_at: '2026-10-08T12:00:30Z' }),
        event(
          4,
          'request.resolved',
          {
            answer: 'yes',
            request_id: 'a',
            resolved_by: 'pat@example.com',
            status: 'answered',
          },
          { actor_kind: 'human' },
        ),
      ],
      Date.parse('2026-10-08T12:01:00Z'),
    )
    expect(
      requests.map((r) => [r.id, r.status, r.resolved_by, r.answer]),
    ).toEqual([
      ['a', 'answered', 'pat@example.com', 'yes'],
      ['b', 'open', null, null],
      ['c', 'expired', null, null],
    ])
    expect(requests[1].options).toEqual(['yes', 'no'])
  })

  it('folds a withdrawn request', () => {
    const requests = requestsFrom(
      [opened(1, 'a'), event(2, 'request.withdrawn', { request_id: 'a' })],
      Date.parse('2026-10-08T12:01:00Z'),
    )
    expect(requests.map((r) => r.status)).toEqual(['withdrawn'])
  })
})

describe('phaseTimeline', () => {
  it('gives the time in each phase, the last up to the end', () => {
    const spans = phaseTimeline(
      [
        event(1, 'phase.changed', { phase: 'investigate' }),
        event(10, 'phase.changed', { phase: 'fix' }),
      ],
      Date.parse('2026-10-08T12:01:10Z'),
    )
    expect(spans.map((s) => [s.phase, formatElapsed(s.ms)])).toEqual([
      ['investigate', '9s'],
      ['fix', '1m'],
    ])
  })
})

describe('formatElapsed', () => {
  it('shows the two largest units', () => {
    expect(formatElapsed(552_000)).toBe('9m 12s')
    expect(formatElapsed(7_440_000)).toBe('2h 4m')
    expect(formatElapsed(266_400_000)).toBe('3d 2h')
    expect(formatElapsed(0)).toBe('0s')
  })
})

describe('checksFrom', () => {
  it('keeps the latest report of each check, in first-report order', () => {
    const checks = checksFrom([
      event(1, 'check.reported', { name: 'tests', verdict: 'fail' }),
      event(2, 'turn', { body: 'Fixing.' }),
      event(3, 'check.reported', { name: 'p95', verdict: 'pass' }),
      event(4, 'check.reported', { name: 'tests', verdict: 'pass' }),
    ])
    expect(checks.map((e) => [e.payload.name, e.seq])).toEqual([
      ['tests', 4],
      ['p95', 3],
    ])
  })
})

describe('agentVersions', () => {
  const ON_PERSON = { agent_id: null, agent_version: null }

  it('reads the version of the task while its agent holds it', () => {
    const versionOf = agentVersions([], task())
    expect(versionOf(event(2, 'turn', { body: 'fixed' }))).toBe(3)
    expect(
      versionOf(event(3, 'turn', { body: 'x' }, { actor_id: 'agt-2' })),
    ).toBeNull()
  })

  it('reads the version of a hand-off to a person', () => {
    const handOff = event(5, 'handed_off', {
      from: { agent_id: 'agt-1', agent_version: 28, kind: 'agent' },
      to: { assignee: 'dev@example.com', kind: 'person' },
    })
    const versionOf = agentVersions([handOff], ON_PERSON)
    expect(versionOf(event(4, 'turn', { body: 'fixed' }))).toBe(28)
    expect(versionOf(event(6, 'turn', { body: 'late' }))).toBeNull()
  })

  it('reads each agent of a hand-off from agent to agent', () => {
    const handOff = event(5, 'handed_off', {
      from: { agent_id: 'agt-1', agent_version: 2, kind: 'agent' },
      to: { agent_id: 'agt-2', agent_version: 9, kind: 'agent' },
    })
    const versionOf = agentVersions([handOff], {
      agent_id: 'agt-2',
      agent_version: 9,
    })
    expect(versionOf(event(4, 'turn', { body: 'a' }))).toBe(2)
    expect(
      versionOf(event(6, 'turn', { body: 'b' }, { actor_id: 'agt-2' })),
    ).toBe(9)
  })

  it('reads the version a reopen changed from, and skips one that did not', () => {
    const versionOf = agentVersions(
      [
        event(5, 'reopened', { reason: 'more' }),
        event(8, 'reopened', {
          assignee: {
            from: { agent_id: 'agt-1', agent_version: 4, kind: 'agent' },
            to: { assignee: 'dev@example.com', kind: 'person' },
          },
        }),
      ],
      ON_PERSON,
    )
    expect(versionOf(event(4, 'turn', { body: 'a' }))).toBe(4)
    expect(versionOf(event(7, 'turn', { body: 'b' }))).toBe(4)
  })
})
