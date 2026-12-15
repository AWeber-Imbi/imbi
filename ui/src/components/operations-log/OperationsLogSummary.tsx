import { useMemo } from 'react'

import type { OperationsLogMetrics } from '@/api/endpoints'
import { Skeleton } from '@/components/ui/skeleton'
import { chainTerminals } from '@/lib/environment-chains'
import { plural } from '@/lib/plural'
import type { Environment, OperationsLogRecord } from '@/types'

import { type TimeRange, toMs } from './opsLogHelpers'

interface SummaryProps {
  entries: OperationsLogRecord[]
  environments: Environment[]
  loading?: boolean
  range: TimeRange
  rangeLabel: string
  // When the backend returns aggregate metrics for the full filter
  // universe, the tiles display those numbers rather than stats derived
  // only from `entries` (which is just the loaded pages).
  serverMetrics?: OperationsLogMetrics
}

const RANGE_WINDOW_MS: Record<Exclude<TimeRange, 'all'>, number> = {
  '7d': 7 * 24 * 60 * 60 * 1000,
  '24h': 24 * 60 * 60 * 1000,
  '30d': 30 * 24 * 60 * 60 * 1000,
  '90d': 90 * 24 * 60 * 60 * 1000,
}

const BARS = 12

export function OperationsLogSummary({
  entries,
  environments,
  loading = false,
  range,
  rangeLabel,
  serverMetrics,
}: SummaryProps) {
  // Terminal promotion targets = the last env of each pipeline (a
  // `terminal` env ends one, #285). Avoids a hard-coded "production"
  // slug so custom pipelines with a final stage named e.g. "Live" pick
  // up automatically, and counts the infra pipeline's end alongside the
  // application one's.
  const terminalEnvs = useMemo<Environment[]>(
    () => chainTerminals(environments),
    [environments],
  )
  // Single-pass aggregation: counts, uniques, sparkline buckets, and the
  // earliest-timestamp scan (for 'all time') all read the entries array
  // exactly once. Previously we did 4 filter/map passes plus 3 Set
  // allocations per render, all running again on every auto-fetch page.
  const terminalSlugs = useMemo(
    () => new Set(terminalEnvs.map((env) => env.slug)),
    [terminalEnvs],
  )
  const stats = useMemo(() => {
    const now = Date.now()
    const windowMs =
      range === 'all' ? 0 /* resolved after the pass */ : RANGE_WINDOW_MS[range]
    let effectiveWindowMs = windowMs
    let earliest = now

    const projectSlugs = new Set<string>()
    const envSlugs = new Set<string>()
    const people = new Set<string>()
    let deploys = 0
    let terminalDeploys = 0
    const occurredMs = new Array<number>(entries.length)
    for (let i = 0; i < entries.length; i++) {
      const e = entries[i]
      const t = toMs(e.occurred_at)
      occurredMs[i] = t
      if (range === 'all' && t < earliest) earliest = t
      projectSlugs.add(e.project_slug)
      if (e.environment_slug) envSlugs.add(e.environment_slug)
      // Match the row UI's performer fallback so the "Team members"
      // count doesn't underreport entries that show recorded_by.
      const performer = e.performed_by ?? e.recorded_by
      if (performer) people.add(performer)
      // An old or hand-written 'Deployed' row can have no environment.
      if (e.entry_type === 'Deployed' && e.environment_slug) {
        deploys += 1
        if (e.environment_slug && terminalSlugs.has(e.environment_slug)) {
          terminalDeploys += 1
        }
      }
    }
    if (range === 'all') {
      effectiveWindowMs = Math.max(60 * 60 * 1000, now - earliest)
    }
    const bucketMs = effectiveWindowMs / BARS
    const start = now - effectiveWindowMs
    const buckets = new Array<number>(BARS).fill(0)
    for (let i = 0; i < entries.length; i++) {
      const e = entries[i]
      if (e.entry_type !== 'Deployed' || !e.environment_slug) continue
      const t = occurredMs[i]
      if (t < start || t > now) continue
      const idx = Math.min(BARS - 1, Math.floor((t - start) / bucketMs))
      buckets[idx] += 1
    }
    let max = 1
    for (const v of buckets) if (v > max) max = v
    return {
      buckets,
      deploys,
      envCount: envSlugs.size,
      max,
      people: people.size,
      projects: projectSlugs.size,
      terminalDeploys,
    }
  }, [entries, range, terminalSlugs])

  const { buckets, max } = stats
  // Prefer server-computed metrics (which cover the full filter
  // universe) over numbers derived from just the loaded pages.
  const events = serverMetrics?.event_count ?? entries.length
  const deploys = serverMetrics?.deploys ?? stats.deploys
  const projects = serverMetrics?.projects ?? stats.projects
  const envCount = serverMetrics?.environments ?? stats.envCount
  const people = serverMetrics?.team_members ?? stats.people
  const terminalDeploys = serverMetrics?.deploys_by_environment
    ? terminalEnvs.reduce(
        (sum, env) =>
          sum + (serverMetrics.deploys_by_environment?.[env.slug] ?? 0),
        0,
      )
    : stats.terminalDeploys

  return (
    <div className="border-tertiary bg-primary mb-4 grid grid-cols-2 overflow-hidden rounded-md border md:grid-cols-4">
      <div className="border-tertiary flex flex-col gap-1 border-r border-b p-3 md:border-b-0">
        <span className="text-tertiary text-[11px] font-semibold tracking-[0.04em] uppercase">
          Events
        </span>
        {loading ? (
          <Skeleton
            aria-hidden
            className="bg-tertiary/40 mt-0.5 inline-block h-5 w-16"
          />
        ) : (
          <span className="text-primary flex items-baseline gap-1.5 font-medium tabular-nums">
            <span className="text-xl leading-none">
              {events.toLocaleString()}
            </span>
            <span className="text-tertiary text-[11px] tracking-wide uppercase">
              in {rangeLabel}
            </span>
          </span>
        )}
        <div aria-hidden="true" className="mt-1 flex h-4 items-end gap-0.5">
          {loading
            ? Array.from({ length: BARS }).map((_, i) => (
                <span
                  className="bg-tertiary/30 h-full flex-1 rounded-[1px]"
                  key={i}
                />
              ))
            : buckets.map((v, i) => (
                <span
                  className="bg-amber-bg flex-1 rounded-[1px]"
                  key={i}
                  style={{
                    height: v === 0 ? '0%' : `${Math.max(8, (v / max) * 100)}%`,
                  }}
                />
              ))}
        </div>
      </div>
      <div className="border-tertiary flex flex-col gap-1 border-b p-3 md:border-r md:border-b-0">
        <span className="text-tertiary text-[11px] font-semibold tracking-[0.04em] uppercase">
          Deploys
        </span>
        {loading ? (
          <>
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-0.5 inline-block h-5 w-12"
            />
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-1 inline-block h-3 w-24"
            />
          </>
        ) : (
          <>
            <span className="text-primary text-xl leading-none font-medium tabular-nums">
              {deploys.toLocaleString()}
            </span>
            <span className="text-secondary text-[11.5px]">
              {terminalEnvs.length > 0
                ? `${terminalDeploys.toLocaleString()} to ${terminalEnvs
                    .map((env) => env.name)
                    .join(' & ')}`
                : `${deploys.toLocaleString()} total`}
            </span>
          </>
        )}
      </div>
      <div className="border-tertiary flex flex-col gap-1 border-r p-3">
        <span className="text-tertiary text-[11px] font-semibold tracking-[0.04em] uppercase">
          Projects touched
        </span>
        {loading ? (
          <>
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-0.5 inline-block h-5 w-10"
            />
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-1 inline-block h-3 w-32"
            />
          </>
        ) : (
          <>
            <span className="text-primary text-xl leading-none font-medium tabular-nums">
              {projects.toLocaleString()}
            </span>
            <span className="text-secondary text-[11.5px]">
              across{' '}
              {plural(envCount, {
                one: '# environment',
                other: '# environments',
              })}
            </span>
          </>
        )}
      </div>
      <div className="flex flex-col gap-1 p-3">
        <span className="text-tertiary text-[11px] font-semibold tracking-[0.04em] uppercase">
          Team members
        </span>
        {loading ? (
          <>
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-0.5 inline-block h-5 w-10"
            />
            <Skeleton
              aria-hidden
              className="bg-tertiary/40 mt-1 inline-block h-3 w-28"
            />
          </>
        ) : (
          <>
            <span className="text-primary text-xl leading-none font-medium tabular-nums">
              {people.toLocaleString()}
            </span>
            <span className="text-secondary text-[11.5px]">
              active in {rangeLabel}
            </span>
          </>
        )}
      </div>
    </div>
  )
}
