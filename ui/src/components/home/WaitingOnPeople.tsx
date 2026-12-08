import { formatElapsed } from '@/components/agents/taskEvents'
import { Table, TableBody, TableHeader, TableRow } from '@/components/ui/table'
import { UserIdentity } from '@/components/ui/user-identity'

import { useWaitingTickets } from './queries'
import { Empty, Panel, Td, Th } from './ui'

/** Tickets that wait on a person, by owner, longest wait first. */
export function WaitingOnPeople({ orgSlug }: { orgSlug: string }) {
  const { data, dataUpdatedAt } = useWaitingTickets(orgSlug, true)
  if (!data) return null
  // The list is oldest wait first, so owners come longest wait first.
  const owners = new Map<string, number[]>()
  for (const t of data) {
    const wait = dataUpdatedAt - Date.parse(t.blocked_since ?? t.updated_at)
    owners.set(t.owner, [...(owners.get(t.owner) ?? []), wait])
  }
  return (
    <Panel title="Waiting on people">
      {owners.size === 0 ? (
        <Empty>Nobody is waiting on a request.</Empty>
      ) : (
        <Table>
          <TableHeader>
            <TableRow className="hover:bg-transparent">
              <Th>Person</Th>
              <Th className="text-right">Tickets</Th>
              <Th className="text-right">Oldest</Th>
              <Th className="text-right">Median</Th>
            </TableRow>
          </TableHeader>
          <TableBody>
            {[...owners].map(([owner, waits]) => (
              <TableRow key={owner}>
                <Td>
                  <UserIdentity email={owner} size="small" />
                </Td>
                <Td className="text-right tabular-nums">{waits.length}</Td>
                <Td className="text-right tabular-nums">
                  {formatElapsed(Math.max(...waits))}
                </Td>
                <Td className="text-right tabular-nums">
                  {formatElapsed(median(waits))}
                </Td>
              </TableRow>
            ))}
          </TableBody>
        </Table>
      )}
    </Panel>
  )
}

function median(values: number[]): number {
  const s = [...values].sort((a, b) => a - b)
  const mid = Math.floor(s.length / 2)
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2
}
