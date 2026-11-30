// Release period dates are plain `YYYY-MM-DD` days in the organization's
// time zone. Format them as UTC so the browser's zone never shifts a day.

const DAY_MS = 86_400_000

const asUtc = (day: string) => new Date(`${day}T00:00:00Z`)

/** Whole days from `from` to `to` (both `YYYY-MM-DD`). */
export function daysBetween(from: string, to: string): number {
  return Math.round((asUtc(to).getTime() - asUtc(from).getTime()) / DAY_MS)
}

/** "Nov 23", or "Nov 23, 2026" with `withYear`. */
export function formatDay(day: string, withYear = false): string {
  return asUtc(day).toLocaleDateString('en-US', {
    day: 'numeric',
    month: 'short',
    timeZone: 'UTC',
    ...(withYear ? { year: 'numeric' } : {}),
  })
}

/** "Nov 23 to Dec 2, 2026"; both years shown when they differ. */
export function formatRange(start: string, end: string): string {
  const sameYear = start.slice(0, 4) === end.slice(0, 4)
  return `${formatDay(start, !sameYear)} to ${formatDay(end, true)}`
}

/** Today in `timeZone`, as `YYYY-MM-DD`. */
export function todayIn(timeZone: string): string {
  return new Date().toLocaleDateString('en-CA', { timeZone })
}

export const plural = (n: number, word: string) =>
  `${n} ${word}${n === 1 ? '' : 's'}`
