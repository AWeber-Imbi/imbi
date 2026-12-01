import { useEffect, useRef } from 'react'

import { TemplateInput } from './ReferencePicker'
import type { ReferenceGroup } from './references'
import { type ManualInput, manualTrigger } from './runs'
import { useWorkflowList, useWorkflowVersion } from './workflowQueries'

const CLEARED_BY_REMOVAL = new Set<ManualInput['type']>(['boolean', 'number'])

export function WorkflowInputsField({
  id,
  label,
  onChange,
  orgSlug,
  references,
  target,
  trigger,
  value,
}: {
  id: string
  label: string
  onChange: (value: Record<string, unknown>) => void
  orgSlug: string
  references: ReferenceGroup[]
  target: string
  trigger: null | string
  value: Record<string, unknown>
}) {
  const workflows = useWorkflowList(orgSlug)
  const summary = workflows.data?.find((workflow) => workflow.slug === target)
  const version = useWorkflowVersion(
    orgSlug,
    target || undefined,
    summary?.status === 'active' ? summary.active_version : null,
  )
  const manualCount =
    version.data?.graph.nodes.filter((node) => node.type === 'manual').length ??
    0
  const ambiguous = !trigger && manualCount > 1
  const inputs =
    version.data && !ambiguous
      ? (manualTrigger(version.data.graph, trigger)?.inputs ?? null)
      : null

  const selection = `${target}\n${trigger ?? ''}`
  const loadedFor = useRef(selection)
  useEffect(() => {
    if (!inputs || loadedFor.current === selection) return
    loadedFor.current = selection
    const names = new Set(inputs.map((input) => input.name))
    if (Object.keys(value).every((name) => names.has(name))) return
    onChange(
      Object.fromEntries(
        Object.entries(value).filter(([name]) => names.has(name)),
      ),
    )
  }, [inputs, onChange, selection, value])

  const hint = (text: string) => (
    <p className="text-secondary text-xs" id={id}>
      {text}
    </p>
  )
  if (!target) return hint('Choose a workflow to fill in its inputs.')
  if (workflows.isError || version.isError) {
    return hint('Could not load the inputs of this workflow.')
  }
  if (workflows.isLoading || version.isLoading) {
    return hint('Loading inputs…')
  }
  if (!summary) return hint(`Workflow ${target} was not found.`)
  if (!version.data) return hint(`Workflow ${target} is not active.`)
  if (ambiguous) {
    return hint(
      `Workflow ${target} has more than one manual trigger. Set Trigger to the one to run.`,
    )
  }
  if (!inputs) {
    return hint(
      trigger
        ? `Workflow ${target} has no manual trigger ${trigger}.`
        : `Workflow ${target} has no manual trigger.`,
    )
  }
  if (inputs.length === 0) return hint('This workflow takes no inputs.')
  return (
    <div
      aria-label={label}
      className="flex flex-col gap-2"
      id={id}
      role="group"
    >
      {inputs.map((input) => {
        const current = value[input.name]
        return (
          <div className="flex items-center gap-1.5" key={input.name}>
            <div className="flex w-32 shrink-0 flex-col">
              <label
                className="truncate font-mono text-xs"
                htmlFor={`${id}-${input.name}`}
              >
                {input.name}
              </label>
              <span className="text-tertiary text-xs">{input.type}</span>
            </div>
            <div className="min-w-0 flex-1">
              <TemplateInput
                groups={references}
                id={`${id}-${input.name}`}
                multiline={false}
                onChange={(text) => onChange(withInput(value, input, text))}
                value={
                  current === undefined
                    ? ''
                    : typeof current === 'string'
                      ? current
                      : JSON.stringify(current)
                }
              />
            </div>
          </div>
        )
      })}
    </div>
  )
}

function withInput(
  value: Record<string, unknown>,
  input: ManualInput,
  text: string,
): Record<string, unknown> {
  const { [input.name]: _previous, ...rest } = value
  return text === '' && CLEARED_BY_REMOVAL.has(input.type)
    ? rest
    : { ...rest, [input.name]: text }
}
