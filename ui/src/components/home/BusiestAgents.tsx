import { useAgentList, useAgentUsage } from '@/components/agents/agentQueries'
import { agentNamer, formatCount } from '@/components/agents/agentUsage'
import { Progress } from '@/components/ui/progress'

import { Empty, Panel } from './ui'

/** The five agents with the most runs in 30 days, as bars on one scale. */
export function BusiestAgents({ orgSlug }: { orgSlug: string }) {
  const usage = useAgentUsage(orgSlug)
  const { data: agents = [], isSuccess } = useAgentList(orgSlug)
  if (!usage.data) return null
  const nameOf = agentNamer(agents, isSuccess)
  const rows = usage.data.agents
    .filter((a) => a.tasks > 0)
    .sort((a, b) => b.tasks - a.tasks)
    .slice(0, 5)
  const top = rows[0]?.tasks ?? 0
  return (
    <Panel note="30 days" title="Busiest agents">
      {rows.length === 0 ? (
        <Empty>No runs in the last 30 days.</Empty>
      ) : (
        <ul className="m-0 flex list-none flex-col gap-[18px] p-0">
          {rows.map((r) => (
            <li className="flex flex-col gap-2" key={r.agent_id}>
              <div className="flex items-baseline justify-between gap-3 text-sm">
                <span className="truncate">{nameOf(r.agent_id)}</span>
                <span className="text-secondary font-mono tabular-nums">
                  {formatCount(r.tasks)}
                </span>
              </div>
              <Progress
                aria-label={`${nameOf(r.agent_id)}, ${formatCount(r.tasks)} runs`}
                className="bg-tertiary"
                value={(r.tasks / top) * 100}
              />
            </li>
          ))}
        </ul>
      )}
    </Panel>
  )
}
