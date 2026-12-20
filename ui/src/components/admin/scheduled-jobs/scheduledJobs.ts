import { hasPermission } from '@/hooks/useHasPermission'
import { parseServerTs } from '@/lib/formatDate'
import { buildDiffPatch } from '@/lib/json-patch'
import { plural } from '@/lib/plural'
import type { PatchOperation, UserResponse } from '@/types'
import type {
  ScheduledRun,
  ScheduledRunState,
  ScheduledTask,
  ScheduledTaskCreate,
  Trigger,
} from '@/types/scheduler'

// What the UI shows for a run or a job. `busy` is a `failed` run whose
// target answered 409: the previous run was still active, so the work
// itself did not fail.
export type DisplayState = 'busy' | 'never' | 'paused' | ScheduledRunState

export interface TaskPermissions {
  delete: boolean
  edit: boolean
  readRuns: boolean
  run: boolean
}

export const STATE_LABELS: Record<DisplayState, string> = {
  busy: 'Already running',
  cancelled: 'Cancelled',
  failed: 'Failed',
  never: 'Never run',
  no_effect: 'No effect',
  paused: 'Paused',
  running: 'Running',
  skipped: 'Skipped',
  succeeded: 'Succeeded',
  timed_out: 'Timed out',
}

const HTTP_ACCEPTED = 202
const HTTP_CONFLICT = 409
const MAINTENANCE_RUN_PATH = /^\/maintenance\/operations\/[^/]+\/run$/

export const NO_PERMISSIONS: TaskPermissions = {
  delete: false,
  edit: false,
  readRuns: false,
  run: false,
}

export const CODE_BLOCK =
  'bg-secondary overflow-x-auto rounded-md p-3 font-mono text-xs'

const ADMIN = 'scheduled_task:admin'

// The scheduler refuses a patch to a server-owned field, and a system
// task's target is fixed, so only these fields are ever sent.
const USER_FIELDS = [
  'name',
  'description',
  'trigger',
  'timezone',
  'identity',
  'target',
  'execution',
]
const SYSTEM_FIELDS = ['trigger', 'timezone', 'execution']

const pad = (n: number) => String(n).padStart(2, '0')

// "Every hour" rather than "Every 1 hour".
const every = (parts: string[]) =>
  parts.length === 1 && parts[0].startsWith('1 ')
    ? `Every ${parts[0].slice(2)}`
    : `Every ${parts.join(' ')}`

export function buildTaskPatch(
  task: ScheduledTask,
  draft: ScheduledTaskCreate,
): PatchOperation[] {
  return buildDiffPatch(
    task as unknown as Record<string, unknown>,
    draft as unknown as Record<string, unknown>,
    { fields: task.kind === 'system' ? SYSTEM_FIELDS : USER_FIELDS },
  )
}

export function isFailing(state: DisplayState | undefined): boolean {
  return state === 'failed' || state === 'timed_out'
}

// The last-run column. `undefined` runs means the caller cannot read them.
export function jobDisplayState(
  task: ScheduledTask,
  runs: ScheduledRun[] | undefined,
): DisplayState | undefined {
  if (!task.enabled) return 'paused'
  if (!runs) return undefined
  return runs.length ? runDisplayState(runs[0]) : 'never'
}

// The admin route key of a job: "<organization>:<slug>", and ":<slug>" for a
// system job. A system job and a job of an organization can have the same
// slug, so the route must name the organization of the job.
export function jobKey(task: ScheduledTask): string {
  return `${ownOrg(task)}:${task.slug}`
}

// The maintenance run that a firing started. `POST /maintenance/operations/
// {slug}/run` answers 202 with `{"run_id": ...}`, and the scheduler keeps that
// body in `response_excerpt`. Other targets, and bodies that are not that
// JSON, have no maintenance run.
export function maintenanceRunId(
  task: ScheduledTask,
  run: ScheduledRun,
): string | undefined {
  if (
    task.target.kind !== 'api' ||
    !MAINTENANCE_RUN_PATH.test(task.target.path) ||
    run.http_status !== HTTP_ACCEPTED
  ) {
    return undefined
  }
  try {
    const body: unknown = JSON.parse(run.response_excerpt)
    const runId = (body as null | { run_id?: unknown })?.run_id
    return typeof runId === 'string' && runId ? runId : undefined
  } catch {
    return undefined
  }
}

