import { describe, expect, it } from 'vitest'

import { ApiError } from '@/api/client'
import type { TicketListItem, TicketTodoItem } from '@/types'

import {
  defaultSlot,
  formatWait,
  formatWaitLong,
  handedOff,
  handoffBy,
  handoffLine,
  logWidth,
  nudgeMessage,
  overLabel,
  promoteLabel,
  promoteStep,
  targetsLine,
  todoLine,
  urgentLabel,
} from './todoMath'

const todo = (over: Partial<TicketTodoItem>): TicketTodoItem => ({
  assignee_kind: 'person',
  dependents: 0,
  owner: 'me@x.com',
  priority: 'normal',
  projects: [],
  pull_requests: [],
  short_id: 'T-1',
  since: '2026-12-01T00:00:00Z',
  stage: 'review',
  status: 'needs_review',
  target_hours: 24,
  title: 't',
  track: [],
  waited_hours: 2,
  ...over,
})

describe('overLabel', () => {
  it('says urgent first, then the multiple of the target', () => {
    expect(overLabel(todo({ priority: 'urgent', waited_hours: 999 }))).toBe(
      'urgent',
    )
    expect(overLabel(todo({ waited_hours: 960 }))).toBe('40× its target')
    expect(overLabel(todo({ waited_hours: 2 }))).toBe('within target')
    expect(overLabel(todo({ stage: 'held', target_hours: null }))).toBe('')
  })
})

describe('formatWait and logWidth', () => {
  it('formats minutes, hours and days', () => {
    expect(formatWait(0.5)).toBe('30m')
    expect(formatWait(17)).toBe('17h')
    expect(formatWait(2136)).toBe('89d')
  })

  it('grows the bar on a log scale up to 64px', () => {
    expect(logWidth(0)).toBe(0)
    expect(logWidth(2400)).toBe(64)
    expect(logWidth(99999)).toBe(64)
    expect(logWidth(2)).toBeLessThan(logWidth(24))
  })
})

describe('formatWaitLong', () => {
  it.each([
    [0, '1 minute'],
    [0.5, '30 minutes'],
    [0.995, '1 hour'],
    [1.4, '1 hour'],
    [24, '24 hours'],
    [47.4, '47 hours'],
    [47.6, '2 days'],
    [168, '7 days'],
  ])('writes %d hours as %s', (hours, words) => {
    expect(formatWaitLong(hours)).toBe(words)
  })
})

describe('urgentLabel', () => {
  it('counts the waiting tickets only on an urgent ticket', () => {
    expect(urgentLabel(todo({ priority: 'urgent' }))).toBe('Urgent')
    expect(urgentLabel(todo({ dependents: 2, priority: 'urgent' }))).toBe(
      'Urgent, and 2 waiting on it',
    )
    expect(urgentLabel(todo({ dependents: 2 }))).toBe('')
  })
})

describe('targetsLine', () => {
  it('writes hours and days', () => {
    expect(
      targetsLine({
        answer: 4,
        by_level: { high: 0.5, low: 2, medium: 1 },
        go_no_go: 168,
        review: 24,
        ship: 24,
      }),
    ).toBe(
      'answer / decide 4 hours · review 1 day · ship 1 day · go / no-go 7 days · high level ×0.5 · low level ×2',
    )
  })
})

describe('promoteStep', () => {
  const env = (slug: string, has_change: boolean) => ({
    deployed_at: '2026-12-01T00:00:00Z',
    has_change,
    name: slug[0].toUpperCase() + slug.slice(1),
    slug,
  })
  const pr = (merged_at: string, release_version: null | string) => ({
    merged_at,
    release_version,
    state: 'merged' as const,
    unshipped: true,
    url: 'https://github.com/o/r/pull/1',
  })

  it('promotes the release of the latest merge to the first env without it', () => {
    const step = promoteStep(
      todo({
        pull_requests: [
          pr('2026-12-01T00:00:00Z', 'v1.2.0'),
          pr('2026-12-03T00:00:00Z', 'v1.3.0'),
        ],
        track: [
          env('testing', true),
          env('staging', false),
          env('production', false),
        ],
      }),
    )
    expect(step).toEqual({ tag: 'v1.3.0', to: 'staging', toName: 'Staging' })
    expect(promoteLabel(step!)).toBe('Promote v1.3.0 to staging')
  })

  it('waits for a release when the latest merge has none', () => {
    const step = promoteStep(
      todo({
        pull_requests: [
          pr('2026-12-01T00:00:00Z', 'v1.2.0'),
          pr('2026-12-03T00:00:00Z', null),
        ],
        track: [env('testing', false)],
      }),
    )
    expect(promoteLabel(step!)).toBe('Waiting for a release')
  })

  it('has nothing to promote when every environment has the change', () => {
    expect(promoteStep(todo({ track: [env('production', true)] }))).toBe(null)
    expect(promoteStep(todo({}))).toBe(null)
  })
})

