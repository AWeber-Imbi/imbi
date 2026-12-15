import { plural } from '@/lib/plural'
import type { TicketEvent } from '@/types'

import {
  isAgentTool,
  overlapGroups,
  stripHandBack,
  type SubagentUsage,
  usageAgents,
  usageOf,
} from './subagentRuns'
import { isCreated } from './taskEvents'
import { noteOf, systemText } from './taskText'
import { isError, timeline, type TimelineEntry } from './taskTimeline'
import { isRecord, toolLabel, toolSummary } from './toolCalls'

export type Fold =
  | { key: number; type: 'turn' }
  | { key: string; type: 'calls' | 'subcalls' }

export type FoldButton = 'calls' | 'subcalls' | 'turns'

export interface Folds {
  calls: Set<string>
  subcalls: Set<string>
  turns: Set<number>
}

export interface Trajectory {
  records: TrajectoryRecord[]
  requests: TrajectoryRequest[]
  /** The model requests of subagents; they are not steps of a turn. */
  subrequests: TrajectorySubrequest[]
  turns: TrajectoryTurn[]
}

export type TrajectoryKind =
  | 'assistant'
  | 'context'
  | 'subtool'
  | 'system'
  | 'tool'
  | 'user'

export type TrajectoryMode = 'duration' | 'sequence'

export interface TrajectoryRecord {
  /** For an assistant: its thinking and its reply. */
  body: { reply: string; thinking: string }
  /** Ms since the epoch; null while it runs. */
  endedAt: null | number
  error: boolean
  events: TicketEvent[]
  id: string
  kind: TrajectoryKind
  /** For a change: the note left with a hand-off. */
  note?: string
  /** The tool record a subtool ran under. */
  parent: null | string
  /** For a change a person made: who, by email and name. */
  person?: { id: string; name: string }
  /** The number of the model request that produced it. */
  request: null | number
  seqs: number[]
  startedAt: null | number
  step: null | number
  /** For an Agent call: the subagent's run. */
  subagent?: TrajectorySubagent
  text: string
  tool: null | TrajectoryTool
  turn: number
}

export interface TrajectoryRequest {
  assistant: string
  endedAt: null | number
  number: number
  startedAt: null | number
  status: 'completed' | 'pending'
  step: number
  subtoolCalls: number
  toolCalls: number
  turn: number
  usage: null | TicketEvent
}

export type TrajectoryRow =
  | { fold: Fold; id: string; kind: 'summary'; text: string }
  | { id: string; kind: 'batch'; runs: TrajectoryRecord[] }
  | { kind: 'record'; record: TrajectoryRecord }

export interface TrajectorySpan {
  end: number
  id: string
  lane: 0 | 1 | 2
  start: number
}

export interface TrajectorySubagent {
  answer: string
  description: string
  errors: number
  steps: number
  type: string
  usage: SubagentUsage
}

export interface TrajectorySubrequest {
  /** The call id of the Agent call whose subagent made the request. */
  agent: string
  /** The request that made the Agent call, once the call is logged. */
  request: null | number
  turn: null | number
  usage: TicketEvent
}

export interface TrajectoryTool {
  args: string
  arguments: unknown
  callId: null | string
  name: string
  result: string
  resultValue: unknown
  tool: string
}

export interface TrajectoryTurn {
  first: string
  number: number
  steps: number
  toolCalls: number
}

export const KIND_LABEL: Record<TrajectoryKind, string> = {
  assistant: 'AGENT',
  context: 'CONTEXT',
  subtool: 'SUBTOOL',
  system: 'SYSTEM',
  tool: 'TOOL',
  user: 'USER',
}

const LANE: Record<TrajectoryKind, 0 | 1 | 2> = {
  assistant: 1,
  context: 0,
  subtool: 2,
  system: 0,
  tool: 2,
  user: 0,
}

/**
 * The trajectory of a task log. The brief and each human turn start a
 * turn. A `usage.reported` opens a model request, and the agent turns
 * and tool calls after it belong to that request. A usage report whose
 * `message_id` names subagent events is a subrequest of their Agent
 * call instead.
 */