// When the next run is, in the viewer's zone: "Today 1:17 PM", "Tomorrow
// 9 AM", "Mon 9:30 AM", "Jan 4 8 AM", with how long until it, "in 3h".
export function nextRunLabel(
  iso: null | string | undefined,
  now: number = Date.now(),
): null | { until: string; when: string } {
  if (!iso) return null
  const at = parseServerTs(iso)
  if (!Number.isFinite(at.getTime())) return null
  const today = new Date(now)
  const midnight = (d: Date) =>
    new Date(d.getFullYear(), d.getMonth(), d.getDate()).getTime()
  // Rounded, so a day that DST makes 23 or 25 hours long still counts as 1.
  const days = Math.round((midnight(at) - midnight(today)) / DAY_MS)
  const day =
    days === 0
      ? 'Today'
      : days === 1
        ? 'Tomorrow'
        : days > 1 && days < 7
          ? DAY_ABBR[at.getDay()]
          : `${MONTH_ABBR[at.getMonth()]} ${at.getDate()}${
              at.getFullYear() === today.getFullYear()
                ? ''
                : `, ${at.getFullYear()}`
            }`
  return {
    until: untilLabel(at.getTime() - now),
    when: `${day} ${clock(at.getHours(), at.getMinutes())}`,
  }
}

// The next run on one line: "Mon 9:30 AM (in 3d)", or "—".
export function nextRunText(
  iso: null | string | undefined,
  now: number = Date.now(),
): string {
  const next = nextRunLabel(iso, now)
  return next ? `${next.when} (${next.until})` : '—'
}

// The organization slug that selects exactly `task`. The scheduler takes ''
// as "the job of no organization".
export function ownOrg(task: ScheduledTask): string {
  return task.organization ?? ''
}

// The organization and slug of a route key. A key without ":" (an old link)
// has no organization; the caller then uses the selected organization.
export function parseJobKey(key: string): {
  org: string | undefined
  slug: string
} {
  const i = key.indexOf(':')
  return i === -1
    ? { org: undefined, slug: key }
    : { org: key.slice(0, i), slug: key.slice(i + 1) }
}

// The scheduler records the target's status code in `http_status` and only
// the response body in `response_excerpt`, so the 409 is read from there.
export function runDisplayState(run: ScheduledRun): DisplayState {
  return run.state === 'failed' && run.http_status === HTTP_CONFLICT
    ? 'busy'
    : run.state
}

export function targetSummary(task: ScheduledTask): string {
  return task.target.kind === 'api'
    ? `${task.target.method} ${task.target.path}`
    : `gateway → ${task.target.webhook_id}`
}

// Mirrors the scheduler's ownership rule (endpoints/dependencies.py): a
// caller manages the user tasks they created; anything else, system tasks
// included, needs scheduled_task:admin.
export function taskPermissions(
  user: null | undefined | UserResponse,
  task: ScheduledTask,
): TaskPermissions {
  const manage =
    hasPermission(user, ADMIN) ||
    (task.kind === 'user' && !!user && task.created_by === user.email)
  const can = (permission: string) =>
    manage && hasPermission(user, `scheduled_task:${permission}`)
  return {
    delete: can('delete'),
    edit: can('write'),
    readRuns: can('read'),
    run: can('run'),
  }
}

// The days of the week (0 = Sunday) a trigger fires on, or null when it
// does not repeat by weekday: a one-off date, a cron on days of the month,
// or an interval or calendar step longer than a day.
export function triggerDays(trigger: Trigger): null | number[] {
  switch (trigger.kind) {
    case 'calendar':
      return trigger.days === 1 && !trigger.weeks && !trigger.months
        ? ALL_DAYS
        : null
    case 'cron': {
      const cron = parseCron(trigger.expression)
      return cron && cron.doms.length === 31 ? cron.days : null
    }
    case 'date':
      return null
    case 'interval': {
      // The scheduler adds the parts into one duration: 48 hours is not daily.
      const seconds =
        (trigger.days ?? 0) * 86_400 +
        (trigger.hours ?? 0) * 3600 +
        (trigger.minutes ?? 0) * 60 +
        (trigger.seconds ?? 0)
      return seconds > 0 && seconds <= 86_400 ? ALL_DAYS : null
    }
  }
}

// A one-line, human summary of a trigger, worded the way a calendar
// would say it: "Mondays at 3 AM", "Hourly, 9 AM–5 PM, weekdays". A cron
// expression this cannot word is shown as written.
export function triggerSummary(trigger: Trigger): string {
  switch (trigger.kind) {
    case 'calendar': {
      const [hour, minute] = trigger.at_time.split(':').map(Number)
      const parts = [
        trigger.months
          ? plural(trigger.months, { one: '# month', other: '# months' })
          : '',
        trigger.weeks
          ? plural(trigger.weeks, { one: '# week', other: '# weeks' })
          : '',
        trigger.days
          ? plural(trigger.days, { one: '# day', other: '# days' })
          : '',
      ].filter(Boolean)
      const at = clock(hour, minute)
      return parts.length === 1 && parts[0] === '1 day'
        ? `Daily at ${at}`
        : `${every(parts)} at ${at}`
    }
    case 'cron':
      return cronSummary(trigger.expression)
    case 'date':
      return `Once at ${trigger.run_at.replace('T', ' ').slice(0, 16)} UTC`
    case 'interval': {
      const parts = (['days', 'hours', 'minutes', 'seconds'] as const)
        .filter((unit) => trigger[unit])
        .map((unit) =>
          plural(trigger[unit]!, {
            one: `# ${unit.slice(0, -1)}`,
            other: `# ${unit}`,
          }),
        )
      return every(parts)
    }
  }
}

