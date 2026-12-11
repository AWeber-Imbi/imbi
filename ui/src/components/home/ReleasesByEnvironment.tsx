import { Table, TableBody, TableRow } from '@/components/ui/table'
import { formatCount } from '@/lib/formatCount'

import { useDeploymentMetrics, useEnvironmentName } from './queries'
import { DayBars, Empty, Panel, PanelSkeleton, Td } from './ui'

/** `Deployed` rows per day and environment, 7 days, most first. */
export function ReleasesByEnvironment({ orgSlug }: { orgSlug: string }) {
  const { data, isPending } = useDeploymentMetrics(orgSlug, true)
  const nameOf = useEnvironmentName(orgSlug)
  if (isPending)
    return (
      <PanelSkeleton
        cols={['50%', 24, 112]}
        rows={2}
        title="Releases by environment"
      />
    )
  if (!data) return null
  const max = Math.max(0, ...data.environments.flatMap((e) => e.daily))
  return (
    <Panel note="7 days" title="Releases by environment">
      {data.environments.length === 0 ? (
        <Empty>No releases in the last 7 days.</Empty>
      ) : (
        <Table>
          <TableBody>
            {data.environments.map((e) => (
              <TableRow className="border-0 hover:bg-transparent" key={e.slug}>
                <Td className="text-secondary py-1">{nameOf(e.slug)}</Td>
                <Td className="w-10 py-1 text-right tabular-nums">
                  {formatCount(e.total)}
                </Td>
                <Td className="w-30 py-1 pl-2">
                  <DayBars
                    label={`${nameOf(e.slug)}, releases per day: ${e.daily.join(', ')}`}
                    max={max}
                    values={e.daily}
                  />
                </Td>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Panel>
  )
}
