import { Combobox, type ComboboxOption } from '@/components/ui/combobox'

import type { WorkflowNode } from './types'
import { useActiveVersion } from './workflowQueries'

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
  const loading = workflows.isLoading || version.isLoading
  const triggers = triggerOptions(version.data?.graph.nodes ?? [])
  const kept =
    value && !triggers.some((option) => option.value === value)
      ? [{ label: value, value }]
      : []
  const ready = !!target && !loading
  return (
    <Combobox
      disabled={!ready}
      id={id}
      onChange={(next) => onChange(next || null)}
      options={
        ready ? [{ label: 'None', value: '' }, ...triggers, ...kept] : kept
      }
      placeholder={
        !target ? 'Choose a workflow first' : loading ? 'Loading…' : 'Choose…'
      }
      value={value}
    />
  )
}

function triggerOptions(nodes: WorkflowNode[]): ComboboxOption[] {
  const manual = nodes.filter((node) => node.type === 'manual')
  return manual.map((node) => ({
    label: manual.some((other) => other !== node && other.title === node.title)
      ? `${node.title} (${node.key})`
      : node.title || node.id,
    value: node.id,
  }))
}
