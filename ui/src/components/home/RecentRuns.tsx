import { Link } from 'react-router-dom'

import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentList } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { agentNamer } from '@/components/agents/agentUsage'
import {
  assigneeOf,
  formatElapsed,
  statusLabel,
  statusVariant,
} from '@/components/agents/taskEvents'

import { useRecentTickets } from './queries'
import { Empty, Panel } from './ui'

const TONE = {
  danger: 'text-danger font-medium',
  info: 'text-info',
  neutral: 'text-tertiary',
  success: 'text-success',
  warning: 'text-amber-text font-medium',
}

/** The newest agent tickets. */
export function RecentRuns({ orgSlug }: { orgSlug: string }) {
  const { data, dataUpdatedAt } = useRecentTickets(orgSlug, true)
  const { data: agents = [], isSuccess } = useAgentList(orgSlug)
  if (!data) return null
  const nameOf = agentNamer(agents, isSuccess)
  // ponytail: the list has no agent-only filter; take the agent rows of
  // the newest 20.
  const runs = data.filter((t) => t.assignee_kind === 'agent').slice(0, 8)
  const input = runs.filter((t) => statusVariant(t) === 'warning').length
  const failed = runs.filter((t) => statusVariant(t) === 'danger').length
  const note = [
    input && `${input} needs input`,
    failed && `${failed} failed`,
  ].filter(Boolean)
  const head = 'text-overline text-tertiary py-1.5 font-medium uppercase'
  return (
    <Panel note={note.length ? note.join(', ') : undefined} title="Recent runs">
      {runs.length === 0 ? (
        <Empty>No agent runs yet.</Empty>
      ) : (
        <table className="w-full table-fixed border-collapse text-sm">
          <thead>
            <tr className="border-border border-b text-left">
              <th className={`${head} w-12`}>Age</th>
              <th className={`${head} w-20`}>Ticket</th>
              <th className={`${head} w-48`}>Agent</th>
              <th className={head}>Subject</th>
              <th className={`${head} w-28`}>Outcome</th>
              <th className={`${head} w-16 text-right`}>Cost</th>
            </tr>
          </thead>
          <tbody>
            {runs.map((t) => (
              <tr className="border-border border-b last:border-b-0" key={t.id}>
                <td className="text-tertiary py-1.5 tabular-nums">
                  {
                    formatElapsed(
                      dataUpdatedAt - Date.parse(t.created_at),
                    ).split(' ')[0]
                  }
                </td>
                <td className="py-1.5 font-mono text-xs">
                  <Link
                    className="hover:underline"
                    to={ticketsPath(orgSlug, t.short_id)}
                  >
                    {t.short_id}
                  </Link>
                </td>
                <td className="text-secondary truncate py-1.5">
                  {assigneeOf(t, nameOf)}
                </td>
                <td className="truncate py-1.5">{t.title}</td>
                <td className={`py-1.5 ${TONE[statusVariant(t)]}`}>
                  {statusLabel(t)}
                </td>
                <td className="text-secondary py-1.5 text-right tabular-nums">
                  {formatMoney(t.cost_total)}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Panel>
  )
}
