/** The page of the team `slug`, on `tab` when given. */
export const teamPath = (slug: string, tab?: string) =>
  ['/teams', encodeURIComponent(slug), ...(tab ? [tab] : [])].join('/')

/** A score change: "up 3", "down 4" or "no change". */
export function Trend({ value }: { value: null | number }) {
  if (value === null) return <span className="text-tertiary">—</span>
  if (value === 0) return <span className="text-tertiary">no change</span>
  return value > 0 ? (
    <span className="text-success">up {value}</span>
  ) : (
    <span className="text-danger">down {-value}</span>
  )
}
