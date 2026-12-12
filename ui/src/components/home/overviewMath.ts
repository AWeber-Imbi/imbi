import type { MonthlyImprovementRow, ScoreRollupRow } from '@/api/endpoints'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'
import type { Team } from '@/types'

/** Pure helpers of the Home › Overview tab: the summary and the charts. */

const DAY_MS = 86_400_000

export const MONTH_NAMES = [
  'January',
  'February',
  'March',
  'April',
  'May',
  'June',
  'July',
  'August',
  'September',
  'October',
  'November',
  'December',
]

export interface HealthChange {
  points: number
  team: string
}

/**
 * The figures of the summary. A figure the user cannot read is
 * undefined, and its sentence is left out.
 */
export interface SummaryFigures {
  health?: { fell?: HealthChange; month: string; rose?: HealthChange }
  releases?: { top?: { name: string; total: number }; total: number }
  running?: number
  runs?: number
  unshipped?: { oldestDays: null | number; total: number }
  waiting?: number
}

export interface TeamHealthRow {
  count: null | number
  cur: null | number
  key: string
  last: null | string
  name: string
  now: number
  prev: null | number
}

/** The summary paragraph of the Overview tab, from its figures. */
export function buildSummary(f: SummaryFigures): string {
  const out: string[] = []
  if (f.runs != null)
    out.push(
      `Agents ran ${plural(f.runs, { one: '# ticket', other: '# tickets' })} in 30 days.`,
    )
  if (f.running != null && f.waiting != null)
    out.push(
      `${plural(f.running, { one: '# agent is', other: '# agents are' })} running and ` +
        `${plural(f.waiting, { one: '# ticket waits', other: '# tickets wait' })} on people.`,
    )
  if (f.unshipped) {
    const { oldestDays, total } = f.unshipped
    out.push(
      total === 0
        ? 'Every merged agent PR is in production.'
        : `${plural(total, { one: '# merged agent PR is', other: '# merged agent PRs are' })} ` +
            `not in production` +
            (oldestDays == null
              ? '.'
              : `, the oldest for ${plural(oldestDays, { one: '# day', other: '# days' })}.`),
    )
  }
  if (f.releases) {
    const { top, total } = f.releases
    out.push(
      total === 0 || !top
        ? 'Nothing was released this week.'
        : `${top.name} took ${formatCount(top.total)} of the week's ` +
            `${plural(total, { one: '# release', other: '# releases' })}.`,
    )
  }
  const h = f.health
  if (h?.fell || h?.rose) {
    const fell = h.fell && `fell ${points(h.fell.points)} for ${h.fell.team}`
    // After "fell N points", the second clause drops the noun.
    const rose =
      h.rose &&
      `rose ${fell ? Math.round(Math.abs(h.rose.points)) : points(h.rose.points)} for ${h.rose.team}`
    out.push(
      fell && rose
        ? `Stack health ${fell} in ${h.month} and ${rose}.`
        : `Stack health ${fell ?? rose} in ${h.month}.`,
    )
  }
  return out.join(' ')
}

/** Whole days from `at` to `now`. */
export function daysSince(at: string, now: number): number {
  return Math.max(0, Math.floor((now - Date.parse(at)) / DAY_MS))
}

/** The team whose score fell most and rose most, month over month. */
export function healthChanges(rows: TeamHealthRow[]): {
  fell?: HealthChange
  rose?: HealthChange
} {
  let fell: HealthChange | undefined
  let rose: HealthChange | undefined
  for (const r of rows) {
    if (r.cur == null || r.prev == null) continue
    const points = r.cur - r.prev
    // Under half a point prints as "0 points"; that is no change.
    if (Math.round(Math.abs(points)) === 0) continue
    if (points < (fell?.points ?? 0)) fell = { points, team: r.name }
    if (points > (rose?.points ?? 0)) rose = { points, team: r.name }
  }
  return { fell, rose }
}

/**
 * An SVG line path through `values` in a `w` × `h` box, scaled to `max`
 * (default: the largest value), and the position of the last point.
 */
export function linePath(
  values: number[],
  w: number,
  h: number,
  max?: number,
): { cx: number; cy: number; d: string } {
  const top = max || Math.max(0, ...values) || 1
  const n = values.length
  const pts = values.map((v, i) => [
    n > 1 ? 2 + (i * (w - 4)) / (n - 1) : w / 2,
    h - 2 - (v / top) * (h - 4),
  ])
  const f = (x: number) => Math.round(x * 10) / 10
  const d = 'M' + pts.map(([x, y]) => `${f(x)} ${f(y)}`).join(' L')
  const [cx, cy] = pts[n - 1] ?? [0, 0]
  return { cx: f(cx), cy: f(cy), d }
}

/** The calendar month before the one of `now` (local time). */
export function previousMonth(now: Date): { month: number; year: number } {
  const d = new Date(now.getFullYear(), now.getMonth() - 1, 1)
  return { month: d.getMonth() + 1, year: d.getFullYear() }
}

/** One row per scored team, best score now first. */
export function teamHealthRows(
  rollup: ScoreRollupRow[],
  monthly: MonthlyImprovementRow[],
  teams: Team[],
): TeamHealthRow[] {
  const names = new Map(teams.map((t) => [t.slug, t.name]))
  const month = new Map(monthly.map((m) => [m.key, m]))
  return rollup
    .map((r) => {
      const m = month.get(r.key)
      return {
        count: m?.project_count ?? null,
        cur: m?.current_avg_score ?? null,
        key: r.key,
        last: r.last_updated,
        name: names.get(r.key) ?? r.key,
        now: r.avg_score,
        prev: m?.previous_avg_score ?? null,
      }
    })
    .sort((a, b) => b.now - a.now)
}

function points(p: number): string {
  return plural(Math.round(Math.abs(p)), { one: '# point', other: '# points' })
}
