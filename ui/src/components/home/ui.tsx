import type { ComponentProps, ReactNode } from 'react'

import { Sk } from '@/components/ui/skeleton'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableRow,
} from '@/components/ui/table'
import { cn } from '@/lib/utils'

import { linePath } from './overviewMath'

// Home's lists moved to the shared ui; kept here for Home's imports.
export { List, ListRow } from '@/components/ui/list'

/** Daily bars on a baseline, scaled to `max` so rows share one scale. */
export function DayBars({
  label,
  max,
  values,
}: {
  label: string
  max: number
  values: number[]
}) {
  const w = 112
  const h = 16
  const slot = w / Math.max(1, values.length)
  return (
    <svg
      aria-label={label}
      height={h}
      role="img"
      viewBox={`0 0 ${w} ${h}`}
      width={w}
    >
      {values.map((v, i) => {
        const bh = max > 0 ? (v / max) * (h - 1) : 0
        return (
          <rect
            fill="var(--ds-text-tertiary)"
            height={bh}
            key={i}
            width={slot - 3}
            x={i * slot + 1.5}
            y={h - 0.5 - bh}
          />
        )
      })}
      <path
        d={`M0 ${h - 0.25}H${w}`}
        stroke="var(--ds-border-secondary)"
        strokeWidth={0.5}
      />
    </svg>
  )
}

export function Empty({ children }: { children: ReactNode }) {
  return <p className="text-tertiary py-4 text-sm">{children}</p>
}

/**
 * A card of the Overview tab: a header with the title and an optional
 * note, then the content. It grows to fill its column.
 */
export function Panel({
  busy,
  children,
  className,
  note,
  title,
}: {
  /** True while the content is a skeleton. */
  busy?: boolean
  children: ReactNode
  className?: string
  note?: ReactNode
  title: string
}) {
  return (
    <section
      aria-busy={busy || undefined}
      aria-label={title}
      className={cn(
        'flex min-w-0 flex-1 flex-col rounded-lg border border-border bg-card text-card-foreground shadow-sm',
        className,
      )}
    >
      <div className="border-tertiary flex items-baseline justify-between gap-3 border-b px-6 py-5">
        <h2 className="text-card-title m-0 font-medium">{title}</h2>
        {note != null && (
          <span className="text-muted-foreground text-sm">{note}</span>
        )}
      </div>
      <div className="flex flex-col gap-4 px-6 pt-5 pb-6">{children}</div>
    </section>
  )
}

/**
 * A panel while its data loads: the real title, a skeleton note, and
 * `rows` dense rows of skeleton cells, one per entry of `cols` (its
 * width), shaped like the rows of the loaded panel.
 */
export function PanelSkeleton({
  before,
  className,
  cols,
  rows,
  title,
}: {
  before?: ReactNode
  className?: string
  cols: (number | string)[]
  rows: number
  title: string
}) {
  return (
    <Panel
      busy
      className={className}
      note={
        <Sk
          line
          style={{ display: 'inline-block', verticalAlign: 'middle' }}
          w={96}
        />
      }
      title={title}
    >
      {before}
      <Table>
        <TableBody>
          {Array.from({ length: rows }, (_, r) => (
            <TableRow className="border-0 hover:bg-transparent" key={r}>
              {cols.map((w, c) => (
                <Td className="py-1" key={c}>
                  <SkLine w={w} />
                </Td>
              ))}
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Panel>
  )
}

/**
 * A skeleton text line of a text-sm line's height, for panel rows. The
 * `sk` class sets display: block, so inline-block goes in `style`.
 */
export function SkLine({ w }: { w: number | string }) {
  return (
    <div className="text-sm">
      <Sk
        line
        style={{ display: 'inline-block', verticalAlign: 'middle' }}
        w={w}
      />
    </div>
  )
}

/** A line sparkline; the last point is an amber dot. */
export function Sparkline({
  height,
  label,
  max,
  values,
  width,
}: {
  height: number
  label: string
  max?: number
  values: number[]
  width: number
}) {
  if (values.length === 0) return null
  const { cx, cy, d } = linePath(values, width, height, max)
  return (
    <svg
      aria-label={label}
      height={height}
      role="img"
      viewBox={`0 0 ${width} ${height}`}
      width={width}
    >
      <path
        d={d}
        fill="none"
        stroke="var(--ds-text-tertiary)"
        strokeWidth={1}
      />
      <circle cx={cx} cy={cy} fill="#ba7517" r={2} />
    </svg>
  )
}

/** A dense table cell of a panel table (the shadcn TableCell). */
export function Td({ className, ...props }: ComponentProps<typeof TableCell>) {
  return <TableCell className={cn('px-0 py-1.5', className)} {...props} />
}

/** A dense column header of a panel table (the shadcn TableHead). */
export function Th({ className, ...props }: ComponentProps<typeof TableHead>) {
  return (
    <TableHead
      className={cn(
        'h-auto px-0 py-1.5 text-overline text-tertiary uppercase',
        className,
      )}
      {...props}
    />
  )
}
