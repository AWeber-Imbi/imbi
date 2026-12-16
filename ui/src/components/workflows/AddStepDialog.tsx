import { type ReactNode, useState } from 'react'

import { Search } from 'lucide-react'

import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { cn } from '@/lib/utils'

import type { StepTypes } from './graph'
import { stepPath, suggestedTypes } from './outline'
import { purposeOf, PURPOSES } from './stepStyle'
import { StepTile } from './StepTile'
import type { StepType, WorkflowGraph } from './types'

/** Where a new step goes: an entry point, or after an output. With
 * `edgeIndex`, the step goes into that connection. */
export type AddTarget =
  | { edgeIndex?: number; kind: 'after'; port: number; source: string }
  | { kind: 'trigger' }

const SUGGESTED = 'Suggested here'
const ALL = 'All steps'

/** The step picker. It lists triggers for an entry point. */
export function AddStepDialog({
  graph,
  onClose,
  onPick,
  target,
  types,
}: {
  graph: WorkflowGraph
  onClose: () => void
  onPick: (type: StepType) => void
  target: AddTarget
  types: StepTypes
}) {
  const trigger = target.kind === 'trigger'
  const all = Object.values(types).filter((t) => t.trigger === trigger)
  const suggested = trigger ? [] : suggestedTypes(graph, types, target.source)
  const [group, setGroup] = useState(suggested.length > 0 ? SUGGESTED : ALL)
  const [query, setQuery] = useState('')
  const words = query.trim().toLowerCase().split(/\s+/).filter(Boolean)
  // A search looks in every group.
  const shown =
    words.length > 0
      ? all.filter((t) => {
          const text = `${t.label} ${t.description}`.toLowerCase()
          return words.every((word) => text.includes(word))
        })
      : group === SUGGESTED
        ? suggested
        : group === ALL
          ? all
          : all.filter((t) => purposeOf(t.type) === group)
  const pick = (name: string) => {
    setGroup(name)
    setQuery('')
  }
  const source =
    target.kind === 'after'
      ? graph.nodes.find((n) => n.id === target.source)
      : undefined
  const groupButton = (name: string, count?: number) => (
    <GroupButton
      active={words.length === 0 && group === name}
      count={count}
      key={name}
      onClick={() => pick(name)}
    >
      {name}
    </GroupButton>
  )

  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="h-170 max-h-[calc(100vh-2rem)] max-w-240 overflow-hidden">
        <div className="border-tertiary flex flex-col border-b px-5.5 py-4 pr-14">
          <DialogTitle className="text-h2">
            {trigger ? 'Add entry point' : 'Add step'}
          </DialogTitle>
          <DialogDescription className="text-tertiary truncate">
            {trigger
              ? 'What starts a run of this workflow'
              : `After ${stepPath(graph, types, target)}`}
          </DialogDescription>
        </div>
        <div className="flex min-h-0 flex-1">
          {!trigger && (
            <nav
              aria-label="Step groups"
              className="border-tertiary flex w-62.5 shrink-0 flex-col gap-0.5 overflow-y-auto border-r px-3 py-4"
            >
              {suggested.length > 0 && groupButton(SUGGESTED)}
              {groupButton(ALL, all.length)}
              <span className="text-overline text-tertiary px-2.5 pt-3.5 pb-1.5 uppercase">
                By purpose
              </span>
              {PURPOSES.map(({ label }) => {
                const count = all.filter(
                  (t) => purposeOf(t.type) === label,
                ).length
                return count > 0 && groupButton(label, count)
              })}
            </nav>
          )}
          <div className="flex min-w-0 flex-1 flex-col gap-2 px-5.5 pt-4">
            <div className="relative shrink-0">
              <Search className="text-tertiary absolute top-3 left-3 size-4" />
              <Input
                aria-label="Search steps"
                autoFocus
                className="pl-9"
                onChange={(e) => setQuery(e.target.value)}
                placeholder="Search by name or by what the step does"
                value={query}
              />
            </div>
            {words.length === 0 && group === SUGGESTED && source && (
              <p className="text-tertiary pt-1.5 text-xs">
                Steps that follow {types[source.type]?.label ?? source.type} in
                this workflow
              </p>
            )}
            <ul className="min-h-0 flex-1 overflow-y-auto pb-4">
              {shown.map((t) => (
                <li
                  className="border-tertiary border-b last:border-b-0"
                  key={t.type}
                >
                  <button
                    className="hover:bg-secondary focus-visible:bg-secondary flex w-full items-start gap-3 px-1 py-3 text-left outline-none"
                    onClick={() => onPick(t)}
                    type="button"
                  >
                    <StepTile
                      className="size-8 rounded-lg"
                      step={t.type}
                      type={t}
                    />
                    <span className="flex min-w-0 flex-col gap-0.5">
                      <span className="text-base font-medium">{t.label}</span>
                      <span className="text-secondary text-xs">
                        {t.description}
                      </span>
                    </span>
                  </button>
                </li>
              ))}
              {shown.length === 0 && (
                <li className="text-tertiary p-6 text-center text-sm">
                  No step matches that search.
                </li>
              )}
            </ul>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}

function GroupButton({
  active,
  children,
  count,
  onClick,
}: {
  active: boolean
  children: ReactNode
  count?: number
  onClick: () => void
}) {
  return (
    <button
      aria-pressed={active}
      className={cn(
        'flex items-center rounded-lg px-2.5 py-2 text-left text-sm',
        active
          ? 'bg-warning font-medium text-warning'
          : 'text-primary hover:bg-secondary',
      )}
      onClick={onClick}
      type="button"
    >
      <span className="flex-1">{children}</span>
      {count !== undefined && (
        <span className={active ? 'text-chip' : 'text-chip text-tertiary'}>
          {count}
        </span>
      )}
    </button>
  )
}
