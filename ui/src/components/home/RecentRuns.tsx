import { Link } from 'react-router-dom'

import { formatMoney } from '@/components/agents/agentDraft'
import { useAgentList } from '@/components/agents/agentQueries'
import { ticketsPath } from '@/components/agents/agentsNav'
import { agentNamer } from '@/components/agents/agentUsage'
import {
  assigneeOf,
  formatElapsed,
  statusKind,
  statusLabel,
} from '@/components/agents/taskEvents'
import { Badge } from '@/components/ui/badge'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { Table, TableBody, TableHeader, TableRow } from '@/components/ui/table'

import { useRecentTickets } from './queries'
import { Empty, Panel, SkLine, Td, Th } from './ui'

/** The newest agent tickets. */
export function RecentRuns({ orgSlug }: { orgSlug: string }) {
  const { data, dataUpdatedAt, isPending } = useRecentTickets(orgSlug, true)
  const { data: agents = [], isSuccess } = useAgentList(orgSlug)
  if (isPending) return <RecentRunsSkeleton />
  if (!data) return null
  const nameOf = agentNamer(agents, isSuccess)
  // ponytail: the list has no agent-only filter; take the agent rows of
  // the newest 20.
  const runs = data.filter((t) => t.assignee_kind === 'agent').slice(0, 8)
  const input = runs.filter((t) => statusKind(t) === 'warning').length
  const failed = runs.filter((t) => statusKind(t) === 'danger').length
  const cost = runs.reduce((n, t) => n + Number(t.cost_total), 0)
  const note = [
    input && `${input} needs input`,
    failed && `${failed} failed`,
    runs.length > 0 && formatMoney(cost),
  ].filter(Boolean)
  return (
    <Panel
      note={note.length ? note.join(' · ') : undefined}
      title="Recent runs"
    >
      {runs.length === 0 ? (
        <Empty>No agent runs among the newest tickets.</Empty>
      ) : (
        <Table className="table-fixed">
          <RunsHeader />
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
                <Td>
                  <StatusBadge status={statusKind(t)}>
                    {statusLabel(t)}
                  </StatusBadge>
                </Td>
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

/** Recent runs while the tickets load: the table with 8 skeleton rows. */
function RecentRunsSkeleton() {
  return (
    <Panel
      busy
      note={
        <Sk
          line
          style={{ display: 'inline-block', verticalAlign: 'middle' }}
          w={96}
        />
      }
      title="Recent runs"
    >
      <Table className="table-fixed">
        <RunsHeader />
        <TableBody>
          {Array.from({ length: 8 }, (_, i) => (
            <TableRow key={i}>
              {['70%', '80%', '75%', '85%'].map((w, c) => (
                <Td key={c}>
                  <SkLine w={w} />
                </Td>
              ))}
              <Td>
                {/* A Badge, for its height, under a skeleton. */}
                <Badge
                  aria-hidden
                  className="relative overflow-hidden text-transparent"
                  variant="neutral"
                >
                  Nothing to do
                  <Sk
                    h="100%"
                    r={4}
                    style={{ inset: 0, position: 'absolute' }}
                  />
                </Badge>
              </Td>
              <Td>
                <SkLine w="100%" />
              </Td>
            </TableRow>
          ))}
        </TableBody>
      </Table>
    </Panel>
  )
}

/** The column headers of the runs table. */
function RunsHeader() {
  return (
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
  )
}
