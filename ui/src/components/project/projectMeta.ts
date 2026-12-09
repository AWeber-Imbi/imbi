/**
 * The type, team and open PR text on the right of the project Overview
 * links row: "API · Conversions · 12 open PRs". `openPrs` is null when
 * the project has no pull request source, and 'loading' while the count
 * loads (the line then ends in a separator for the skeleton).
 */
export function projectMetaLine(
  types: string[],
  team: string,
  openPrs: 'loading' | null | number,
): string {
  const parts = [...types, team]
  if (openPrs === 'loading') parts.push('')
  else if (openPrs !== null)
    parts.push(`${openPrs} open ${openPrs === 1 ? 'PR' : 'PRs'}`)
  return parts.join(' · ')
}
