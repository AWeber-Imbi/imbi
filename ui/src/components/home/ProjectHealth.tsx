import { Sk } from '@/components/ui/skeleton'
import { Table, TableBody, TableRow } from '@/components/ui/table'

import { useProjectScores } from './queries'
import { Panel, PanelSkeleton, Td } from './ui'

const BANDS = [
  {
    color: 'var(--ds-text-success)',
    label: 'Healthy',
    min: 85,
    range: '85–100',
  },
  { color: 'var(--ds-text-warning)', label: 'Fair', min: 75, range: '75–84' },
  { color: 'var(--ds-text-danger)', label: 'At risk', min: 50, range: '50–74' },
  {
    color: 'var(--color-status-failed-dot)',
    label: 'Unhealthy',
    min: -Infinity,
    range: 'under 50',
  },
]

/** The average project score, and how many projects are in each band. */
export function ProjectHealth({ orgSlug }: { orgSlug: string }) {
  const { data, isPending } = useProjectScores(orgSlug, true)
  if (isPending)
    return (
      <PanelSkeleton
        before={<Sk h={8} r={4} />}
        className="flex-none"
        cols={['60%', 32, 32]}
        rows={BANDS.length}
        title="Project health"
      />
    )
  if (!data) return null
  const scores = data
    .map((p) => p.score)
    .filter((s): s is number => s != null && Number.isFinite(s))
  if (scores.length === 0) return null
  const average = Math.round(scores.reduce((a, b) => a + b, 0) / scores.length)
  const counts = BANDS.map(
    (b, i) =>
      scores.filter((s) => s >= b.min && (i === 0 || s < BANDS[i - 1].min))
        .length,
  )
  return (
    <Panel
      className="flex-none"
      note={`${scores.length} projects · average ${average}`}
      title="Project health"
    >
      <div
        aria-hidden
        className="flex h-2 gap-0.75 overflow-hidden rounded-[4px]"
      >
        {BANDS.map((b, i) => (
          <div
            key={b.label}
            style={{ background: b.color, flex: counts[i] || 0.0001 }}
          />
        ))}
      </div>
      <Table>
        <TableBody>
          {BANDS.map((b, i) => (
            <TableRow className="border-0 hover:bg-transparent" key={b.label}>
              <Td className="text-secondary py-1">
                <span
                  className="mr-2 inline-block size-2 rounded-full"
                  style={{ background: b.color }}
                />
                {b.label}{' '}
                <span className="text-tertiary text-xs">{b.range}</span>
              </Td>
              <Td className="w-12 py-1 text-right tabular-nums">{counts[i]}</Td>
              <Td className="text-tertiary w-12 py-1 text-right text-xs tabular-nums">
                {Math.round((counts[i] / scores.length) * 100)}%
              </Td>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Panel>
  )
}
