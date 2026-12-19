import { describe, expect, it } from 'vitest'

import type { UserResponse } from '@/types'
import type { ScheduledRun, ScheduledTask } from '@/types/scheduler'

import {
  buildTaskPatch,
  maintenanceRunId,
  nextRunLabel,
  runDisplayState,
  taskPermissions,
  triggerDays,
  triggerSummary,
} from '../scheduled-jobs/scheduledJobs'

const task = (overrides: Partial<ScheduledTask> = {}): ScheduledTask => ({
  created_at: '2026-11-13T00:00:00Z',
  created_by: 'owner@example.com',
  description: null,
  enabled: true,
  execution: {
    max_running_instances: 1,
    misfire_grace_time: 300,
    retries: 0,
    retry_backoff: 'exponential',
    timeout: 120,
  },
  id: '00000000-0000-0000-0000-000000000001',
  identity: { kind: 'service_account', subject: 'imbi-scheduler' },
  kind: 'user',
  last_run_at: null,
  name: 'Job',
  next_run_at: null,
  slug: 'job',
  target: { kind: 'api', method: 'POST', path: '/x' },
  timezone: 'UTC',
  trigger: { expression: '0 6 * * *', kind: 'cron' },
  updated_at: '2026-11-13T00:00:00Z',
  updated_by: null,
  ...overrides,
})

const run = (overrides: Partial<ScheduledRun>): ScheduledRun => ({
  attempt: 1,
  duration_ms: 10,
  error_message: '',
  error_type: '',
  finished_at: null,
  fired_at: '2026-11-13T00:00:00Z',
  http_status: 0,
  response_excerpt: '',
  run_id: 'r1',
  state: 'succeeded',
  task_slug: 'job',
  ...overrides,
})

const user = (permissions: string[], email = 'me@example.com') =>
  ({ email, is_admin: false, permissions }) as unknown as UserResponse

describe('triggerSummary', () => {
  it.each([
    [{ expression: '30 1 * * *', kind: 'cron' }, 'Daily at 1:30 AM'],
    [{ expression: '0 2 * * 1-5', kind: 'cron' }, 'Weekdays at 2 AM'],
    [{ expression: '15 * * * *', kind: 'cron' }, 'Hourly at :15'],
    [{ expression: '0 * * * *', kind: 'cron' }, 'Hourly'],
    [{ expression: '0 3 * * 1', kind: 'cron' }, 'Mondays at 3 AM'],
    [{ expression: '0 12 * * sat,sun', kind: 'cron' }, 'Weekends at 12 PM'],
    [{ expression: '0 9 * * 1,3,5', kind: 'cron' }, 'Mon, Wed and Fri at 9 AM'],
    [{ expression: '0 9,17 * * *', kind: 'cron' }, 'Daily at 9 AM and 5 PM'],
    [{ expression: '0 0 * * 7', kind: 'cron' }, 'Sundays at 12 AM'],
    [
      { expression: '0 9-17 * * 1-5', kind: 'cron' },
      'Hourly, 9 AM–5 PM, weekdays',
    ],
    [
      { expression: '30 9-15 * * 1-4', kind: 'cron' },
      'Hourly, 9:30 AM–3:30 PM, Mon–Thu',
    ],
    [{ expression: '17 */6 * * *', kind: 'cron' }, 'Every 6 hours at :17'],
    [{ expression: '0 */2 * * *', kind: 'cron' }, 'Every 2 hours'],
    [{ expression: '*/15 * * * *', kind: 'cron' }, 'Every 15 minutes'],
    [{ expression: '* * * * *', kind: 'cron' }, 'Every minute'],
    [{ expression: '0 0 1 * *', kind: 'cron' }, 'Monthly on the 1st at 12 AM'],
    [
      { expression: '0 6 1,15 * *', kind: 'cron' },
      'Monthly on the 1st and 15th at 6 AM',
    ],
    [{ expression: '0 6 * 1-3 *', kind: 'cron' }, 'Daily at 6 AM in Jan–Mar'],
    [{ expression: '0 6 * * * 0', kind: 'cron' }, 'Daily at 6 AM'],
    // croniter reads an equal range as the whole field.
    [{ expression: '0 9 * * mon-mon', kind: 'cron' }, 'Daily at 9 AM'],
    [
      { expression: '0 0 1 1-1/3 *', kind: 'cron' },
      'Monthly on the 1st at 12 AM in Jan, Apr, Jul and Oct',
    ],
    // A step that does not divide the field restarts each hour or day.
    [{ expression: '*/90 * * * *', kind: 'cron' }, 'Hourly'],
    [{ expression: '0 */25 * * *', kind: 'cron' }, 'Daily at 12 AM'],
    [{ expression: '*/7 * * * *', kind: 'cron' }, '*/7 * * * *'],
    // Not worded: shown as written.
    [{ expression: '0 6 1 * 1', kind: 'cron' }, '0 6 1 * 1'],
    [{ expression: '0 6 L * *', kind: 'cron' }, '0 6 L * *'],
    [{ expression: '0 6 * * 1#2', kind: 'cron' }, '0 6 * * 1#2'],
    [{ expression: '0 */2 * * * 30', kind: 'cron' }, '0 */2 * * * 30'],
    [{ expression: '*/5 9-17 * * *', kind: 'cron' }, '*/5 9-17 * * *'],
    [{ hours: 6, kind: 'interval', minutes: 0 }, 'Every 6 hours'],
    [{ hours: 1, kind: 'interval' }, 'Every hour'],
    [{ hours: 1, kind: 'interval', minutes: 30 }, 'Every 1 hour 30 minutes'],
    [{ at_time: '08:15', days: 1, kind: 'calendar' }, 'Daily at 8:15 AM'],
    [{ hours: 6, kind: 'interval', minutes: 0 }, 'Every 6 hours'],
    [{ hours: 1, kind: 'interval' }, 'Every hour'],
    [{ hours: 1, kind: 'interval', minutes: 30 }, 'Every 1 hour 30 minutes'],
    [
      { at_time: '09:00:00', kind: 'calendar', months: 1 },
      'Every month at 9 AM',
    ],
    [{ at_time: '09:00', kind: 'calendar', weeks: 2 }, 'Every 2 weeks at 9 AM'],
    [
      { kind: 'date', run_at: '2026-11-14T09:00:00Z' },
      'Once at 2026-11-14 09:00 UTC',
    ],
  ] as const)('%j -> %s', (trigger, expected) => {
    expect(triggerSummary(trigger)).toBe(expected)
  })
})

