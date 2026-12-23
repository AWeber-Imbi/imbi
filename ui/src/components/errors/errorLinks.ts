import type { ReleaseHistoryEntry } from '@/types'

/** The page of one error; `base` is the path of its project. */
export function errorHref(
  base: string,
  source: string,
  row: { environment?: null | string; id: string },
  range: string,
): string {
  const query = range === '7d' ? '' : `?range=${range}`
  return `${base}/errors/${source}/${row.environment ?? 'all'}/${encodeURIComponent(row.id)}${query}`
}

/** The sentence over the trend: the second half against the first. */
export function trendSentence(counts: number[]): null | string {
  const half = Math.floor(counts.length / 2)
  const sum = (values: number[]) => values.reduce((t, v) => t + v, 0)
  const before = sum(counts.slice(0, half))
  const after = sum(counts.slice(-half || counts.length))
  if (half === 0 || before + after === 0) return null
  if (before === 0) return 'Rising. No events in the first half of the range'
  const change = Math.round(((after - before) / before) * 100)
  const word =
    change === 0 ? 'Flat' : `${change > 0 ? 'Up' : 'Down'} ${Math.abs(change)}%`
  return `${word}, second half of the range against the first`
}

// Sentry names a release `package@version`, and a tag can start with `v`.
const bare = (name: string) => name.replace(/^.*@/, '').replace(/^v/, '')

export interface ReleaseLinks {
  compare?: { label: string; url: string }
  url?: string
}

/**
 * The pages that exist for a release of the provider: its release or tag
 * page, and the comparison with the release before it. `history` is
 * newest first.
 */
export function releaseLinks(
  history: ReleaseHistoryEntry[],
  release?: null | string,
): ReleaseLinks {
  const at = release
    ? history.findIndex((r) => bare(r.tag) === bare(release))
    : -1
  if (at < 0) return {}
  const found = history[at]
  const url = found.release_url ?? found.tag_url ?? undefined
  const previous = history[at + 1]
  // A compare page has a known address on GitHub only.
  const repository = url?.match(
    /^(https?:\/\/.+?)\/(?:releases\/tag|tree)\//,
  )?.[1]
  return {
    compare:
      repository && previous
        ? {
            label: `Compare ${previous.tag} and ${found.tag}`,
            url: `${repository}/compare/${encodeURIComponent(previous.tag)}...${encodeURIComponent(found.tag)}`,
          }
        : undefined,
    url,
  }
}
