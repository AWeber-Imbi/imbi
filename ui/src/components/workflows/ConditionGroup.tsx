import { useState } from 'react'

import { Plus, X } from 'lucide-react'

import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { cn } from '@/lib/utils'

import {
  type Condition,
  type ConditionCase,
  conditionWarnings,
  isUnary,
  matchOf,
  MAX_CONDITIONS,
} from './conditions'
import { TemplateInput } from './ReferencePicker'
import type { ReferenceGroup } from './references'
import { SelectField } from './SelectField'

export type ConditionGroupValue = Pick<ConditionCase, 'conditions' | 'match'>

export function ConditionGroup({
  id,
  label,
  onChange,
  operators,
  references,
  rowLabel = 'Condition',
  value,
}: {
  id: string
  label: string
  onChange: (value: ConditionGroupValue) => void
  operators: { label: string; value: string }[]
  references: ReferenceGroup[]
  rowLabel?: string
  value: ConditionGroupValue
}) {
  const { conditions } = value
  const [keys, setKeys] = useState(() =>
    conditions.map(() => crypto.randomUUID()),
  )
  const setConditions = (next: Condition[]) =>
    onChange({ ...value, conditions: next })
  const replace = (index: number, row: Condition) =>
    setConditions(
      conditions.map((other, position) => (position === index ? row : other)),
    )
  const remove = (index: number) => {
    setKeys(keys.filter((_, position) => position !== index))
    setConditions(conditions.filter((_, position) => position !== index))
  }
  const add = () => {
    setKeys([...keys, crypto.randomUUID()])
    setConditions([...conditions, { a: '', b: '', operator: 'equals' }])
  }
  return (
    <div
      aria-label={label}
      className="flex flex-col gap-2"
      id={id}
      role="group"
    >
      <div className="text-secondary flex items-center gap-2 text-xs">
        Match
        <SegmentedControl
          ariaLabel={`${label} match`}
          onValueChange={(match) =>
            onChange({ ...value, match: matchOf(match) })
          }
          value={value.match}
        >
          <SegmentedControlItem value="all">All</SegmentedControlItem>
          <SegmentedControlItem value="any">Any</SegmentedControlItem>
        </SegmentedControl>
      </div>
      {conditions.map((row, index) => (
        <ConditionRow
          id={`${id}-${index}`}
          key={keys[index] ?? index}
          label={`${rowLabel} ${index + 1}`}
          onChange={(next) => replace(index, next)}
          onRemove={() => remove(index)}
          operators={operators}
          references={references}
          row={row}
        />
      ))}
      {conditions.length < MAX_CONDITIONS && (
        <button
          className="border-input text-secondary hover:border-amber-border hover:text-primary flex h-8.5 items-center justify-center gap-1.5 rounded-md border border-dashed text-sm"
          onClick={add}
          type="button"
        >
          <Plus className="size-3.5" />
          Add condition
        </button>
      )}
    </div>
  )
}

function ConditionRow({
  id,
  label,
  onChange,
  onRemove,
  operators,
  references,
  row,
}: {
  id: string
  label: string
  onChange: (row: Condition) => void
  onRemove: () => void
  operators: { label: string; value: string }[]
  references: ReferenceGroup[]
  row: Condition
}) {
  const [json] = useState(() => ({ a: isJson(row.a), b: isJson(row.b) }))
  const warnings = conditionWarnings(row, references)
  return (
    <div
      className={cn(
        'flex flex-col gap-2 rounded-md border p-2',
        warnings.length > 0 ? 'border-danger' : 'border-tertiary',
      )}
    >
      <label className="sr-only" htmlFor={`${id}-a`}>
        {`${label} value`}
      </label>
      <TemplateInput
        groups={references}
        id={`${id}-a`}
        multiline={false}
        onChange={(a) => onChange({ ...row, a: fromText(json.a, a) })}
        value={text(row.a)}
      />
      <div className="flex items-center gap-1.5">
        <div className="min-w-0 flex-1">
          <SelectField
            id={`${id}-operator`}
            label={`${label} operator`}
            onChange={(operator) => onChange(withOperator(row, operator))}
            options={operators}
            value={row.operator}
          />
        </div>
        <button
          aria-label={`Remove ${label.toLowerCase()}`}
          className="text-secondary hover:bg-secondary flex size-7 shrink-0 items-center justify-center rounded-md"
          onClick={onRemove}
          type="button"
        >
          <X className="size-3.5" />
        </button>
      </div>
      {!isUnary(row.operator) && (
        <>
          <label className="sr-only" htmlFor={`${id}-b`}>
            {`${label} compared value`}
          </label>
          <TemplateInput
            groups={references}
            id={`${id}-b`}
            multiline={false}
            onChange={(b) => onChange({ ...row, b: fromText(json.b, b) })}
            value={text(row.b)}
          />
        </>
      )}
      {warnings.map((warning) => (
        <p className="text-danger text-xs" key={warning}>
          {warning}
        </p>
      ))}
    </div>
  )
}

function fromText(json: boolean, next: string): unknown {
  if (!json) return next
  try {
    return JSON.parse(next)
  } catch {
    return next
  }
}

function isJson(value: unknown): boolean {
  return value !== undefined && value !== null && typeof value !== 'string'
}

function text(value: unknown): string {
  if (value === undefined || value === null) return ''
  return typeof value === 'string' ? value : JSON.stringify(value)
}

function withOperator(row: Condition, operator: string): Condition {
  if (isUnary(operator)) return { a: row.a, operator }
  return { a: row.a, b: row.b ?? '', operator }
}
