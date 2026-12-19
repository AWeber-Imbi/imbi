import { useId } from 'react'

import { X } from 'lucide-react'

import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Combobox, type ComboboxOption } from '@/components/ui/combobox'
import { Progress } from '@/components/ui/progress'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import type { Initiative } from '@/types'

import {
  labelOf,
  type Level,
  LEVELS,
  progressOf,
  useInitiatives,
} from './initiativeData'

const LEVEL_VARIANT = {
  high: 'warning',
  low: 'neutral',
  medium: 'info',
} as const

const STATUS = {
  active: 'info',
  cancelled: 'neutral',
  done: 'success',
} as const

/** Chosen values as chips, and a search that adds one. */
export function ChipsPicker({
  disabled,
  id,
  onChange,
  options,
  placeholder,
  value,
}: {
  disabled?: boolean
  id?: string
  onChange: (value: string[]) => void
  options: readonly ComboboxOption[]
  placeholder: string
  value: string[]
}) {
  return (
    <div className="flex flex-wrap items-center gap-1.5">
      {value.map((v) => {
        const label = options.find((o) => o.value === v)?.label ?? v
        return (
          <Badge className="gap-1 pr-1" key={v} variant="neutral">
            {label}
            {!disabled && (
              <Button
                aria-label={`Remove ${label}`}
                className="size-4 [&_svg]:size-3"
                onClick={() => onChange(value.filter((x) => x !== v))}
                size="icon"
                type="button"
                variant="ghost"
              >
                <X />
              </Button>
            )}
          </Badge>
        )
      })}
      <Combobox
        className="h-8 w-56"
        disabled={disabled}
        id={id}
        onChange={(v) => v && onChange([...value, v])}
        options={options.filter((o) => !value.includes(o.value))}
        placeholder={placeholder}
        value=""
      />
    </div>
  )
}

/** The health, and the flag of the spending cap (PRD H6). */
export function HealthBadge({
  capReached = false,
  health,
}: {
  capReached?: boolean
  health: Initiative['health']
}) {
  const cap = capReached && (
    <StatusBadge status="danger">Cap reached</StatusBadge>
  )
  if (!health) return cap || <span className="text-tertiary">—</span>
  return (
    <span className="inline-flex gap-1">
      {health === 'at_risk' ? (
        <StatusBadge status="warning">At risk</StatusBadge>
      ) : (
        <StatusBadge status="success">On track</StatusBadge>
      )}
      {cap}
    </span>
  )
}

/**
 * Choose an active initiative by key; `''` is no initiative. One that is
 * done or cancelled shows only while it is the value.
 */
export function InitiativePicker({
  className,
  disabled,
  exclude = [],
  none = 'No initiative',
  onChange,
  orgSlug,
  placeholder,
  value,
}: {
  className?: string
  disabled?: boolean
  /** Keys not to offer. */
  exclude?: string[]
  /** The label of the empty choice. `null`: an initiative is required. */
  none?: null | string
  onChange: (key: string) => void
  orgSlug: string
  placeholder?: string
  value: string
}) {
  const id = useId()
  const { data = [] } = useInitiatives(orgSlug)
  const options = data
    .filter(
      (i) =>
        (i.status === 'active' && !exclude.includes(i.key)) || i.key === value,
    )
    .map((i) => ({ label: `${i.name} (${i.key})`, value: i.key }))
  return (
    <>
      <label className="sr-only" htmlFor={id}>
        Initiative
      </label>
      <Combobox
        className={className}
        disabled={disabled}
        id={id}
        onChange={onChange}
        options={none ? [{ label: none, value: '' }, ...options] : options}
        placeholder={placeholder ?? none ?? 'Choose an initiative'}
        value={value}
      />
    </>
  )
}

export function LevelBadge({ level }: { level: Level }) {
  return <Badge variant={LEVEL_VARIANT[level]}>{labelOf(level)}</Badge>
}

export function LevelPicker({
  ariaLabel = 'Level',
  disabled,
  onChange,
  value,
}: {
  ariaLabel?: string
  disabled?: boolean
  onChange: (level: Level) => void
  value: Level
}) {
  return (
    <SegmentedControl
      ariaLabel={ariaLabel}
      onValueChange={(v) => onChange(v as Level)}
      value={value}
    >
      {LEVELS.map((level) => (
        <SegmentedControlItem disabled={disabled} key={level} value={level}>
          {labelOf(level)}
        </SegmentedControlItem>
      ))}
    </SegmentedControl>
  )
}

/** A number in a table cell. */
export const Num = ({ children }: { children: React.ReactNode }) => (
  <span className="font-mono text-xs tabular-nums">{children}</span>
)

/** The closed tickets of all the tickets, with a bar. */
export function ProgressCell({ initiative }: { initiative: Initiative }) {
  const { open_tickets: open, tickets } = initiative
  if (!tickets) return <span className="text-tertiary">No tickets</span>
  return (
    <div className="flex min-w-32 items-center gap-2">
      <Progress
        aria-label={`Progress of ${initiative.name}`}
        className="h-1.5 w-20"
        value={progressOf(initiative)}
      />
      <span className="text-secondary font-mono text-xs tabular-nums">
        {tickets - open}/{tickets}
      </span>
    </div>
  )
}

export function StatusOf({ status }: { status: Initiative['status'] }) {
  return <StatusBadge status={STATUS[status]}>{labelOf(status)}</StatusBadge>
}
