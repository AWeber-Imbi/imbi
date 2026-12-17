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
  type Level,
  levelLabel,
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
  active: { kind: 'info', label: 'Active' },
  cancelled: { kind: 'neutral', label: 'Cancelled' },
  done: { kind: 'success', label: 'Done' },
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

export function HealthBadge({ health }: { health: Initiative['health'] }) {
  if (!health) return <span className="text-tertiary">—</span>
  return health === 'at_risk' ? (
    <StatusBadge status="warning">At risk</StatusBadge>
  ) : (
    <StatusBadge status="success">On track</StatusBadge>
  )
}

/**
 * Choose an active initiative by key; `''` is no initiative. One that is
 * done or cancelled shows only while it is the value.
 */
export function InitiativePicker({
  className,
  disabled,
  none = 'No initiative',
  onChange,
  orgSlug,
  value,
}: {
  className?: string
  disabled?: boolean
  /** The label of the empty choice. `null`: an initiative is required. */
  none?: null | string
  onChange: (key: string) => void
  orgSlug: string
  value: string
}) {
  const id = useId()
  const { data = [] } = useInitiatives(orgSlug)
  const options = data
    .filter((i) => i.status === 'active' || i.key === value)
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
        placeholder={none ?? 'Choose an initiative'}
        value={value}
      />
    </>
  )
}

export function LevelBadge({ level }: { level: Level }) {
  return <Badge variant={LEVEL_VARIANT[level]}>{levelLabel(level)}</Badge>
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
          {levelLabel(level)}
        </SegmentedControlItem>
      ))}
    </SegmentedControl>
  )
}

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
      <span className="font-mono text-xs text-secondary tabular-nums">
        {tickets - open}/{tickets}
      </span>
    </div>
  )
}

export function StatusOf({ status }: { status: Initiative['status'] }) {
  const { kind, label } = STATUS[status]
  return <StatusBadge status={kind}>{label}</StatusBadge>
}
