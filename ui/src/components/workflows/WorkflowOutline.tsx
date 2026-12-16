import { type ReactNode, useEffect, useRef } from 'react'

import { AlertTriangle, ChevronRight, Plus } from 'lucide-react'

import { IconTooltip } from '@/components/ui/tooltip'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'

import type { AddTarget } from './AddStepDialog'
import { portsOf, type StepTypes } from './graph'
import {
  type Branch,
  firstLink,
  type Flow,
  type Item,
  type NodeSummary,
  stepsOf,
  stepTypeLabel,
} from './outline'
import { StepTile, Token } from './StepTile'
import type { WorkflowNode } from './types'

interface OutlineProps {
  /** The keys of the collapsed flows and branches. */
  collapsed: ReadonlySet<string>
  flows: Flow[]
  onAdd: (target: AddTarget) => void
  onSelect: (id: string) => void
  onToggle: (key: string) => void
  readOnly: boolean
  selectedId: null | string
  summaries: Record<string, NodeSummary>
  types: StepTypes
}

/** The workflow as a list: the entry points, then the steps of each
 * flow. A branch indents below its step. */
export function Outline(props: OutlineProps) {
  const { flows, onAdd, readOnly, selectedId } = props
  const ref = useRef<HTMLDivElement>(null)
  useEffect(() => {
    if (!selectedId) return
    ref.current
      ?.querySelector(`[data-step-id="${CSS.escape(selectedId)}"]`)
      ?.scrollIntoView?.({ block: 'nearest' })
  }, [selectedId])

  const entries = new Map<string, { flows: string[]; node: WorkflowNode }>()
  for (const flow of flows) {
    for (const node of flow.triggers) {
      const entry = entries.get(node.id) ?? { flows: [], node }
      if (flow.items.length > 0) entry.flows.push(flow.title)
      entries.set(node.id, entry)
    }
  }

  return (
    <div className="bg-tertiary min-h-0 flex-1 overflow-auto p-6" ref={ref}>
      <div className="flex max-w-190 flex-col gap-6">
        <section aria-label="Starts when" className="flex flex-col gap-2">
          <Heading
            note={
              entries.size > 1
                ? `any of ${entries.size} entry points`
                : undefined
            }
          >
            Starts when
          </Heading>
          <div className="divide-tertiary border-secondary bg-primary divide-y overflow-hidden rounded-xl border">
            {[...entries.values()].map(({ flows: into, node }) => (
              <EntryRow {...props} into={into} key={node.id} node={node} />
            ))}
            {!readOnly && (
              <button
                className="text-secondary hover:bg-secondary flex w-full items-center gap-2 px-3 py-2.5 text-xs"
                onClick={() => onAdd({ kind: 'trigger' })}
                type="button"
              >
                <Plus className="size-4" />
                Add entry point
              </button>
            )}
            {readOnly && entries.size === 0 && (
              <p className="text-tertiary px-3 py-2.5 text-sm">
                This workflow has no entry point.
              </p>
            )}
          </div>
        </section>
        {flows.map((flow) => (
          <FlowSection {...props} flow={flow} key={flow.id} />
        ))}
      </div>
    </div>
  )
}

function AddStepRow({ onClick }: { onClick: () => void }) {
  return (
    <button
      className="border-primary text-tertiary hover:bg-primary hover:text-primary flex h-9 items-center gap-2 rounded-lg border border-dashed px-3 text-xs"
      onClick={onClick}
      type="button"
    >
      <Plus className="size-4" />
      Add step
    </button>
  )
}

function BranchView({ branch, ...props }: OutlineProps & { branch: Branch }) {
  const { collapsed, onToggle } = props
  // A link is already one line.
  const canCollapse = stepsOf(branch.items).length > 0
  const open = !canCollapse || !collapsed.has(branch.key)
  const pill =
    'text-chip bg-secondary text-secondary self-start rounded-md px-2 leading-5.5'
  return (
    <>
      {canCollapse ? (
        <button
          aria-expanded={open}
          className={`${pill} hover:text-primary`}
          onClick={() => onToggle(branch.key)}
          type="button"
        >
          {branch.label}
        </button>
      ) : (
        <span className={pill}>{branch.label}</span>
      )}
      {open ? (
        <Items {...props} items={branch.items} />
      ) : (
        <CollapsedRow
          items={branch.items}
          onClick={() => onToggle(branch.key)}
        />
      )}
    </>
  )
}

function CollapsedRow({
  items,
  onClick,
}: {
  items: Item[]
  onClick: () => void
}) {
  const steps = stepsOf(items)
  const link = firstLink(items)
  const count = plural(steps.length, { one: '# step', other: '# steps' })
  return (
    <button
      aria-expanded={false}
      className={cn(ROW, 'text-secondary')}
      onClick={onClick}
      type="button"
    >
      <ChevronRight className="size-4 shrink-0" />
      <span className="min-w-0 truncate">
        {link
          ? `${count}, then continues at`
          : `${count}: ${steps.map((s) => s.title).join(', ')}`}
      </span>
      {link && <Token>{link.title}</Token>}
      <RowType>Collapsed</RowType>
    </button>
  )
}

