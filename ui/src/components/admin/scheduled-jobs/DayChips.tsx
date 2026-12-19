import { cn } from '@/lib/utils'

import { DAY_ABBR } from './scheduledJobs'

const LETTERS = ['S', 'M', 'T', 'W', 'T', 'F', 'S']

// The week, Sunday first, with the days a job runs filled in.
export function DayChips({ days }: { days: number[] }) {
  const on = new Set(days)
  const label =
    on.size === 7
      ? 'Runs every day'
      : `Runs ${days.map((d) => DAY_ABBR[d]).join(', ')}`
  return (
    <span
      aria-label={label}
      className="inline-flex items-center gap-0.5"
      role="img"
      title={label}
    >
      {LETTERS.map((letter, day) => (
        <span
          aria-hidden
          className={cn(
            'inline-flex size-4 items-center justify-center rounded-sm text-[10px] leading-none font-medium',
            on.has(day) ? 'bg-info text-info' : 'text-tertiary',
          )}
          key={day}
        >
          {letter}
        </span>
      ))}
    </span>
  )
}