export function buildTrajectory(
  events: TicketEvent[],
  live: boolean,
  nameOf: (id: string) => string = (id) => id,
): Trajectory {
  const records: TrajectoryRecord[] = []
  const requests: TrajectoryRequest[] = []
  const byId = new Map<string, TrajectoryRecord>()
  const { main, sub } = splitUsage(events)
  const state = {
    current: null as null | TrajectoryRequest,
    lastEnd: null as null | number,
    step: 0,
    turn: 0,
  }

  const push = (record: TrajectoryRecord) => {
    records.push(record)
    byId.set(record.id, record)
    const end = record.endedAt ?? record.startedAt
    if (end !== null && (state.lastEnd === null || end > state.lastEnd))
      state.lastEnd = end
  }
  const startTurn = () => {
    state.current = null
    state.turn += 1
    state.step = 0
  }
  const open = (usage: null | TicketEvent, seq: number) => {
    if (state.turn === 0) state.turn = 1
    state.step += 1
    const request: TrajectoryRequest = {
      assistant: usage ? usage.event_id : `request:${seq}`,
      endedAt: null,
      number: requests.length + 1,
      startedAt: state.lastEnd,
      status: usage ? 'completed' : 'pending',
      step: state.step,
      subtoolCalls: 0,
      toolCalls: 0,
      turn: state.turn,
      usage,
    }
    requests.push(request)
    push({
      body: { reply: '', thinking: '' },
      endedAt: null,
      error: false,
      events: usage ? [usage] : [],
      id: request.assistant,
      kind: 'assistant',
      parent: null,
      request: request.number,
      seqs: usage ? [usage.seq] : [],
      startedAt: state.lastEnd,
      step: state.step,
      text: '',
      tool: null,
      turn: state.turn,
    })
    state.current = request
    if (usage) {
      const end = at(usage)
      if (state.lastEnd === null || end > state.lastEnd) state.lastEnd = end
    }
    return request
  }

  for (const entry of timeline(main, () => true)) {
    const e = entry.event
    if (e?.type === 'usage.reported') {
      open(e, e.seq)
      continue
    }
    if (e && isCreated(e)) {
      startTurn()
      const brief = String(e.payload.description || e.payload.title || '')
      push(instant(e, 'user', preview(brief), state.turn))
      continue
    }
    if (e?.type === 'turn' && e.actor_kind === 'human') {
      startTurn()
      const body = String(e.payload.body ?? '')
      push(instant(e, 'user', preview(body), state.turn))
      continue
    }
    if (e?.type === 'turn' && e.payload.kind === 'warning') {
      if (state.turn === 0) state.turn = 1
      push({
        ...instant(e, 'system', String(e.payload.body ?? ''), state.turn),
        error: true,
      })
      continue
    }
    if (e?.type === 'turn') {
      const request = state.current ?? open(null, e.seq)
      const a = byId.get(request.assistant)!
      const body = String(e.payload.body ?? '')
      if (e.payload.kind === 'thinking')
        a.body.thinking = join(a.body.thinking, body)
      else a.body.reply = join(a.body.reply, body)
      a.events.push(e)
      a.seqs.push(e.seq)
      continue
    }
    if (!e || e.type === 'tool.called') {
      const request = state.current ?? open(null, entry.seq)
      request.toolCalls += 1
      const tool = toolRecord(entry, 'tool', null, request, state.turn)
      push(tool)
      for (const child of subcalls(entry)) {
        request.subtoolCalls += 1
        push(toolRecord(child, 'subtool', tool.id, request, state.turn))
      }
      continue
    }
    if (state.turn === 0) state.turn = 1
    const kind =
      e.type === 'request.opened' || e.type === 'request.resolved'
        ? 'context'
        : 'system'
    push(changeRecord(e, kind, nameOf, state.turn))
  }

  for (const request of requests)
    finishRequest(
      request,
      records,
      byId,
      live && request === requests[requests.length - 1],
    )
  const callOf = new Map(
    records.flatMap((r) => (r.tool?.callId ? [[r.tool.callId, r]] : [])),
  )
  const subrequests = sub.map(({ agent, usage }) => {
    const call = callOf.get(agent)
    if (call) {
      call.events.push(usage)
      call.events.sort((a, b) => a.seq - b.seq)
      call.seqs.push(usage.seq)
      call.seqs.sort((a, b) => a - b)
    }
    return {
      agent,
      request: call?.request ?? null,
      turn: call?.turn ?? null,
      usage,
    }
  })
  for (const record of records)
    if (isAgentCall(record)) record.subagent = subagentOf(record, records)
  return { records, requests, subrequests, turns: turnsOf(records) }
}

