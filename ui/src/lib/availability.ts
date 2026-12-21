/** The `availability` preference (PRD G3); see imbi-api `preferences`. */
export interface Availability {
  /** The work days, 1 (Monday) to 7 (Sunday). */
  days: number[]
  /** `HH:MM` or `HH:MM:SS`, in `timezone`. */
  end: string
  start: string
  time_off: { end: string; start: string }[]
  timezone: string
}

/** The stored value. Missing fields get the defaults of imbi-api
 *  `AvailabilityPreferences`, except the time zone: the server uses UTC,
 *  and here the browser's zone prefills the form until the first save. */
export function parseAvailability(raw: unknown): Availability {
  const r = (raw ?? {}) as Partial<Availability>
  return {
    days: Array.isArray(r.days)
      ? r.days.filter((d) => Number.isInteger(d) && d >= 1 && d <= 7)
      : [1, 2, 3, 4, 5],
    end: typeof r.end === 'string' ? r.end : '17:00',
    start: typeof r.start === 'string' ? r.start : '09:00',
    time_off: Array.isArray(r.time_off)
      ? r.time_off.filter(
          (o) => typeof o?.start === 'string' && typeof o?.end === 'string',
        )
      : [],
    timezone:
      typeof r.timezone === 'string'
        ? r.timezone
        : Intl.DateTimeFormat().resolvedOptions().timeZone,
  }
}
