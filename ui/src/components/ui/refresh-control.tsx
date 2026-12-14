import { ChevronDown, RefreshCw } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuLabel,
  DropdownMenuRadioGroup,
  DropdownMenuRadioItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { IconTooltip } from '@/components/ui/tooltip'

interface RefreshControlProps {
  /** The auto-refresh interval in seconds. 0 is off. */
  interval: number
  /** `[label, seconds]` choices. Include `['Off', 0]`. */
  intervals: readonly (readonly [string, number])[]
  isFetching: boolean
  onIntervalChange: (seconds: number) => void
  onRefresh: () => void
}

/** A "Refresh now" button joined to an auto-refresh interval menu. */
export function RefreshControl({
  interval,
  intervals,
  isFetching,
  onIntervalChange,
  onRefresh,
}: RefreshControlProps) {
  return (
    <div className="border-secondary bg-primary flex h-7.5 items-stretch rounded-md border">
      <IconTooltip label="Refresh now">
        <Button
          aria-label="Refresh now"
          className="text-secondary hover:bg-secondary hover:text-primary h-auto w-8 rounded-l-[5px] rounded-r-none p-0"
          onClick={onRefresh}
          variant="ghost"
        >
          <RefreshCw
            className={`size-3.75 ${isFetching ? 'animate-spin' : ''}`}
          />
        </Button>
      </IconTooltip>
      <DropdownMenu>
        <IconTooltip label="Auto-refresh interval">
          <DropdownMenuTrigger asChild>
            <Button
              aria-label="Auto-refresh interval"
              className="border-secondary text-secondary hover:bg-secondary hover:text-primary h-auto min-w-13 justify-between gap-1 rounded-l-none rounded-r-[5px] border-l px-2 text-xs font-normal tabular-nums"
              variant="ghost"
            >
              <span>{intervals.find(([, sec]) => sec === interval)?.[0]}</span>
              <ChevronDown className="size-3" />
            </Button>
          </DropdownMenuTrigger>
        </IconTooltip>
        <DropdownMenuContent align="end" className="min-w-30">
          <DropdownMenuLabel className="text-tertiary text-[11px] tracking-wider uppercase">
            Auto-refresh
          </DropdownMenuLabel>
          <DropdownMenuRadioGroup
            onValueChange={(value) => onIntervalChange(Number(value))}
            value={String(interval)}
          >
            {intervals.map(([label, sec]) => (
              <DropdownMenuRadioItem key={sec} value={String(sec)}>
                {label}
              </DropdownMenuRadioItem>
            ))}
          </DropdownMenuRadioGroup>
        </DropdownMenuContent>
      </DropdownMenu>
    </div>
  )
}

/** Convert an interval in seconds (0 = off) to a TanStack `refetchInterval`. */
export function toRefetchInterval(seconds: number): false | number {
  return seconds ? seconds * 1000 : false
}