/** The turns, assistants or tools that a fold button folds. */
export function foldKeys(
  trajectory: Trajectory,
  type: FoldButton,
): (number | string)[] {
  const { records, turns } = trajectory
  if (type === 'turns')
    return turns
      .filter(
        (t) =>
          records.filter((r) => r.turn === t.number && r.kind !== 'system')
            .length > 1,
      )
      .map((t) => t.number)
  if (type === 'calls')
    return records
      .filter(
        (r) =>
          r.kind === 'assistant' &&
          records.some((x) => x.request === r.request && x.kind === 'tool'),
      )
      .map((r) => r.id)
  return records
    .filter((r) => r.kind === 'tool' && records.some((x) => x.parent === r.id))
    .map((r) => r.id)
}

/** Ms as `412 ms`, `1.25 s`, `12.4 s`. */
export function formatDuration(ms: number): string {
  if (ms < 1000) return `${Math.round(ms)} ms`
  if (ms < 10_000) return `${(ms / 1000).toFixed(2)} s`
  return `${(ms / 1000).toFixed(1)} s`
}

export function isAgentCall(record: TrajectoryRecord): boolean {
  return record.kind === 'tool' && isAgentTool(record.tool?.tool)
}

/** The tag a record shows: a change a person made is theirs, not the system's. */
export function kindOf(record: TrajectoryRecord): TrajectoryKind {
  return record.person && record.kind === 'system' ? 'user' : record.kind
}

/** How long after the record row above each record started, in ms; none for the first row, a row after a fold, or a row next to one with no start. */
export function pausesOf(rows: TrajectoryRow[]): Map<string, number> {
  const pauses = new Map<string, number>()
  let prev: null | number = null
  for (const row of rows) {
    if (row.kind === 'batch') continue
    if (row.kind === 'summary') {
      prev = null
      continue
    }
    const at = row.record.startedAt
    if (at === null || !Number.isFinite(at)) {
      prev = null
      continue
    }
    if (prev !== null) pauses.set(row.record.id, at - prev)
    prev = at
  }
  return pauses
}

