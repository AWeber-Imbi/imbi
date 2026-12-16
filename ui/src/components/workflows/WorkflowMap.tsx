import { useId, useMemo, useRef, useState } from 'react'

import { CornerDownRight, Layers, Minus, Plus } from 'lucide-react'

import { Button } from '@/components/ui/button'
import { IconTooltip } from '@/components/ui/tooltip'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'

import type { StepTypes } from './graph'
import {
  BOX_H,
  BOX_W,
  ENTRY_H,
  longBranches,
  type MapBox,
  mapLayout,
} from './mapLayout'
import { type Flow, type NodeSummary, stepsOf, stepTypeLabel } from './outline'
import { StepTile } from './StepTile'

const MIN_ZOOM = 0.25
const MAX_ZOOM = 1.5

/** The workflow as a diagram. The layout is automatic: a click selects
 * a step, and nothing can be dragged. */
export function WorkflowMap({
  collapsed,
  flows,
  onCollapse,
  onSelect,
  onToggle,
  selectedId,
  summaries,
  types,
}: {
  collapsed: ReadonlySet<string>
  flows: Flow[]
  /** Collapses every key, or expands every key. */
  onCollapse: (keys: string[], collapse: boolean) => void
  onSelect: (id: null | string) => void
  onToggle: (key: string) => void
  selectedId: null | string
  summaries: Record<string, NodeSummary>
  types: StepTypes
}) {
  const [zoom, setZoom] = useState(1)
  const viewport = useRef<HTMLDivElement>(null)
  const arrow = useId()
  const layout = useMemo(() => mapLayout(flows, collapsed), [collapsed, flows])
  const long = useMemo(() => longBranches(flows), [flows])
  const allCollapsed = long.every((key) => collapsed.has(key))
  const zoomTo = (next: number) =>
    setZoom(Math.min(MAX_ZOOM, Math.max(MIN_ZOOM, next)))
  const fit = () => {
    const el = viewport.current
    if (!el) return
    zoomTo(
      Math.min(
        1,
        el.clientWidth / layout.width,
        el.clientHeight / layout.height,
      ),
    )
    el.scrollTo?.({ left: 0, top: 0 })
  }

  return (
    <div className="bg-tertiary relative min-h-0 flex-1">
      <div className="size-full overflow-auto" ref={viewport}>
        {/* The scaled content does not change the scroll size, so this
            box has the size after the zoom and clips the rest. */}
        <div
          className="min-h-full min-w-full overflow-hidden"
          onClick={(e) => {
            if (!(e.target as Element).closest('button')) onSelect(null)
          }}
          style={{ height: layout.height * zoom, width: layout.width * zoom }}
        >
          <div
            className="relative origin-top-left"
            style={{
              height: layout.height,
              transform: `scale(${zoom})`,
              width: layout.width,
            }}
          >
            {layout.boxes.some((b) => b.kind === 'entry') && (
              <span className="text-overline text-tertiary absolute top-5.5 left-15 uppercase">
                Starts when
              </span>
            )}
            {layout.panels.map((panel) => (
              <div
                className="border-tertiary bg-primary absolute rounded-xl border"
                key={panel.key}
                style={{
                  height: layout.panelHeight,
                  left: panel.x,
                  top: layout.panelY,
                  width: panel.width,
                }}
              >
                <span className="text-overline text-tertiary absolute top-3.5 left-4 uppercase">
                  {panel.title}
                </span>
              </div>
            ))}
            <svg
              aria-hidden
              className="stroke-activity-neutral-dot pointer-events-none absolute inset-0 fill-none"
              height={layout.height}
              strokeWidth={1.5}
              width={layout.width}
            >
              <defs>
                <marker
                  id={arrow}
                  markerHeight={5}
                  markerWidth={5}
                  orient="auto"
                  refX={3}
                  refY={2}
                >
                  <path
                    className="fill-activity-neutral-dot"
                    d="M0 0 L4 2 L0 4 Z"
                    stroke="none"
                  />
                </marker>
              </defs>
              {layout.edges.map((edge) => (
                <path d={edge.d} key={edge.key} markerEnd={`url(#${arrow})`} />
              ))}
            </svg>
            {layout.edges.map(
              (edge) =>
                edge.label && (
                  <span
                    className={`text-chip text-secondary absolute max-w-25 truncate leading-4 ${edge.side ? '-translate-1/2' : '-translate-y-1/2'}`}
                    key={edge.key}
                    style={{ left: edge.labelX, top: edge.labelY }}
                  >
                    {edge.label}
                  </span>
                ),
            )}
            {layout.boxes.map((box) => (
              <Box
                box={box}
                key={box.key}
                onClick={() =>
                  box.branch ? onToggle(box.branch.key) : onSelect(box.node.id)
                }
                selected={box.kind !== 'link' && selectedId === box.node.id}
                summary={summaries[box.node.id]}
                types={types}
              />
            ))}
          </div>
        </div>
      </div>
      {flows.length === 0 && (
        <p className="text-tertiary pointer-events-none absolute inset-0 flex items-center justify-center text-sm">
          Add an entry point in the outline to start.
        </p>
      )}
      <div className="border-secondary bg-primary absolute bottom-4 left-4 flex items-center gap-1 rounded-lg border p-1">
        <IconTooltip label="Zoom out">
          <Button
            aria-label="Zoom out"
            onClick={() => zoomTo(zoom / 1.2)}
            size="sm"
            variant="ghost"
          >
            <Minus />
          </Button>
        </IconTooltip>
        <span className="w-11 text-center text-xs">
          {Math.round(zoom * 100)}%
        </span>
        <IconTooltip label="Zoom in">
          <Button
            aria-label="Zoom in"
            onClick={() => zoomTo(zoom * 1.2)}
            size="sm"
            variant="ghost"
          >
            <Plus />
          </Button>
        </IconTooltip>
        <span className="border-secondary h-5 border-l" />
        <Button onClick={fit} size="sm" variant="ghost">
          Fit
        </Button>
        {long.length > 0 && (
          <Button
            onClick={() => onCollapse(long, !allCollapsed)}
            size="sm"
            variant="ghost"
          >
            {allCollapsed ? 'Expand branches' : 'Collapse branches'}
          </Button>
        )}
      </div>
    </div>
  )
}

