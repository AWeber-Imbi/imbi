import { formatDistanceToNow } from 'date-fns'

import {
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import {
  absTime,
  formatRelativeDate,
  parseServerTs,
  relTime,
} from '@/lib/formatDate'
import { cn } from '@/lib/utils'

interface RelativeTimeProps {
  className?: string
  /**
   * Add a Tab stop, so that a keyboard user can open the tooltip. Use it
   * only where the time is the main content of a detail field, not in
   * table rows.
   */
  focusable?: boolean
  /** Show a tooltip with the full absolute timestamp on hover. Defaults to true. */
  tooltip?: boolean
  /** ISO string or millisecond timestamp. */
  value?: null | number | string
  /**
   * Controls verbosity of the relative time display.
   * - "narrow": "4d"
   * - "short" (default): "4d ago"
   * - "long": "about 4 days ago"
   */
  variant?: RelativeTimeVariant
}

type RelativeTimeVariant = 'long' | 'narrow' | 'short'

export function RelativeTime({
  className,
  focusable = false,
  tooltip = true,
  value,
  variant = 'short',
}: RelativeTimeProps) {
  if (value == null) return <span className={cn(className)}>—</span>

  const isoString =
    typeof value === 'number' ? new Date(value).toISOString() : value
  const displayText = formatValue(value, variant)
  const absoluteText = absTime(value)

  const timeEl = (
    <time
      className={cn(className)}
      dateTime={isoString}
      tabIndex={focusable && tooltip ? 0 : undefined}
      title={tooltip ? undefined : absoluteText}
    >
      {displayText}
    </time>
  )

  // Screen readers read the absolute time without a Tab stop.
  const srText = <span className="sr-only"> ({absoluteText})</span>

  return (
    <>
      {tooltip ? (
        <TooltipProvider delayDuration={250}>
          <Tooltip>
            <TooltipTrigger asChild>{timeEl}</TooltipTrigger>
            <TooltipContent>{absoluteText}</TooltipContent>
          </Tooltip>
        </TooltipProvider>
      ) : (
        timeEl
      )}
      {srText}
    </>
  )
}

function formatValue(
  value: number | string,
  variant: RelativeTimeVariant,
): string {
  try {
    if (variant === 'narrow') return relTime(value)
    if (variant === 'long') {
      return formatDistanceToNow(parseServerTs(value), { addSuffix: true })
    }
    return formatRelativeDate(
      typeof value === 'number' ? new Date(value).toISOString() : value,
    )
  } catch {
    return '—'
  }
}
