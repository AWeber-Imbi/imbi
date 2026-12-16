import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentList, useAgentUsage } from '@/components/agents/agentQueries'
import {
  agentNamer,
  dailyValues,
  formatCount,
} from '@/components/agents/agentUsage'
import { Table, TableBody, TableRow } from '@/components/ui/table'

import { Empty, Panel, PanelSkeleton, Sparkline, Td } from './ui'

/** The five agents with the most runs in 30 days, with their cost. */
export function BusiestAgents({ orgSlug }: { orgSlug: string }) {
  const usage = useAgentUsage(orgSlug)
  const { data: agents = [], isSuccess } = useAgentList(orgSlug)
  if (usage.isPending)
    return (
      <PanelSkeleton
        cols={['60%', 64, 32, 112]}
        rows={5}
        title="Busiest agents"
      />
    )
  if (!usage.data) return null
  const nameOf = agentNamer(agents, isSuccess)
  const rows = usage.data.agents
    .filter((a) => a.tasks > 0)
    .sort((a, b) => b.tasks - a.tasks)
    .slice(0, 5)
    .map((a) => ({
      ...a,
      daily: dailyValues(usage.data, (r) => r.tasks, new Set([a.agent_id])),
    }))
  const max = Math.max(0, ...rows.flatMap((r) => r.daily))
  return (
    <Panel note="30 days · one scale" title="Busiest agents">
      {rows.length === 0 ? (
        <Empty>No runs in the last 30 days.</Empty>
      ) : (
        <Table>
          <TableBody>
            {rows.map((r) => (
              <TableRow
                className="border-0 hover:bg-transparent"
                key={r.agent_id}
              >
                <Td className="truncate py-1">{nameOf(r.agent_id)}</Td>
                <Td className="w-24 py-1 text-right tabular-nums">
                  {formatMoney(r.cost)}
                </Td>
                <Td className="w-16 py-1 text-right tabular-nums">
                  {formatCount(r.tasks)}
                </Td>
                <Td className="w-30 py-1 pl-2">
                  <Sparkline
                    height={18}
                    label={`${nameOf(r.agent_id)}, daily runs over 30 days`}
                    max={max}
                    values={r.daily}
                    width={112}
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
