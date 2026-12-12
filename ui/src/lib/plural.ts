import { formatCount } from './formatCount'

export interface PluralPattern {
  /** Used when the value is 1; falls back to `other`. */
  one?: string
  other: string
  /** Used when the value is 0; falls back to `other`. */
  zero?: string
}

/**
 * Pick the pattern for `value` and replace its `#` with the count,
 * formatted with thousands separators:
 *
 *     plural(32873, { one: '# ticket', other: '# tickets' })
 *     // "32,873 tickets"
 */
export function plural(
  value: number,
  { one, other, zero }: PluralPattern,
): string {
  const pattern =
    value === 0 && zero !== undefined
      ? zero
      : value === 1 && one !== undefined
        ? one
        : other
  return pattern.replace('#', () => formatCount(value))
}
