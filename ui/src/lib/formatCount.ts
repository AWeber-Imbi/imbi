/** A count with thousands separators, such as "32,873". */
export function formatCount(n: number): string {
  return n.toLocaleString('en-US')
}