function EntryRow({
  into,
  node,
  onSelect,
  selectedId,
  summaries,
  types,
}: OutlineProps & { into: string[]; node: WorkflowNode }) {
  const summary = summaries[node.id]
  const label = types[node.type]?.label ?? node.type
  return (
    <button
      aria-pressed={selectedId === node.id}
      className={cn(
        'flex w-full items-center gap-2.5 px-3 py-2.5 text-left',
        selectedId === node.id ? 'bg-amber-bg/40' : 'hover:bg-secondary',
      )}
      data-step-id={node.id}
      onClick={() => onSelect(node.id)}
      type="button"
    >
      <StepTile step={node.type} type={types[node.type]} />
      <span className="flex min-w-0 flex-1 flex-col">
        <span className="truncate text-sm font-medium">{node.title}</span>
        <span className="text-tertiary truncate text-xs">
          {[
            label === node.title ? '' : label,
            summary?.tone === 'normal' ? summary.text : '',
          ]
            .filter(Boolean)
            .join(' · ')}
        </span>
      </span>
      <IssueMark summary={summary} />
      <span className="bg-secondary text-chip text-secondary shrink-0 rounded-md px-2 leading-5.5">
        {into.join(', ') || 'Starts nothing'}
      </span>
    </button>
  )
}

function FlowSection({ flow, ...props }: OutlineProps & { flow: Flow }) {
  const { collapsed, onAdd, onToggle, readOnly } = props
  const open = !collapsed.has(flow.id) || flow.items.length === 0
  return (
    <section aria-label={flow.title} className="flex flex-col gap-2">
      <Heading
        note={
          flow.triggers.length > 0
            ? `from ${flow.triggers.map((t) => t.title).join(' and ')}`
            : 'no entry point leads to these steps'
        }
        onClick={flow.items.length > 0 ? () => onToggle(flow.id) : undefined}
        open={open}
      >
        {flow.title}
      </Heading>
      {!open ? (
        <CollapsedRow items={flow.items} onClick={() => onToggle(flow.id)} />
      ) : flow.items.length > 0 ? (
        <Items {...props} items={flow.items} />
      ) : readOnly ? null : (
        <AddStepRow
          onClick={() =>
            onAdd({ kind: 'after', port: 0, source: flow.triggers[0].id })
          }
        />
      )}
    </section>
  )
}

function Heading({
  children,
  note,
  onClick,
  open,
}: {
  children: ReactNode
  note?: string
  onClick?: () => void
  open?: boolean
}) {
  const overline = 'text-overline text-tertiary shrink-0 uppercase'
  return (
    <div className="flex items-baseline gap-2">
      <h2 className={overline}>
        {onClick ? (
          <button
            aria-expanded={open}
            className="hover:text-primary uppercase"
            onClick={onClick}
            type="button"
          >
            {children}
          </button>
        ) : (
          children
        )}
      </h2>
      {note && <span className="text-chip text-tertiary truncate">{note}</span>}
    </div>
  )
}

function IssueMark({ summary }: { summary: NodeSummary | undefined }) {
  if (!summary || summary.tone === 'normal') return null
  return (
    <IconTooltip label={summary.text}>
      <AlertTriangle
        aria-label={summary.text}
        className={cn(
          'size-4 shrink-0',
          summary.tone === 'danger' ? 'text-danger' : 'text-amber-text-mid',
        )}
        role="img"
      />
    </IconTooltip>
  )
}

function Items({ items, ...props }: OutlineProps & { items: Item[] }) {
  const { onAdd, onSelect, readOnly, types } = props
  return items.map((item, i) => {
    if (item.kind === 'link') {
      return (
        <button
          className={cn(ROW, 'text-secondary')}
          key={`link-${item.node.id}`}
          onClick={() => onSelect(item.node.id)}
          type="button"
        >
          Continues at
          <Token>{item.node.title}</Token>
        </button>
      )
    }
    const { branches, node } = item
    const ports = portsOf(node, types)
    const next = items[i + 1]
    const last =
      (!next || (next.kind === 'step' && next.starts)) &&
      branches.length === 0 &&
      ports.length > 0
    return (
      <div className="flex min-w-0 flex-col gap-2" key={node.id}>
        <StepRow {...props} node={node} />
        {branches.length > 0 && (
          // One way on stays at the same level, so a long chain of steps
          // does not move to the right.
          <div
            className={cn(
              'flex min-w-0 flex-col gap-2',
              branches.length > 1 && 'ml-3.25 border-l border-primary pl-5',
            )}
          >
            {branches.map((branch) => (
              <BranchView {...props} branch={branch} key={branch.key} />
            ))}
          </div>
        )}
        {last && !readOnly && (
          <AddStepRow
            onClick={() => onAdd({ kind: 'after', port: 0, source: node.id })}
          />
        )}
      </div>
    )
  })
}

function RowType({ children }: { children: ReactNode }) {
  return (
    <span className="text-chip text-tertiary ml-auto shrink-0 pl-2 font-normal whitespace-nowrap">
      {children}
    </span>
  )
}

function StepRow({
  node,
  onSelect,
  selectedId,
  summaries,
  types,
}: OutlineProps & { node: WorkflowNode }) {
  const selected = selectedId === node.id
  const summary = summaries[node.id]
  return (
    <button
      aria-pressed={selected}
      className={cn(
        ROW,
        'font-medium',
        selected && 'border-amber-border bg-amber-bg/40 hover:bg-amber-bg/40',
        !selected && summary?.tone === 'danger' && 'border-danger',
      )}
      data-step-id={node.id}
      onClick={() => onSelect(node.id)}
      type="button"
    >
      <StepTile step={node.type} type={types[node.type]} />
      <span className="min-w-0 truncate">{node.title}</span>
      <IssueMark summary={summary} />
      <RowType>{stepTypeLabel(node, types, summary)}</RowType>
    </button>
  )
}

const ROW =
  'border-secondary bg-primary hover:bg-secondary flex min-h-11.5 w-full min-w-0 items-center gap-2.5 rounded-lg border px-3 text-left text-sm transition-colors'
