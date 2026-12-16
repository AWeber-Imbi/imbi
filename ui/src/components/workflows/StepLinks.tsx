import { ArrowRight, MoreHorizontal, Plus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { plural } from '@/lib/plural'

import type { AddTarget } from './AddStepDialog'
import { isSinglePort, portsOf, type StepTypes } from './graph'
import { connectTargets } from './outline'
import type { ReferenceGroup } from './references'
import { Token } from './StepTile'
import type { WorkflowEdge, WorkflowGraph, WorkflowNode } from './types'

interface OutputRow {
  /** The index of the connection; undefined: the output ends the run. */
  index: number | undefined
  label: string
  port: number
  target: undefined | WorkflowNode
}

/** Where each output of a step goes, with the controls to change it. */
export function StepOutputs({
  graph,
  node,
  onAdd,
  onConnect,
  onDisconnect,
  onSelect,
  readOnly,
  types,
}: {
  graph: WorkflowGraph
  node: WorkflowNode
  onAdd: (target: AddTarget) => void
  onConnect: (edge: WorkflowEdge) => void
  onDisconnect: (edgeIndex: number) => void
  onSelect: (id: string) => void
  readOnly: boolean
  types: StepTypes
}) {
  const ports = portsOf(node, types)
  const single = isSinglePort(ports)
  const byId = new Map(graph.nodes.map((n) => [n.id, n]))
  const rows = ports.flatMap((name, port): OutputRow[] => {
    const label = single ? 'Next' : name
    const edges = graph.edges.flatMap((edge, index) => {
      const target = byId.get(edge.target)
      return edge.source === node.id && edge.port === port && target
        ? [{ index, label, port, target }]
        : []
    })
    return edges.length > 0
      ? edges
      : [{ index: undefined, label, port, target: undefined }]
  })
  const open = rows.filter((r) => !r.target).length
  return (
    <section aria-label="Then" className="flex flex-col gap-1.5">
      <h3 className="text-sm font-medium">Then</h3>
      <div className="divide-tertiary border-secondary divide-y overflow-hidden rounded-xl border">
        {rows.map(({ index, label, port, target }) => (
          <div
            className="flex min-h-11 items-center gap-2.5 px-3 py-1.5 text-sm"
            key={`${port}:${target?.id ?? ''}`}
          >
            <span className="text-secondary w-24 shrink-0 truncate">
              {label}
            </span>
            <ArrowRight aria-hidden className="text-tertiary size-4 shrink-0" />
            {target ? (
              <button
                className="flex min-w-0 flex-1 items-center gap-2 text-left hover:underline"
                onClick={() => onSelect(target.id)}
                type="button"
              >
                <span className="truncate font-medium">{target.title}</span>
                <span className="text-chip text-tertiary ml-auto shrink-0">
                  {types[target.type]?.label ?? target.type}
                </span>
              </button>
            ) : (
              <span className="text-tertiary flex-1">The run ends here</span>
            )}
            {!readOnly && (
              <OutputMenu
                label={label}
                onAdd={() =>
                  onAdd({
                    edgeIndex: index,
                    kind: 'after',
                    port,
                    source: node.id,
                  })
                }
                onConnect={(id) =>
                  onConnect({ port, source: node.id, target: id })
                }
                onDisconnect={
                  index === undefined ? undefined : () => onDisconnect(index)
                }
                targets={connectTargets(graph, types, node.id, port)}
              />
            )}
          </div>
        ))}
        <p className="text-tertiary px-3 py-2.5 text-xs">
          {open === 0
            ? 'Every output of this step is handled.'
            : plural(open, {
                one: 'The run ends at # output of this step.',
                other: 'The run ends at # outputs of this step.',
              })}
        </p>
      </div>
    </section>
  )
}

/** The steps that the params of a step read, and how many values. */
export function StepSources({
  onSelect,
  sources,
}: {
  onSelect: (id: string) => void
  sources: { count: number; group: ReferenceGroup; id: string | undefined }[]
}) {
  if (sources.length === 0) return null
  return (
    <section aria-label="Uses values from" className="flex flex-col gap-1.5">
      <h3 className="text-sm font-medium">Uses values from</h3>
      <div className="flex flex-wrap gap-1.5">
        {sources.map(({ count, group, id }) => {
          const text = `${group.title} · ${plural(count, { one: '# value', other: '# values' })}`
          return id ? (
            <button
              className="max-w-full hover:underline"
              key={group.key}
              onClick={() => onSelect(id)}
              type="button"
            >
              <Token>{text}</Token>
            </button>
          ) : (
            <Token key={group.key}>{text}</Token>
          )
        })}
      </div>
    </section>
  )
}

function OutputMenu({
  label,
  onAdd,
  onConnect,
  onDisconnect,
  targets,
}: {
  label: string
  onAdd: () => void
  onConnect: (id: string) => void
  onDisconnect: (() => void) | undefined
  targets: WorkflowNode[]
}) {
  return (
    <DropdownMenu>
      <DropdownMenuTrigger asChild>
        <Button aria-label={`Change ${label}`} size="sm" variant="ghost">
          {onDisconnect ? <MoreHorizontal /> : <Plus />}
        </Button>
      </DropdownMenuTrigger>
      <DropdownMenuContent
        align="end"
        className="max-h-80 w-72 overflow-y-auto"
      >
        <DropdownMenuItem onSelect={onAdd}>
          {onDisconnect ? 'Insert a step here' : 'Add step'}
        </DropdownMenuItem>
        {onDisconnect && (
          <DropdownMenuItem onSelect={onDisconnect}>
            Remove the connection
          </DropdownMenuItem>
        )}
        {targets.length > 0 && (
          <>
            <DropdownMenuSeparator />
            <DropdownMenuLabel>
              {onDisconnect ? 'Also continue at' : 'Continue at'}
            </DropdownMenuLabel>
            {targets.map((t) => (
              <DropdownMenuItem key={t.id} onSelect={() => onConnect(t.id)}>
                <span className="truncate">{t.title}</span>
              </DropdownMenuItem>
            ))}
          </>
        )}
      </DropdownMenuContent>
    </DropdownMenu>
  )
}