describe('triggerDays', () => {
  it.each([
    [{ expression: '0 3 * * 1', kind: 'cron' }, [1]],
    [{ expression: '0 9 * * 1-5', kind: 'cron' }, [1, 2, 3, 4, 5]],
    [{ expression: '0 9 * * 5-7', kind: 'cron' }, [0, 5, 6]],
    [{ expression: '0 9 * * *', kind: 'cron' }, [0, 1, 2, 3, 4, 5, 6]],
    [{ expression: '0 9 1 * *', kind: 'cron' }, null],
    [{ expression: '0 9 L * *', kind: 'cron' }, null],
    [{ hours: 6, kind: 'interval' }, [0, 1, 2, 3, 4, 5, 6]],
    [{ days: 2, kind: 'interval' }, null],
    [{ hours: 48, kind: 'interval' }, null],
    [{ days: 1, kind: 'interval' }, [0, 1, 2, 3, 4, 5, 6]],
    [{ hours: 0, kind: 'interval' }, null],
    [{ at_time: '09:00', days: 1, kind: 'calendar' }, [0, 1, 2, 3, 4, 5, 6]],
    [{ at_time: '09:00', kind: 'calendar', weeks: 1 }, null],
    [{ kind: 'date', run_at: '2026-11-14T09:00:00Z' }, null],
  ] as const)('%j -> %j', (trigger, expected) => {
    expect(triggerDays(trigger)).toEqual(expected)
  })
})

describe('nextRunLabel', () => {
  // Thursday, Dec 17, 2026, 10:00 local.
  const now = new Date(2026, 11, 17, 10, 0).getTime()
  const at = (...args: [number, number, number, number, number]) =>
    new Date(...args).toISOString()

  it.each([
    [at(2026, 11, 17, 10, 45), 'Today 10:45 AM', 'in 45m'],
    [at(2026, 11, 17, 13, 17), 'Today 1:17 PM', 'in 3h'],
    [at(2026, 11, 18, 9, 0), 'Tomorrow 9 AM', 'in 23h'],
    [at(2026, 11, 21, 9, 30), 'Mon 9:30 AM', 'in 3d'],
    [at(2026, 11, 28, 0, 0), 'Dec 28 12 AM', 'in 10d'],
    [at(2027, 0, 4, 8, 0), 'Jan 4, 2027 8 AM', 'in 17d'],
    [at(2026, 11, 17, 9, 0), 'Today 9 AM', 'due now'],
  ])('%s -> %s, %s', (iso, when, until) => {
    expect(nextRunLabel(iso, now)).toEqual({ until, when })
  })

  it('is null without a time', () => {
    expect(nextRunLabel(null, now)).toBeNull()
    expect(nextRunLabel('not a date', now)).toBeNull()
  })
})

