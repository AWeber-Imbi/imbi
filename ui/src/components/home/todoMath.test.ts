import { describe, expect, it } from 'vitest'

import type { TicketListItem, TicketTodoItem } from '@/types'

import {
  defaultSlot,
  formatWait,
  handedOff,
  logWidth,
  overLabel,
  promoteStep,
  targetsLine,
} from './todoMath'

const todo = (over: Partial<TicketTodoItem>): TicketTodoItem => ({
  assignee_kind: 'person',
  dependents: 0,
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

describe('targetsLine', () => {
  it('writes hours and days', () => {
    expect(
      targetsLine({ answer: 4, go_no_go: 168, review: 24, ship: 24 }),
    ).toBe('answer 4 hours · review 1 day · ship 1 day · go / no-go 7 days')
  })
})

describe('promoteStep', () => {
  const env = (slug: string, tag: null | string) => ({
    deployed_at: '2026-12-01T00:00:00Z',
    name: slug[0].toUpperCase() + slug.slice(1),
    slug,
    tag,
  })

  it('promotes the first release to the first environment behind it', () => {
    expect(
      promoteStep([
        env('testing', '2.4.1'),
        env('staging', '2.3.0'),
        env('production', '2.3.0'),
      ]),
    ).toEqual({
      from: 'testing',
      tag: '2.4.1',
      to: 'staging',
      toName: 'Staging',
    })
  })

  it('has nothing to promote when every environment runs it', () => {
    expect(promoteStep([env('testing', '1'), env('production', '1')])).toBe(
      null,
    )
    expect(promoteStep([])).toBe(null)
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

  it('groups my open tickets that others have, and skips the rest', () => {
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
        t({ assignee: 'me@x.com', short_id: 'T-5' }),
        t({ assignee: 'pat@x.com', short_id: 'T-6', status: 'closed' }),
        t({ assignee: 'pat@x.com', owner: 'pat@x.com', short_id: 'T-7' }),
        t({ assignee_kind: 'agent', short_id: 'T-8', status: 'queued' }),
      ],
      'me@x.com',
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
