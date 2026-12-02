import { type ReactNode, useState } from 'react'

import { ArrowDown, ArrowUp, Plus, X } from 'lucide-react'

import { Input } from '@/components/ui/input'
import { cn } from '@/lib/utils'

import { ConditionGroup } from './ConditionGroup'
import {
  addCase,
  caseName,
  casesOf,
  type ConditionCase,
  duplicateCaseNames,
  matchOf,
  MAX_CASES,
  MAX_LABEL_LENGTH,
  moveCase,
  NO_MATCH,
  type PortChange,
  removalLosses,
  removeCase,
} from './conditions'
import type { ReferenceGroup } from './references'

interface PendingRemoval {
  index: number
  params: Record<string, unknown>
}

export function CasesField({
  id,
  label,
  onChange,
  onPortsChange,
  operators,
  outgoingPorts,
  params,
  references,
}: {
  id: string
  label: string
  onChange: (cases: ConditionCase[]) => void
  onPortsChange: (
    params: Record<string, unknown>,
    mapping: (null | number)[],
  ) => void
  operators: { label: string; value: string }[]
  outgoingPorts: number[]
  params: Record<string, unknown>
  references: ReferenceGroup[]
}) {
  const cases = casesOf(params)
  const [keys, setKeys] = useState(() => cases.map(() => crypto.randomUUID()))
  const [pending, setPending] = useState<null | PendingRemoval>(null)
  const pendingIndex = pending?.params === params ? pending.index : null
  const duplicates = duplicateCaseNames(cases)
  const apply = (change: PortChange, nextKeys: typeof keys) => {
    setKeys(nextKeys)
    onPortsChange(change.params, change.mapping)
  }
  const losses = (index: number) =>
    removalLosses(
      cases[index],
      outgoingPorts.filter((port) => port === index).length,
    )
  const remove = (index: number) => {
    setPending(null)
    apply(
      removeCase(params, index),
      keys.filter((_, position) => position !== index),
    )
  }
  const requestRemoval = (index: number) => {
    if (losses(index)) setPending({ index, params })
    else remove(index)
  }
  const replace = (index: number, patch: Partial<ConditionCase>) =>
    onChange(
      cases.map((other, position) =>
        position === index ? { ...other, ...patch } : other,
      ),
    )
  const move = (from: number, to: number) => {
    const nextKeys = [...keys]
    nextKeys.splice(to, 0, ...nextKeys.splice(from, 1))
    apply(moveCase(params, from, to), nextKeys)
  }
  return (
    <div
      aria-label={label}
      className="flex flex-col gap-2"
      id={id}
      role="group"
    >
      {cases.map((conditionCase, index) => (
        <CaseCard
          conditionCase={conditionCase}
          count={cases.length}
          duplicate={duplicates.has(index)}
          id={`${id}-${index}`}
          index={index}
          key={keys[index] ?? index}
          onChange={(patch) => replace(index, patch)}
          onMove={(to) => move(index, to)}
          onRemove={() => requestRemoval(index)}
          operators={operators}
          references={references}
          removal={
            pendingIndex === index && (
              <RemovalConfirmation
                message={`Removing ${caseName(conditionCase, index)} removes ${losses(index)}.`}
                onCancel={() => setPending(null)}
                onConfirm={() => remove(index)}
              />
            )
          }
        />
      ))}
      <button
        className="border-input text-secondary hover:border-amber-border hover:text-primary flex h-8.5 items-center justify-center gap-1.5 rounded-md border border-dashed text-sm disabled:opacity-50"
        disabled={cases.length >= MAX_CASES}
        onClick={() => apply(addCase(params), [...keys, crypto.randomUUID()])}
        type="button"
      >
        <Plus className="size-3.5" />
        Add case
      </button>
      <div className="border-tertiary flex flex-col gap-0.5 rounded-md border border-dashed p-2">
        <span className="text-sm font-medium">{NO_MATCH}</span>
        <span className="text-tertiary text-xs">Taken when no case holds.</span>
      </div>
    </div>
  )
}

function CaseButton({
  children,
  disabled,
  label,
  onClick,
}: {
  children: ReactNode
  disabled: boolean
  label: string
  onClick: () => void
}) {
  return (
    <button
      aria-label={label}
      className="text-secondary hover:bg-secondary flex size-7 shrink-0 items-center justify-center rounded-md disabled:opacity-40"
      disabled={disabled}
      onClick={onClick}
      title={label}
      type="button"
    >
      {children}
    </button>
  )
}

function CaseCard({
  conditionCase,
  count,
  duplicate,
  id,
  index,
  onChange,
  onMove,
  onRemove,
  operators,
  references,
  removal,
}: {
  conditionCase: ConditionCase
  count: number
  duplicate: boolean
  id: string
  index: number
  onChange: (patch: Partial<ConditionCase>) => void
  onMove: (to: number) => void
  onRemove: () => void
  operators: { label: string; value: string }[]
  references: ReferenceGroup[]
  removal: ReactNode
}) {
  const name = `Case ${index + 1}`
  const portName = caseName(conditionCase, index)
  return (
    <div
      className={cn(
        'flex flex-col gap-2 rounded-md border p-2',
        duplicate ? 'border-danger' : 'border-tertiary',
      )}
    >
      <div className="flex items-center gap-1">
        <Input
          aria-label={`${name} label`}
          className="h-8.5 min-w-0 flex-1"
          maxLength={MAX_LABEL_LENGTH}
          onChange={(event) => onChange({ label: event.target.value || null })}
          placeholder={name}
          value={conditionCase.label ?? ''}
        />
        <CaseButton
          disabled={index === 0}
          label={`Move ${name.toLowerCase()} up`}
          onClick={() => onMove(index - 1)}
        >
          <ArrowUp className="size-3.5" />
        </CaseButton>
        <CaseButton
          disabled={index === count - 1}
          label={`Move ${name.toLowerCase()} down`}
          onClick={() => onMove(index + 1)}
        >
          <ArrowDown className="size-3.5" />
        </CaseButton>
        <CaseButton
          disabled={count === 1}
          label={`Remove ${name.toLowerCase()}`}
          onClick={onRemove}
        >
          <X className="size-3.5" />
        </CaseButton>
      </div>
      {removal}
      {duplicate && (
        <p className="text-danger text-xs">
          {portName === NO_MATCH
            ? `${NO_MATCH} is the port when no case holds. Use another label.`
            : `Another case is also named ${portName}.`}
        </p>
      )}
      <ConditionGroup
        id={`${id}-conditions`}
        label={`${name} conditions`}
        onChange={onChange}
        operators={operators}
        references={references}
        rowLabel={`${name} condition`}
        value={{
          conditions: Array.isArray(conditionCase.conditions)
            ? conditionCase.conditions
            : [],
          match: matchOf(conditionCase.match),
        }}
      />
    </div>
  )
}

function RemovalConfirmation({
  message,
  onCancel,
  onConfirm,
}: {
  message: string
  onCancel: () => void
  onConfirm: () => void
}) {
  return (
    <div
      className="bg-amber-bg text-amber-text flex flex-col gap-2 rounded-md px-2.5 py-2 text-xs"
      role="alert"
    >
      {message}
      <div className="flex gap-1.5">
        <button
          className="bg-primary text-primary border-tertiary rounded-md border px-2.5 py-1 font-medium"
          onClick={onConfirm}
          type="button"
        >
          Remove
        </button>
        <button
          className="text-secondary hover:text-primary rounded-md px-2.5 py-1"
          onClick={onCancel}
          type="button"
        >
          Cancel
        </button>
      </div>
    </div>
  )
}