describe('maintenanceRunId', () => {
  const body = '{"run_id":"m-1","total":3}'
  const maintenance = task({
    target: {
      kind: 'api',
      method: 'POST',
      path: '/maintenance/operations/cve-sync/run',
    },
  })

  it('reads the run id from a 202 maintenance response', () => {
    expect(
      maintenanceRunId(
        maintenance,
        run({ http_status: 202, response_excerpt: body }),
      ),
    ).toBe('m-1')
  })

  it('ignores other targets, statuses and bodies', () => {
    expect(
      maintenanceRunId(
        task(),
        run({ http_status: 202, response_excerpt: body }),
      ),
    ).toBeUndefined()
    expect(
      maintenanceRunId(
        maintenance,
        run({ http_status: 409, response_excerpt: body }),
      ),
    ).toBeUndefined()
    for (const excerpt of ['', 'accepted', 'null', '{"run_id":7}']) {
      expect(
        maintenanceRunId(
          maintenance,
          run({ http_status: 202, response_excerpt: excerpt }),
        ),
      ).toBeUndefined()
    }
  })
})

describe('runDisplayState', () => {
  it('shows a failed 409 as already running', () => {
    expect(runDisplayState(run({ http_status: 409, state: 'failed' }))).toBe(
      'busy',
    )
  })

  it('keeps other failures as failed', () => {
    expect(runDisplayState(run({ http_status: 500, state: 'failed' }))).toBe(
      'failed',
    )
    expect(runDisplayState(run({ state: 'timed_out' }))).toBe('timed_out')
  })
})

describe('taskPermissions', () => {
  const all = ['read', 'write', 'delete', 'run'].map(
    (p) => `scheduled_task:${p}`,
  )

  it('lets an owner manage their own user task', () => {
    const can = taskPermissions(user(all, 'owner@example.com'), task())
    expect(can).toEqual({ delete: true, edit: true, readRuns: true, run: true })
  })

  it('hides actions the owner lacks a permission for', () => {
    const can = taskPermissions(
      user(['scheduled_task:read'], 'owner@example.com'),
      task(),
    )
    expect(can).toEqual({
      delete: false,
      edit: false,
      readRuns: true,
      run: false,
    })
  })

  it('refuses other principals’ tasks and system tasks without admin', () => {
    const none = { delete: false, edit: false, readRuns: false, run: false }
    expect(taskPermissions(user(all), task())).toEqual(none)
    expect(
      taskPermissions(user(all, 'owner@example.com'), task({ kind: 'system' })),
    ).toEqual(none)
  })

  it('lets scheduled_task:admin manage system tasks', () => {
    const can = taskPermissions(
      user([...all, 'scheduled_task:admin']),
      task({ kind: 'system' }),
    )
    expect(can.edit && can.readRuns && can.run && can.delete).toBe(true)
  })
})

describe('buildTaskPatch', () => {
  it('sends nothing when nothing changed', () => {
    const t = task()
    expect(buildTaskPatch(t, { ...t })).toEqual([])
  })

  it('replaces only the changed editable fields', () => {
    const t = task()
    expect(
      buildTaskPatch(t, {
        ...t,
        name: 'Renamed',
        timezone: 'Europe/London',
      }),
    ).toEqual([
      { op: 'replace', path: '/name', value: 'Renamed' },
      { op: 'replace', path: '/timezone', value: 'Europe/London' },
    ])
  })

  it('never patches the target or name of a system task', () => {
    const t = task({ kind: 'system' })
    const trigger = { hours: 2, kind: 'interval' } as const
    expect(
      buildTaskPatch(t, {
        ...t,
        name: 'Renamed',
        target: { kind: 'api', method: 'GET', path: '/y' },
        trigger,
      }),
    ).toEqual([{ op: 'replace', path: '/trigger', value: trigger }])
  })

  it('never moves a job to a different organization', () => {
    const t = task({ organization: 'acme' })
    expect(buildTaskPatch(t, { ...t, organization: 'other' })).toEqual([])
  })
})