const DAY_MS = 86_400_000
const ALL_DAYS = [0, 1, 2, 3, 4, 5, 6]
export const DAY_ABBR = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat']
const DAY_NAMES = DAY_ABBR.map((d) => d.toLowerCase())
const MONTH_ABBR = [
  'Jan',
  'Feb',
  'Mar',
  'Apr',
  'May',
  'Jun',
  'Jul',
  'Aug',
  'Sep',
  'Oct',
  'Nov',
  'Dec',
]
const MONTH_NAMES = MONTH_ABBR.map((m) => m.toLowerCase())
// More fire times than this read better as the expression itself.
const MAX_TIMES = 4

interface Cron {
  days: number[]
  doms: number[]
  hours: number[]
  minutes: number[]
  months: number[]
  // The minute and hour fields as written, for "every N" wording.
  rawHour: string
  rawMinute: string
}

// "9 AM", "9:30 AM", "12 PM".
function clock(hour: number, minute = 0): string {
  const h = hour % 12 || 12
  return `${h}${minute ? `:${pad(minute)}` : ''} ${hour < 12 ? 'AM' : 'PM'}`
}

// True when the sorted values are a run of three or more: 1, 2, 3, 4.
function consecutive(values: number[]): boolean {
  return (
    values.length >= 3 &&
    values.every((v, i) => i === 0 || v === values[i - 1] + 1)
  )
}

// The values a cron field matches, or null for syntax not read here
// (L, W, #, ?, H): those keep the expression as written.
function cronField(
  field: string,
  min: number,
  max: number,
  names: string[] = [],
): null | number[] {
  const values = new Set<number>()
  const value = (v: string) => {
    const i = names.indexOf(v)
    return i === -1 ? (/^\d+$/.test(v) ? Number(v) : NaN) : i + min
  }
  for (const part of field.toLowerCase().split(',')) {
    const match = /^(?:\*|([a-z0-9]+)(?:-([a-z0-9]+))?)(?:\/(\d+))?$/.exec(part)
    if (!match) return null
    const [, from, to, step] = match
    let start = from === undefined ? min : value(from)
    let end =
      to !== undefined
        ? value(to)
        : from === undefined || step !== undefined
          ? max
          : start
    // croniter reads a range whose ends are equal, "mon-mon" or "1-1/3",
    // as the whole field.
    if (to !== undefined && start === end && start >= min && end <= max) {
      start = min
      end = max
    }
    const by = step === undefined ? 1 : Number(step)
    if (!(start >= min && end <= max && start <= end && by > 0)) return null
    for (let v = start; v <= end; v += by) values.add(v)
  }
  return [...values].sort((a, b) => a - b)
}

// The expression in words, or as written when it cannot be worded.
function cronSummary(expression: string): string {
  const cron = parseCron(expression)
  const times = cron && cronTimes(cron)
  if (!cron || !times) return expression
  const everyDom = cron.doms.length === 31
  const everyDay = cron.days.length === 7
  let text: string
  if (!everyDom) {
    // A cron on days of the month and of the week fires on either, which
    // no short sentence says well.
    if (!everyDay || times.repeat) return expression
    text = `Monthly on the ${list(cron.doms.map(ordinal))} ${times.text}`
  } else if (times.repeat) {
    text = everyDay ? times.text : `${times.text}, ${dayPhrase(cron.days)}`
  } else {
    const days = everyDay ? 'Daily' : dayPhrase(cron.days)
    text = `${days.charAt(0).toUpperCase()}${days.slice(1)} ${times.text}`
  }
  if (cron.months.length < 12) {
    text += ` in ${
      consecutive(cron.months)
        ? `${MONTH_ABBR[cron.months[0] - 1]}–${MONTH_ABBR[last(cron.months) - 1]}`
        : list(cron.months.map((m) => MONTH_ABBR[m - 1]))
    }`
  }
  return text
}

