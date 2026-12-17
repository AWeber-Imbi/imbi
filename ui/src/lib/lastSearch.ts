const searches = new Map<string, string>()

/**
 * The query that a path had the last time it was open. A list keeps its
 * search, filters and sort in the query, so a "back to the list" link is
 * `path + lastSearch(path)`. When `required` (`view=runs`) is not in that
 * query, the result is `required` alone.
 */
export function lastSearch(path: string, required = ''): string {
  const last = searches.get(path) ?? ''
  if (!required) return last
  const [name, value] = required.split('=')
  if (new URLSearchParams(last).get(name) === value) return last
  return `?${required}`
}

/** Called by the app shell for each location. */
export function recordSearch(path: string, search: string) {
  searches.set(path, search)
}
