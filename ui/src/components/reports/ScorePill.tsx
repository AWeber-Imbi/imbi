import { Badge } from '@/components/ui/badge'

/** A score, or a change of score, as a small monospaced badge. */
export function ScorePill({
  delta = false,
  digits = 1,
  value,
}: {
  /** A change: + for a gain, green up and red down, neutral at zero. */
  delta?: boolean
  digits?: number
  value: null | number | undefined
}) {
  if (value == null)
    return <span className="text-tertiary font-mono text-xs">—</span>
  const variant = delta
    ? value > 0
      ? 'success'
      : value < 0
        ? 'danger'
        : 'neutral'
    : scoreVariant(value)
  return (
    <Badge className="font-mono tabular-nums" variant={variant}>
      {delta && value > 0 ? '+' : ''}
      {value.toFixed(digits)}
    </Badge>
  )
}

/** The badge variant of a score: green from 85, amber from 70. */
export function scoreVariant(score: number) {
  if (score >= 85) return 'success'
  if (score >= 70) return 'warning'
  return 'danger'
}
