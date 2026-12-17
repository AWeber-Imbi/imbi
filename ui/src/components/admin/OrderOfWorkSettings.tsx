import { useId, useState } from 'react'

import { useMutation, useQueryClient } from '@tanstack/react-query'

import { updateOrganization } from '@/api/endpoints'
import { errorMessage } from '@/components/agents/taskQueries'
import { levelLabel, LEVELS } from '@/components/initiatives/initiativeData'
import { LevelPicker } from '@/components/initiatives/parts'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { Label } from '@/components/ui/label'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import type { Organization, PatchOperation } from '@/types'

type Targets = Required<NonNullable<Organization['stage_targets']>>
type Weights = NonNullable<Organization['initiative_weights']>

const STAGES = [
  ['answer', 'Answer'],
  ['review', 'Review'],
  ['ship', 'Ship'],
  ['go_no_go', 'Go / no-go'],
] as const

/** How the order of work shares starts, and the targets of To do. */
export function OrderOfWorkSettings() {
  const { selectedOrganization: org } = useOrganization()
  const { initiative_weights: weights, stage_targets: targets } = org ?? {}
  // The API fills both, so without them there is nothing to show.
  if (!org || !weights || !targets?.by_level) return null
  return (
    <Form
      // Keyed on the saved values, so that the form starts again from them.
      key={JSON.stringify([weights, targets])}
      orgSlug={org.slug}
      savedTargets={targets as Targets}
      savedWeights={weights}
    />
  )
}

function Form({
  orgSlug,
  savedTargets,
  savedWeights,
}: {
  orgSlug: string
  savedTargets: Targets
  savedWeights: Weights
}) {
  const queryClient = useQueryClient()
  const canUpdate = useHasPermission('organization:update', orgSlug)
  const canWeigh = useHasPermission('initiative:weights', orgSlug)
  const [weights, setWeights] = useState(savedWeights)
  const [targets, setTargets] = useState(savedTargets)
  const save = useMutation({
    mutationFn: (operations: PatchOperation[]) =>
      updateOrganization(orgSlug, operations),
    onSuccess: () =>
      queryClient.invalidateQueries({ queryKey: ['organizations'] }),
  })
  const operations: PatchOperation[] = [
    ['/initiative_weights', savedWeights, weights] as const,
    ['/stage_targets', savedTargets, targets] as const,
  ].flatMap(([path, from, to]) =>
    JSON.stringify(from) === JSON.stringify(to)
      ? []
      : [{ op: 'replace', path, value: to }],
  )
  const numbers = [
    weights.low,
    weights.medium,
    weights.high,
    ...Object.values(targets.by_level),
    ...STAGES.map(([key]) => targets[key]),
  ]
  const valid = numbers.every((n) => Number.isFinite(n) && n > 0)
  const disabled = !canUpdate || save.isPending
  const total = weights.low + weights.medium + weights.high
  return (
    <form
      className="max-w-3xl space-y-8"
      onSubmit={(e) => {
        e.preventDefault()
        if (valid && operations.length) save.mutate(operations)
      }}
    >
      <Section
        note="When more initiatives have ready work than Imbi can start, each one gets starts in proportion to the weight of its level."
        title="Weights"
      >
        <div className="grid grid-cols-3 gap-4">
          {LEVELS.map((level) => (
            <NumberField
              disabled={disabled || !canWeigh}
              hint={
                valid
                  ? `${Math.round((100 * weights[level]) / total)}% with one initiative at each level`
                  : undefined
              }
              key={level}
              label={levelLabel(level)}
              onChange={(n) => setWeights({ ...weights, [level]: n })}
              value={weights[level]}
            />
          ))}
        </div>
        <div className="space-y-1.5">
          <div className="text-sm text-secondary">
            Tickets with no initiative count as
          </div>
          <LevelPicker
            ariaLabel="Level of tickets with no initiative"
            disabled={disabled || !canWeigh}
            onChange={(level) =>
              setWeights({ ...weights, no_initiative: level })
            }
            value={weights.no_initiative}
          />
        </div>
      </Section>
      <Section
        note="The hours in which a person does each action of To do. After them, the ticket shows as late."
        title="To do targets"
      >
        <div className="grid grid-cols-2 gap-4 sm:grid-cols-4">
          {STAGES.map(([key, label]) => (
            <NumberField
              disabled={disabled}
              key={key}
              label={label}
              onChange={(n) => setTargets({ ...targets, [key]: n })}
              value={targets[key]}
              whole
            />
          ))}
        </div>
      </Section>
      <Section
        note="Imbi multiplies the target by the number of the initiative's level. A number below 1 makes the target shorter."
        title="Targets by level"
      >
        <div className="grid grid-cols-3 gap-4">
          {LEVELS.map((level) => (
            <NumberField
              disabled={disabled}
              key={level}
              label={levelLabel(level)}
              onChange={(n) =>
                setTargets({
                  ...targets,
                  by_level: { ...targets.by_level, [level]: n },
                })
              }
              value={targets.by_level[level]}
            />
          ))}
        </div>
      </Section>
      {save.error && <Alert variant="danger">{errorMessage(save.error)}</Alert>}
      <Button
        disabled={disabled || !valid || operations.length === 0}
        type="submit"
      >
        {save.isPending ? 'Saving…' : 'Save changes'}
      </Button>
    </form>
  )
}

function NumberField({
  disabled,
  hint,
  label,
  onChange,
  value,
  whole = false,
}: {
  disabled: boolean
  hint?: string
  label: string
  onChange: (value: number) => void
  value: number
  /** Only a whole number, 1 or more. */
  whole?: boolean
}) {
  const id = useId()
  return (
    <div className="space-y-1.5">
      <Label className="text-sm text-secondary" htmlFor={id}>
        {label}
      </Label>
      <Input
        disabled={disabled}
        id={id}
        min={whole ? 1 : 0}
        onChange={(e) => onChange(e.target.valueAsNumber)}
        step={whole ? 1 : 'any'}
        type="number"
        value={Number.isNaN(value) ? '' : value}
      />
      {hint && <p className="text-[12.5px] text-tertiary">{hint}</p>}
    </div>
  )
}

function Section({
  children,
  note,
  title,
}: {
  children: React.ReactNode
  note: string
  title: string
}) {
  return (
    <section className="space-y-3">
      <div>
        <h2 className="text-base font-medium text-primary">{title}</h2>
        <p className="mt-1 max-w-xl text-sm text-secondary">{note}</p>
      </div>
      {children}
    </section>
  )
}
