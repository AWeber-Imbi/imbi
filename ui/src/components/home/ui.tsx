import type { ComponentProps, ReactNode } from 'react'

import { Item, ItemGroup } from '@/components/ui/item'
import { TableCell, TableHead } from '@/components/ui/table'
import { cn } from '@/lib/utils'

import { linePath } from './overviewMath'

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

/** A card of the Overview tab: a title, an optional note, the content. */
/** A dense list of one-line rows in a panel (the shadcn Item group). */
export function List({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return (
    <ItemGroup className={cn('gap-1 text-[13px]', className)} role="list">
      {children}
    </ItemGroup>
  )
}

/** One truncated row of a List. */
export function ListRow({
  children,
  className,
}: {
  children: ReactNode
  className?: string
}) {
  return (
    <Item
      className={cn('block truncate rounded-none border-0 p-0', className)}
      role="listitem"
    >
      {children}
    </Item>
  )
}

export function Panel({
  children,
  className,
  note,
  title,
}: {
  children: ReactNode
  className?: string
  note?: ReactNode
  title: string
}) {
  return (
    <section
      aria-label={title}
      className={cn(
        'flex min-w-0 flex-col gap-2.5 rounded-lg border border-border bg-card p-4',
        className,
      )}
    >
      <h2 className="text-base font-medium">
        {title}
        {note != null && (
          <span className="text-tertiary text-[13px] font-normal">
            {' '}
            · {note}
          </span>
        )}
      </h2>
      {children}
    </section>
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
        'text-overline text-tertiary h-auto px-0 py-1.5 uppercase',
        className,
      )}
      {...props}
    />
  )
}