/** One line of Markdown as text: at most 512 characters. */
export function preview(markdown: string): string {
  const text = markdown
    .slice(0, 2048)
    .replace(/```[^\n]*\n?/g, ' ')
    .replace(/!?\[([^\]]*)\]\([^)]*\)/g, '$1')
    .replace(/^ {0,3}(#{1,6}|>) +/gm, '')
    .replace(/(\*\*|__)(?=\S)([^*_]*?\S)\1/g, '$2')
    .replace(/`([^`\n]+)`/g, '$1')
    .replace(/\s+/g, ' ')
    .trim()
  return text.length > 512 || markdown.length > 2048
    ? `${text.slice(0, 512)}…`
    : text
}

/** The record that a `#e<seq>` link points at: it, or the one before. */
export function recordForSeq(
  records: TrajectoryRecord[],
  seq: number,
): null | TrajectoryRecord {
  const own = records.find((r) => r.seqs.includes(seq))
  if (own) return own
  let best: null | TrajectoryRecord = null
  let bestSeq = -Infinity
  for (const r of records) {
    const first = r.seqs.length ? Math.min(...r.seqs) : Infinity
    if (first <= seq && first > bestSeq) {
      best = r
      bestSeq = first
    }
  }
  return best ?? records[0] ?? null
}

/** The ledger rows: search ignores folds; folds add summary rows. */
export function rowsOf(
  trajectory: Trajectory,
  folds: Folds,
  query: string,
): TrajectoryRow[] {
  const { records, turns } = trajectory
  const q = query.trim().toLowerCase()
  if (q)
    return records
      .filter((r) => searchText(r).includes(q))
      .map((record) => ({ kind: 'record', record }))
  const assistantOf = new Map(
    records.filter((r) => r.kind === 'assistant').map((r) => [r.request, r.id]),
  )
  const rows: TrajectoryRow[] = []
  const batches = batchesOf(records)
  for (const record of records) {
    const turn = turns.find((t) => t.number === record.turn)
    if (turn && folds.turns.has(turn.number)) {
      if (record.id === turn.first) {
        rows.push({ kind: 'record', record })
        rows.push({
          fold: { key: turn.number, type: 'turn' },
          id: `fold:turn:${turn.number}`,
          kind: 'summary',
          text: `${plural(turn.steps, { one: '# step', other: '# steps' })} · ${calls(turn.toolCalls)}`,
        })
      }
      continue
    }
    if (record.kind === 'tool' || record.kind === 'subtool') {
      const owner = assistantOf.get(record.request)
      if (owner && folds.calls.has(owner)) continue
      if (record.parent && folds.subcalls.has(record.parent)) continue
    }
    const batch = batches.get(record.id)
    if (batch)
      rows.push({ id: `batch:${record.id}`, kind: 'batch', runs: batch })
    rows.push({ kind: 'record', record })
    if (record.kind === 'assistant' && folds.calls.has(record.id))
      rows.push({
        fold: { key: record.id, type: 'calls' },
        id: `fold:calls:${record.id}`,
        kind: 'summary',
        text: summary(
          records.filter(
            (r) =>
              r.request === record.request &&
              (r.kind === 'tool' || r.kind === 'subtool'),
          ),
        ),
      })
    if (record.kind === 'tool' && folds.subcalls.has(record.id))
      rows.push({
        fold: { key: record.id, type: 'subcalls' },
        id: `fold:subcalls:${record.id}`,
        kind: 'summary',
        text: summary(records.filter((r) => r.parent === record.id)),
      })
  }
  return rows
}

/**
 * The overview spans. In `sequence` mode each record is one unit wide;
 * in `duration` mode spans use real time with idle gaps cut out, and
 * records without a start are left out.
 */
export function spansOf(
  records: TrajectoryRecord[],
  mode: TrajectoryMode,
): { domain: number; spans: TrajectorySpan[] } {
  if (mode === 'sequence')
    return {
      domain: records.length,
      spans: records.map((r, i) => ({
        end: i + 1,
        id: r.id,
        lane: LANE[r.kind],
        start: i,
      })),
    }
  const timed = records.filter((r) => r.startedAt !== null)
  const intervals = timed
    .map((r) => [r.startedAt!, Math.max(r.startedAt!, r.endedAt ?? 0)])
    .sort((a, b) => a[0] - b[0])
  const segments: number[][] = []
  for (const [s, e] of intervals) {
    const last = segments[segments.length - 1]
    if (last && s <= last[1]) last[1] = Math.max(last[1], e)
    else segments.push([s, e])
  }
  const offsets: number[] = []
  let total = 0
  for (const [s, e] of segments) {
    offsets.push(total)
    total += e - s
  }
  const position = (t: number) => {
    let i = segments.length - 1
    while (i > 0 && segments[i][0] > t) i -= 1
    const [s, e] = segments[i]
    return offsets[i] + Math.min(Math.max(t - s, 0), e - s)
  }
  return {
    domain: total,
    spans: timed.map((r) => {
      const start = position(r.startedAt!)
      const end =
        r.endedAt === null ? start : position(Math.max(r.endedAt, r.startedAt!))
      return { end, id: r.id, lane: LANE[r.kind], start }
    }),
  }
}

function at(e: TicketEvent): number {
  return Date.parse(e.at)
}

/**
 * Agent calls of one request whose runs overlap, by the first one's id.
 * Anything other than an Agent call or its subtools ends a batch.
 */
function batchesOf(
  records: TrajectoryRecord[],
): Map<string, TrajectoryRecord[]> {
  const out = new Map<string, TrajectoryRecord[]>()
  let pending: TrajectoryRecord[] = []
  const flush = () => {
    const span = (r: TrajectoryRecord) =>
      [r.startedAt!, r.endedAt ?? Infinity] as const
    for (const group of overlapGroups(pending, span))
      if (group.length > 1) out.set(group[0].id, group)
    pending = []
  }
  for (const record of records) {
    if (record.kind === 'subtool') continue
    const agent = isAgentCall(record) && record.startedAt !== null
    if (!agent || (pending.length && record.request !== pending[0].request))
      flush()
    if (agent) pending.push(record)
  }
  flush()
  return out
}

function calls(n: number): string {
  return plural(n, { one: '# tool call', other: '# tool calls' })
}

/** A change to the ticket, with the person who made it and its note. */
function changeRecord(
  e: TicketEvent,
  kind: TrajectoryKind,
  nameOf: (id: string) => string,
  turn: number,
): TrajectoryRecord {
  const record = instant(e, kind, systemText(e, nameOf), turn)
  const note = noteOf(e)
  if (note) record.note = note
  if (e.actor_kind === 'human' && e.actor_id)
    record.person = { id: e.actor_id, name: nameOf(e.actor_id) }
  return record
}

/**
 * The model of a request runs from the end of the work before it until
 * its first tool call starts, or until its usage report.
 */
function finishRequest(
  request: TrajectoryRequest,
  records: TrajectoryRecord[],
  byId: Map<string, TrajectoryRecord>,
  live: boolean,
) {
  const a = byId.get(request.assistant)!
  a.text = preview(a.body.reply || a.body.thinking)
  const tools = records.filter(
    (r) => r.request === request.number && r.kind === 'tool',
  )
  const starts = tools
    .map((r) => r.startedAt)
    .filter((t): t is number => t !== null)
  const firstTool = starts.length ? Math.min(...starts) : null
  const turnAts = a.events.filter((e) => e.type === 'turn').map(at)
  const lastTurn = turnAts.length ? Math.max(...turnAts) : null
  const usageAt = request.usage ? at(request.usage) : null
  let end: null | number = null
  if (firstTool !== null)
    end = usageAt === null ? firstTool : Math.min(usageAt, firstTool)
  else if (usageAt !== null)
    end = lastTurn === null ? usageAt : Math.min(usageAt, lastTurn)
  else if (!live && lastTurn !== null) end = lastTurn
  if (!request.usage && !live) request.status = 'completed'
  if (a.startedAt === null)
    a.startedAt = end ?? (a.events.length ? at(a.events[0]) : null)
  if (end !== null && a.startedAt !== null && end < a.startedAt)
    a.startedAt = end
  a.endedAt = end
  request.startedAt = a.startedAt
  const toolEnds = tools.map((r) => r.endedAt)
  request.endedAt =
    end === null || toolEnds.includes(null)
      ? null
      : Math.max(end, ...(toolEnds as number[]))
}

function instant(
  e: TicketEvent,
  kind: TrajectoryKind,
  text: string,
  turn: number,
): TrajectoryRecord {
  return {
    body: { reply: '', thinking: '' },
    endedAt: at(e),
    error: false,
    events: [e],
    id: e.event_id,
    kind,
    parent: null,
    request: null,
    seqs: [e.seq],
    startedAt: at(e),
    step: null,
    text,
    tool: null,
    turn,
  }
}

function join(a: string, b: string): string {
  return a ? `${a}\n\n${b}` : b
}

function resultText(value: unknown): string {
  if (value == null) return ''
  if (typeof value === 'string') return value
  return JSON.stringify(value)
}

/** The text that search matches in a record. */
function searchText(record: TrajectoryRecord): string {
  const parts = [
    KIND_LABEL[kindOf(record)],
    record.person?.name ?? '',
    record.text,
    record.note ?? '',
    record.body.thinking,
    record.body.reply,
  ]
  if (record.tool)
    parts.push(
      record.tool.tool,
      record.tool.name,
      record.tool.args,
      resultText(record.tool.resultValue),
      record.tool.callId ?? '',
      JSON.stringify(record.tool.arguments ?? ''),
    )
  for (const e of record.events)
    if (record.kind === 'user')
      parts.push(
        String(e.payload.description || e.payload.title || ''),
        String(e.payload.body ?? ''),
      )
    else if (record.tool && e.type === 'turn')
      parts.push(String(e.payload.body ?? ''))
  return parts.join(' ').toLowerCase()
}

/** Take out the usage reports of subagents; the rest stay in `main`. */
function splitUsage(events: TicketEvent[]): {
  main: TicketEvent[]
  sub: { agent: string; usage: TicketEvent }[]
} {
  const agents = usageAgents(events)
  const main: TicketEvent[] = []
  const sub: { agent: string; usage: TicketEvent }[] = []
  for (const e of events) {
    const agent = agents.get(e)
    if (agent) sub.push({ agent, usage: e })
    else main.push(e)
  }
  return { main, sub }
}

function subagentOf(
  record: TrajectoryRecord,
  records: TrajectoryRecord[],
): TrajectorySubagent {
  const args = isRecord(record.tool?.arguments) ? record.tool.arguments : {}
  const text = (v: unknown) => (typeof v === 'string' ? v : '')
  const children = records.filter((r) => r.parent === record.id)
  return {
    answer: stripHandBack(resultText(record.tool?.resultValue)),
    description: text(args.description),
    errors: children.filter((r) => r.error).length,
    steps: children.length,
    type: text(args.subagent_type),
    usage: usageOf(record.events.filter((e) => e.type === 'usage.reported')),
  }
}

/** The subagent tool calls under a call, flattened in start order. */
function subcalls(entry: TimelineEntry): TimelineEntry[] {
  const out: TimelineEntry[] = []
  const walk = (e: TimelineEntry) => {
    for (const child of e.children) {
      if (!child.event || child.event.type === 'tool.called') out.push(child)
      walk(child)
    }
  }
  walk(entry)
  return out.sort((a, b) => a.seq - b.seq)
}

function summary(records: TrajectoryRecord[]): string {
  const names = [...new Set(records.map((r) => r.tool?.name ?? ''))].filter(
    Boolean,
  )
  return `${calls(records.length)} · ${names.join(', ')}`
}

function toolRecord(
  entry: TimelineEntry,
  kind: 'subtool' | 'tool',
  parent: null | string,
  request: TrajectoryRequest,
  turn: number,
): TrajectoryRecord {
  const e = entry.event
  const p = e?.payload ?? {}
  const tool = typeof p.tool === 'string' ? p.tool : 'Agent'
  const duration = typeof p.duration_ms === 'number' ? p.duration_ms : null
  const end = e ? at(e) : null
  const childStarts = entry.children.flatMap((c) =>
    c.event
      ? [
          at(c.event) -
            (typeof c.event.payload.duration_ms === 'number'
              ? c.event.payload.duration_ms
              : 0),
        ]
      : [],
  )
  const owned: TicketEvent[] = []
  const walk = (x: TimelineEntry) => {
    for (const c of x.children)
      if (c.event && c.event.type !== 'tool.called') {
        owned.push(c.event)
        walk(c)
      }
  }
  walk(entry)
  const start =
    end !== null
      ? end - (duration ?? 0)
      : childStarts.length
        ? Math.min(...childStarts)
        : null
  const summaryText =
    typeof p.arguments === 'string'
      ? preview(p.arguments)
      : toolSummary(tool, isRecord(p.arguments) ? p.arguments : {})
  return {
    body: { reply: '', thinking: '' },
    endedAt: end,
    error: isError(entry),
    events: [...(e ? [e] : []), ...owned],
    id: entry.parentOf ? `call:${entry.parentOf}` : entry.id,
    kind,
    parent,
    request: request.number,
    seqs: [...(e ? [e.seq] : []), ...owned.map((c) => c.seq)],
    startedAt: start,
    step: request.step,
    text: `${toolLabel(tool)} ${summaryText}`,
    tool: {
      args: summaryText,
      arguments: p.arguments,
      callId: entry.parentOf,
      name: toolLabel(tool),
      result: e ? preview(resultText(p.result)) : '',
      resultValue: p.result,
      tool,
    },
    turn,
  }
}

function turnsOf(records: TrajectoryRecord[]): TrajectoryTurn[] {
  const turns: TrajectoryTurn[] = []
  for (const record of records) {
    let t = turns.find((x) => x.number === record.turn)
    if (!t) {
      t = { first: record.id, number: record.turn, steps: 0, toolCalls: 0 }
      turns.push(t)
    }
    if (record.kind === 'assistant') t.steps += 1
    if (record.kind === 'tool' || record.kind === 'subtool') t.toolCalls += 1
  }
  for (const t of turns) {
    const first = records.find(
      (r) => r.turn === t.number && r.kind !== 'system',
    )
    if (first) t.first = first.id
  }
  return turns
}
