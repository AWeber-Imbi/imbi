import { Combobox, type ComboboxOption } from '@/components/ui/combobox'

import type { WorkflowNode } from './types'
import { useActiveVersion } from './workflowQueries'

const NONE = 'None'

export function WorkflowTriggerField({
  id,
  onChange,
  orgSlug,
  target,
  value,
}: {
  id: string
  onChange: (value: null | string) => void
  orgSlug: string
  target: string
  value: string
}) {
  const { version, workflows } = useActiveVersion(orgSlug, target)
  const failed = workflows.isError || version.isError
  const loading = workflows.isLoading || version.isLoading
  const ready = !failed && !!version.data
  const manual =
    version.data?.graph.nodes.filter((node) => node.type === 'manual') ?? []
  const stale =
    value && !manual.some((node) => node.id === value) ? [value] : []
  return (
    <Combobox
      disabled={!ready}
      id={id}
      onChange={(next) => onChange(next || null)}
      options={
        ready
          ? [
              { label: NONE, value: '' },
              ...triggerOptions(manual, [NONE, ...stale]),
              ...stale.map((trigger) => ({ label: trigger, value: trigger })),
            ]
          : []
      }
      placeholder={
        !target
          ? 'Choose a workflow first'
          : failed
            ? 'Could not load the triggers'
            : loading
              ? 'Loading…'
              : 'No manual triggers to choose from'
      }
      value={value}
    />
  )
}

function triggerOptions(
  manual: WorkflowNode[],
  reserved: string[],
): ComboboxOption[] {
  const labels = manual.map((node) => node.title || node.id)
  return manual.map((node, index) => {
    const label = labels[index]
    const taken =
      reserved.includes(label) ||
      labels.filter((other) => other === label).length > 1
    return { label: taken ? `${label} (${node.key})` : label, value: node.id }
  })
}
