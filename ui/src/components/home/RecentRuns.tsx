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
import { Table, TableBody, TableHeader, TableRow } from '@/components/ui/table'

import { useRecentTickets } from './queries'
import { Empty, Panel, Td, Th } from './ui'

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
  return (
    <Panel note={note.length ? note.join(', ') : undefined} title="Recent runs">
      {runs.length === 0 ? (
        <Empty>No agent runs yet.</Empty>
      ) : (
        <Table className="table-fixed">
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <Th className="w-12">Age</Th>
              <Th className="w-20">Ticket</Th>
              <Th className="w-48">Agent</Th>
              <Th>Subject</Th>
              <Th className="w-28">Outcome</Th>
              <Th className="w-16 text-right">Cost</Th>
            </TableRow>
          </TableHeader>
          <TableBody>
            {runs.map((t) => (
              // The link covers the row, as in AdminTable.
              <TableRow className="relative cursor-pointer" key={t.id}>
                <Td className="text-tertiary tabular-nums">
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
                </Td>
                <Td className="font-mono text-xs">{t.short_id}</Td>
                <Td className="text-secondary truncate">
                  {assigneeOf(t, nameOf)}
                </Td>
                <Td className="truncate">{t.title}</Td>
                <Td className={TONE[statusVariant(t)]}>{statusLabel(t)}</Td>
                <Td className="text-secondary text-right tabular-nums">
                  {formatMoney(t.cost_total)}
                </Td>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Panel>
  )
}