function Box({
  box,
  onClick,
  selected,
  summary,
  types,
}: {
  box: MapBox
  onClick: () => void
  selected: boolean
  summary: NodeSummary | undefined
  types: StepTypes
}) {
  const { branch, kind, node } = box
  const link = kind === 'link'
  const label = {
    entry: 'Entry point',
    group: `Group · ${plural(stepsOf(branch?.items ?? []).length, { one: '# step', other: '# steps' })}`,
    link: 'Continues at',
    step: stepTypeLabel(node, types, summary),
  }[kind]
  const issue = summary && summary.tone !== 'normal' && !branch && !link
  const tone = link
    ? ''
    : !issue
      ? 'text-tertiary'
      : summary.tone === 'danger'
        ? 'text-danger'
        : 'text-amber-text'
  return (
    <button
      aria-expanded={branch ? false : undefined}
      aria-pressed={branch || link ? undefined : selected}
      className={cn(
        'absolute flex items-center gap-2.5 rounded-lg border px-3 text-left transition-colors',
        branch && 'border-dashed border-primary bg-secondary',
        link && 'border-dashed border-info bg-info text-info',
        !branch &&
          !link &&
          (selected
            ? 'border-amber-border bg-amber-bg/40'
            : 'border-secondary bg-primary hover:bg-secondary'),
        issue && !selected && summary.tone === 'danger' && 'border-danger',
      )}
      onClick={onClick}
      style={{
        height: kind === 'entry' ? ENTRY_H : BOX_H,
        left: box.x,
        top: box.y,
        width: BOX_W,
      }}
      type="button"
    >
      {link ? (
        <CornerDownRight aria-hidden className="size-4 shrink-0" />
      ) : branch ? (
        <Layers aria-hidden className="text-secondary size-4 shrink-0" />
      ) : (
        <StepTile
          className="size-6.5"
          step={node.type}
          type={types[node.type]}
        />
      )}
      <span className="flex min-w-0 flex-col">
        <span className={`text-chip truncate ${tone}`}>
          {issue ? summary.text : label}
        </span>
        <span className="line-clamp-2 text-sm leading-tight font-medium">
          {node.title}
        </span>
        {kind === 'entry' && !issue && summary?.text && (
          <span className="text-chip text-tertiary truncate">
            {summary.text}
          </span>
        )}
      </span>
    </button>
  )
}
