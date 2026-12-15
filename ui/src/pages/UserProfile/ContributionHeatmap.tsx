import { useMemo } from 'react'

import { Sk } from '@/components/ui/skeleton'
import { plural } from '@/lib/plural'

import type { ContributionsResponse } from './api'

interface HeatmapProps {
  data: ContributionsResponse | undefined
  isLoading?: boolean
}

const CELL_SIZE = 11
const CELL_GAP = 2
const WEEKS = 53

// A contribution scale, not a status color.
/* oxlint-disable css-vars/no-raw-green */
const BUCKET_COLORS = [
  'fill-neutral-200 dark:fill-neutral-800',
  'fill-green-200 dark:fill-green-900',
  'fill-green-400 dark:fill-green-700',
  'fill-green-600 dark:fill-green-500',
  'fill-green-800 dark:fill-green-300',
]
/* oxlint-enable css-vars/no-raw-green */

export function ContributionHeatmap({ data, isLoading }: HeatmapProps) {
  const cells = useMemo(() => {
    const counts = new Map<string, number>()
    if (data) {
      for (const bucket of data.buckets) {
        counts.set(bucket.date, bucket.count)
      }
    }
    const today = new Date()
    today.setHours(0, 0, 0, 0)
    const weekStart = startOfWeek(today)
    const grid: { count: number; date: string; x: number; y: number }[] = []
    for (let w = 0; w < WEEKS; w += 1) {
      const weekIndex = WEEKS - 1 - w
      for (let day = 0; day < 7; day += 1) {
        const d = new Date(weekStart)
        d.setDate(d.getDate() - 7 * w + day)
        if (d > today) continue
        const key = fmtDate(d)
        grid.push({
          count: counts.get(key) ?? 0,
          date: key,
          x: weekIndex,
          y: day,
        })
      }
    }
    return grid
  }, [data])

  const total = data?.total ?? 0
  const width = WEEKS * (CELL_SIZE + CELL_GAP)
  const height = 7 * (CELL_SIZE + CELL_GAP)

  if (isLoading) {
    return (
      <section className="border-tertiary bg-primary rounded-md border p-4">
        <header className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
          <Sk h={14} w={240} />
          <Legend />
        </header>
        <div className="overflow-x-auto">
          <HeatmapGridSkeleton height={height} width={width} />
        </div>
      </section>
    )
  }

  return (
    <section className="border-tertiary bg-primary rounded-md border p-4">
      <header className="mb-3 flex flex-wrap items-baseline justify-between gap-2">
        <h2 className="text-primary text-sm font-medium">
          {total.toLocaleString()} contributions in the last year
        </h2>
        <Legend />
      </header>
      <div className="overflow-x-auto">
        <svg
          aria-label="Contribution heatmap"
          height={height}
          role="img"
          width={width}
        >
          {cells.map((cell) => (
            <rect
              className={BUCKET_COLORS[bucketIndex(cell.count)]}
              height={CELL_SIZE}
              key={`${cell.x}-${cell.y}`}
              rx={2}
              ry={2}
              width={CELL_SIZE}
              x={cell.x * (CELL_SIZE + CELL_GAP)}
              y={cell.y * (CELL_SIZE + CELL_GAP)}
            >
              <title>
                {plural(cell.count, {
                  one: '# contribution',
                  other: '# contributions',
                })}{' '}
                on {cell.date}
              </title>
            </rect>
          ))}
        </svg>
      </div>
    </section>
  )
}

function bucketIndex(count: number): number {
  if (count <= 0) return 0
  if (count < 2) return 1
  if (count < 5) return 2
  if (count < 10) return 3
  return 4
}

function fmtDate(d: Date): string {
  const year = d.getFullYear()
  const month = String(d.getMonth() + 1).padStart(2, '0')
  const day = String(d.getDate()).padStart(2, '0')
  return `${year}-${month}-${day}`
}

function HeatmapGridSkeleton({
  height,
  width,
}: {
  height: number
  width: number
}) {
  const columns = Array.from({ length: WEEKS })
  const rows = Array.from({ length: 7 })
  return (
    <div aria-hidden className="flex gap-0.5" style={{ height, width }}>
      {columns.map((_, x) => (
        <div className="flex flex-col gap-0.5" key={x}>
          {rows.map((_, y) => (
            <Sk h={CELL_SIZE} key={y} r={2} w={CELL_SIZE} />
          ))}
        </div>
      ))}
    </div>
  )
}

function Legend() {
  return (
    <div className="text-tertiary flex items-center gap-1 text-xs">
      <span>Less</span>
      {BUCKET_COLORS.map((cls, i) => (
        <span
          className={`inline-block size-2.5 rounded-sm ${cls.replace(/fill-/g, 'bg-')}`}
          key={i}
        />
      ))}
      <span>More</span>
    </div>
  )
}

function startOfWeek(date: Date): Date {
  const d = new Date(date)
  d.setHours(0, 0, 0, 0)
  // Reduce to Monday (ISO start of week per design.md mockup)
  const day = (d.getDay() + 6) % 7
  d.setDate(d.getDate() - day)
  return d
}
