import { useState } from 'react'

import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { plural } from '@/lib/plural'

import {
  type ConditionMode,
  conditionMode,
  listed,
  switchMode,
} from './conditions'

interface Pending {
  mode: ConditionMode
  params: Record<string, unknown>
}

export function ConditionModeField({
  id,
  label,
  onPortsChange,
  options,
  outgoingPorts,
  params,
}: {
  id: string
  label: string
  onPortsChange: (
    params: Record<string, unknown>,
    mapping: (null | number)[],
  ) => void
  options: { label: string; value: string }[]
  outgoingPorts: number[]
  params: Record<string, unknown>
}) {
  const [pending, setPending] = useState<null | Pending>(null)
  const pendingMode = pending?.params === params ? pending.mode : null
  const apply = (mode: ConditionMode) => {
    const change = switchMode(params, mode)
    setPending(null)
    onPortsChange(change.params, change.mapping)
  }
  const choose = (mode: ConditionMode) => {
    if (mode === conditionMode(params)) setPending(null)
    else if (losses(params, mode, outgoingPorts)) setPending({ mode, params })
    else apply(mode)
  }
  const message = pendingMode && losses(params, pendingMode, outgoingPorts)
  return (
    <div className="flex flex-col gap-2">
      <SegmentedControl
        ariaLabel={label}
        className="self-start"
        id={id}
        onValueChange={(mode) => choose(conditionMode({ mode }))}
        value={conditionMode(params)}
      >
        {options.map((option) => (
          <SegmentedControlItem key={option.value} value={option.value}>
            {option.label}
          </SegmentedControlItem>
        ))}
      </SegmentedControl>
      {pendingMode && message && (
        <div
          className="bg-amber-bg text-amber-text flex flex-col gap-2 rounded-md px-2.5 py-2 text-xs"
          role="alert"
        >
          {`Switching to ${optionLabel(options, pendingMode)} removes ${message}.`}
          <div className="flex gap-1.5">
            <button
              className="bg-primary text-primary border-tertiary rounded-md border px-2.5 py-1 font-medium"
              onClick={() => apply(pendingMode)}
              type="button"
            >
              Confirm
            </button>
            <button
              className="text-secondary hover:text-primary rounded-md px-2.5 py-1"
              onClick={() => setPending(null)}
              type="button"
            >
              Cancel
            </button>
          </div>
        </div>
      )}
    </div>
  )
}

function losses(
  params: Record<string, unknown>,
  mode: ConditionMode,
  outgoingPorts: number[],
): string {
  const { droppedCases, droppedLabel, mapping } = switchMode(params, mode)
  const connections = outgoingPorts.filter(
    (port) => typeof mapping[port] !== 'number',
  ).length
  return listed([
    ...(droppedLabel ? [`the label ${droppedLabel}`] : []),
    ...(droppedCases > 0
      ? [plural(droppedCases, { one: '# case', other: '# cases' })]
      : []),
    ...(connections > 0
      ? [plural(connections, { one: '# connection', other: '# connections' })]
      : []),
  ])
}

function optionLabel(
  options: { label: string; value: string }[],
  value: string,
): string {
  return options.find((option) => option.value === value)?.label ?? value
}