// When in the day a cron fires: a few fixed times ("at 9 AM and 5 PM"), or
// a repeat ("Hourly, 9 AM–5 PM", "Every 6 hours at :17").
function cronTimes({
  hours,
  minutes,
  rawHour,
  rawMinute,
}: Cron): null | { repeat: boolean; text: string } {
  const allHours = hours.length === 24
  if (allHours && minutes.length === 60) {
    return { repeat: true, text: 'Every minute' }
  }
  const minuteStep = evenStep(rawMinute, 60)
  if (allHours && minuteStep) {
    return { repeat: true, text: `Every ${minuteStep[1]} minutes` }
  }
  if (minutes.length > MAX_TIMES) return null
  const past = list(minutes.map((m) => `:${pad(m)}`))
  if (allHours) {
    return {
      repeat: true,
      text:
        minutes.length === 1 && minutes[0] === 0
          ? 'Hourly'
          : `Hourly at ${past}`,
    }
  }
  const hourStep = evenStep(rawHour, 24)
  if (hourStep && minutes.length === 1) {
    const text = `Every ${hourStep[1]} hours`
    return { repeat: true, text: minutes[0] ? `${text} at ${past}` : text }
  }
  if (minutes.length === 1 && consecutive(hours)) {
    const [m] = minutes
    return {
      repeat: true,
      text: `Hourly, ${clock(hours[0], m)}–${clock(last(hours), m)}`,
    }
  }
  const times = hours.flatMap((h) => minutes.map((m) => clock(h, m)))
  return times.length > MAX_TIMES
    ? null
    : { repeat: false, text: `at ${list(times)}` }
}

// "weekdays", "weekends", "Mondays", "Mon–Thu", "Mon, Wed and Fri".
function dayPhrase(days: number[]): string {
  if (days.join() === '1,2,3,4,5') return 'weekdays'
  if (days.join() === '0,6') return 'weekends'
  if (days.length === 1) return FULL_DAYS[days[0]]
  return consecutive(days)
    ? `${DAY_ABBR[days[0]]}–${DAY_ABBR[last(days)]}`
    : list(days.map((d) => DAY_ABBR[d]))
}

const FULL_DAYS = [
  'Sundays',
  'Mondays',
  'Tuesdays',
  'Wednesdays',
  'Thursdays',
  'Fridays',
  'Saturdays',
]

const last = <T>(items: T[]): T => items[items.length - 1]

// The step of a "*/n" field when it divides the field evenly, so the runs
// are exactly n apart: croniter restarts a step at each hour or day, which
// makes "*/7" minutes run at :56 and then :00, and "*/90" run hourly.
function evenStep(field: string, size: number): null | RegExpExecArray {
  const match = /^\*\/(\d+)$/.exec(field)
  const n = match ? Number(match[1]) : 0
  return n > 1 && n < size && size % n === 0 ? match : null
}

// "a", "a and b", "a, b and c".
function list(items: string[]): string {
  return items.length < 3
    ? items.join(' and ')
    : `${items.slice(0, -1).join(', ')} and ${last(items)}`
}

function ordinal(n: number): string {
  const tens = n % 100
  const suffix =
    tens >= 11 && tens <= 13 ? 'th' : (['th', 'st', 'nd', 'rd'][n % 10] ?? 'th')
  return `${n}${suffix}`
}

// The scheduler's croniter reads five fields, or six with the sixth as
// seconds; a sixth field of 0 changes nothing a summary says.
function parseCron(expression: string): Cron | null {
  const fields = expression.trim().split(/\s+/)
  if (fields.length !== 5 && !(fields.length === 6 && fields[5] === '0')) {
    return null
  }
  const [rawMinute, rawHour, dom, month, dow] = fields
  const minutes = cronField(rawMinute, 0, 59)
  const hours = cronField(rawHour, 0, 23)
  const doms = dom === '?' ? cronField('*', 1, 31) : cronField(dom, 1, 31)
  const months = cronField(month, 1, 12, MONTH_NAMES)
  // Sunday is both 0 and 7.
  const dows =
    dow === '?' ? cronField('*', 0, 6) : cronField(dow, 0, 7, DAY_NAMES)
  if (!minutes || !hours || !doms || !months || !dows) return null
  const days = [...new Set(dows.map((d) => d % 7))].sort((a, b) => a - b)
  return { days, doms, hours, minutes, months, rawHour, rawMinute }
}

// "in 45m", "in 3h", "in 2d"; "due now" once it has passed.
function untilLabel(ms: number): string {
  const minutes = Math.floor(ms / 60_000)
  if (minutes < 1) return 'due now'
  if (minutes < 60) return `in ${minutes}m`
  const hours = Math.floor(minutes / 60)
  return hours < 24 ? `in ${hours}h` : `in ${Math.floor(hours / 24)}d`
}