describe('handedOff', () => {
  const t = (over: Partial<TicketListItem>) =>
    ({
      assignee: null,
      assignee_kind: 'person',
      owner: 'me@x.com',
      short_id: 'T-1',
      status: 'open',
      ...over,
    }) as TicketListItem

  it('groups the handed-off tickets, and skips the ones in To do', () => {
    const rows = handedOff(
      [
        t({ assignee: 'pat@x.com', short_id: 'T-2', status: 'open' }),
        t({ assignee_kind: 'agent', short_id: 'T-3', status: 'running' }),
        t({
          assignee: 'pat@x.com',
          return_step: 'verify',
          short_id: 'T-4',
          status: 'in_progress',
        }),
        t({ assignee_kind: 'agent', short_id: 'T-8', status: 'queued' }),
      ],
      new Set(['T-8']),
    )
    expect(rows.map((r) => [r.group, r.ticket.short_id])).toEqual([
      ['In flight', 'T-3'],
      ['Coming back', 'T-4'],
      ['Waiting', 'T-2'],
    ])
  })
})

describe('defaultSlot', () => {
  const b = (...p: string[]) => p.map((priority) => ({ priority }))

  it('goes after the last ticket of the same or higher priority', () => {
    expect(defaultSlot(b('urgent', 'high', 'normal', 'low'), 'normal')).toBe(3)
    expect(defaultSlot(b('high', 'low', 'normal'), 'normal')).toBe(3)
    expect(defaultSlot(b('low'), 'urgent')).toBe(0)
    expect(defaultSlot([], 'low')).toBe(0)
  })
})

describe('nudgeMessage', () => {
  const tooMany = (headers?: Headers) =>
    new ApiError(429, 'Too Many Requests', undefined, headers)

  it('uses Retry-After, and falls back without it', () => {
    expect(nudgeMessage(tooMany(new Headers({ 'Retry-After': '7200' })))).toBe(
      'Nudged; you can nudge again in 2 h',
    )
    expect(nudgeMessage(tooMany(new Headers()))).toBe('Nudged recently')
  })
})

describe('handoff', () => {
  const by = (by: string, by_kind: string) =>
    todo({ handoff: { at: null, by, by_kind, note: null } })

  it('names who handed the ticket over', () => {
    const names = new Map([['jenn@x.com', 'Jenn F']])
    expect(handoffBy(by('jenn@x.com', 'human'), 'me@x.com', names)).toBe(
      'Jenn F',
    )
    expect(handoffBy(by('tom@x.com', 'human'), 'me@x.com')).toBe('tom')
    expect(handoffBy(by('Me@x.com', 'human'), 'me@x.com')).toBe('you')
    expect(handoffBy(by('imbi-workflows', 'system'), 'me@x.com')).toBe('Imbi')
    expect(handoffBy(by('pr-review', 'agent'), 'me@x.com')).toBe('pr-review')
    expect(handoffBy(todo({}), 'me@x.com')).toBeNull()
  })

  it('dates the from line', () => {
    const t = todo({
      handoff: {
        at: new Date(2026, 11, 14, 12).toISOString(),
        by: 'jenn@x.com',
        by_kind: 'human',
      },
    })
    expect(handoffLine(t, 'me@x.com')).toBe('from jenn · Dec 14')
    expect(handoffLine(todo({}), 'me@x.com')).toBeNull()
  })

  it('uses the note as the line, else the stage text', () => {
    const note = 'It needs review, merge and a www release.'
    expect(
      todoLine(
        todo({
          handoff: { at: null, by: 'jenn@x.com', by_kind: 'human', note },
        }),
      ),
    ).toBe(note)
    expect(
      todoLine(
        todo({
          handoff: { at: null, by: 'jenn@x.com', by_kind: 'human', note: ' ' },
        }),
      ),
    ).toBe('The work is back with you. Review the result.')
  })
})
