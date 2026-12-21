/** The IANA time zones that this browser knows, UTC first. */
export const TIMEZONES = [
  'UTC',
  ...((
    Intl as unknown as { supportedValuesOf?: (key: string) => string[] }
  ).supportedValuesOf?.('timeZone') ?? []),
]
