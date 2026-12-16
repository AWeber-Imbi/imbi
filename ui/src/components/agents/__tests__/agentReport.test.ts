import { describe, expect, it } from 'vitest'

import { agentReport } from '../agentReport'
import { event } from './taskFixtures'

const text = (seq: number, body: string, kind?: string) =>
  event(seq, 'turn', kind ? { body, kind } : { body })
const outcome = (seq: number, summary?: string, extra = {}) =>
  event(seq, 'tool.called', {
    arguments: { outcome: 'done_acted', reason: 'fixed', summary },
    is_error: false,
    tool: 'mcp__imbi__report_outcome',
    ...extra,
  })
const opened = (seq: number) => event(seq, 'session.opened')
const closed = (seq: number) =>
  event(seq, 'session.closed', {}, { actor_kind: 'system' })
const body = (...events: ReturnType<typeof event>[]) =>
  agentReport(events)?.body

describe('agentReport', () => {
  it('falls back to the last text turn of the agent', () => {
    expect(
      agentReport([
        opened(1),
        text(2, 'Looking.', 'text'),
        outcome(3),
        text(4, 'I could not open it.', 'text'),
        text(5, 'hm', 'thinking'),
        text(6, 'A server failed', 'warning'),
        event(7, 'turn', { body: 'sub' }, { actor_kind: 'subagent' }),
        event(8, 'turn', { body: 'thanks' }, { actor_kind: 'human' }),
        closed(9),
        // Imbi gives the ticket to its owner: the note is only a slug.
        event(10, 'handed_off', { note: 'no_imbi_project' }),
        event(11, 'state.changed', { reason: 'review_requested' }),
      ]),
    ).toEqual({ at: '2026-10-08T12:00:04Z', body: 'I could not open it.' })
  })

  it('prefers the summary of the last accepted report', () => {
    expect(
      body(
        opened(1),
        outcome(2, 'First'),
        outcome(3, 'Opened PR 12.'),
        outcome(4, 'Refused', { is_error: true }),
        text(5, 'Done.'),
        closed(6),
      ),
    ).toBe('Opened PR 12.')
  })

  it('uses the note when the agent hands the ticket off', () => {
    expect(
      body(
        opened(1),
        text(2, 'I will hand this off.'),
        closed(3),
        event(4, 'handed_off', { note: 'Approve the budget.' }),
        event(5, 'state.changed', { reason: 'handed_off' }),
      ),
    ).toBe('Approve the budget.')
  })

  it('keeps the last report while a new session runs', () => {
    const first = [opened(1), outcome(2, 'First run'), closed(3)]
    expect(body(...first, opened(4), text(5, 'Looking.'))).toBe('First run')
    // The summary of an earlier session does not hide a later text.
    expect(body(...first, opened(4), text(5, 'Second run'), closed(6))).toBe(
      'Second run',
    )
    // A session that ends with no text leaves the earlier report.
    expect(body(...first, opened(4), closed(5))).toBe('First run')
  })

  it('joins a split turn', () => {
    expect(
      body(
        opened(1),
        event(2, 'turn', { body: 'Hel', call_id: 'c', part: 1, parts: 2 }),
        event(3, 'turn', { body: 'lo', call_id: 'c', part: 2, parts: 2 }),
        closed(4),
      ),
    ).toBe('Hello')
  })

  it('has no report before the agent stops', () => {
    expect(agentReport([])).toBeNull()
    expect(agentReport([opened(1), text(2, 'Looking.')])).toBeNull()
  })
})
