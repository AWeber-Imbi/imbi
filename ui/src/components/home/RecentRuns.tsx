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
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'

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
  const head = 'text-overline text-tertiary h-auto px-0 py-1.5 uppercase'
  const cell = 'px-0 py-1.5'
  return (
    <Panel note={note.length ? note.join(', ') : undefined} title="Recent runs">
      {runs.length === 0 ? (
        <Empty>No agent runs yet.</Empty>
      ) : (
        <Table className="table-fixed">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <TableHead className={`${head} w-12`}>Age</TableHead>
              <TableHead className={`${head} w-20`}>Ticket</TableHead>
              <TableHead className={`${head} w-48`}>Agent</TableHead>
              <TableHead className={head}>Subject</TableHead>
              <TableHead className={`${head} w-28`}>Outcome</TableHead>
              <TableHead className={`${head} w-16 text-right`}>Cost</TableHead>
            </TableRow>
          </TableHeader>
          <TableBody>
            {runs.map((t) => (
              // The link covers the row, as in AdminTable.
              <TableRow className="relative cursor-pointer" key={t.id}>
                <TableCell className={`${cell} text-tertiary tabular-nums`}>
                  <Link
                    aria-label={`Open ${t.short_id}: ${t.title}`}
                    className="focus-visible:ring-ring absolute inset-0 rounded-sm focus-visible:ring-2 focus-visible:outline-none"
                    to={ticketsPath(orgSlug, t.short_id)}
                  />
                  {
                    formatElapsed(
                      dataUpdatedAt - Date.parse(t.created_at),
                    ).split(' ')[0]
                  }
                </TableCell>
                <TableCell className={`${cell} font-mono text-xs`}>
                  {t.short_id}
                </TableCell>
                <TableCell className={`${cell} text-secondary truncate`}>
                  {assigneeOf(t, nameOf)}
                </TableCell>
                <TableCell className={`${cell} truncate`}>{t.title}</TableCell>
                <TableCell className={`${cell} ${TONE[statusVariant(t)]}`}>
                  {statusLabel(t)}
                </TableCell>
                <TableCell
                  className={`${cell} text-secondary text-right tabular-nums`}
                >
                  {formatMoney(t.cost_total)}
                </TableCell>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Panel>
  )
}
