import { formatElapsed } from '@/components/agents/taskEvents'
import { UserIdentity } from '@/components/ui/user-identity'

import { useWaitingTickets } from './queries'
import { Empty, Panel } from './ui'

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
  const head = 'text-overline text-tertiary py-1.5 font-medium uppercase'
  return (
    <Panel title="Waiting on people">
      {owners.size === 0 ? (
        <Empty>Nobody is waiting on a request.</Empty>
      ) : (
        <table className="w-full border-collapse text-sm">
          <thead>
            <tr className="border-border border-b text-left">
              <th className={head}>Person</th>
              <th className={`${head} text-right`}>Tickets</th>
              <th className={`${head} text-right`}>Oldest</th>
              <th className={`${head} text-right`}>Median</th>
            </tr>
          </thead>
          <tbody>
            {[...owners].map(([owner, waits]) => (
              <tr
                className="border-border border-b last:border-b-0"
                key={owner}
              >
                <td className="py-1.5">
                  <UserIdentity email={owner} size="small" />
                </td>
                <td className="py-1.5 text-right tabular-nums">
                  {waits.length}
                </td>
                <td className="py-1.5 text-right tabular-nums">
                  {formatElapsed(Math.max(...waits))}
                </td>
                <td className="py-1.5 text-right tabular-nums">
                  {formatElapsed(median(waits))}
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      )}
    </Panel>
  )
}

function median(values: number[]): number {
  const s = [...values].sort((a, b) => a - b)
  const mid = Math.floor(s.length / 2)
  return s.length % 2 ? s[mid] : (s[mid - 1] + s[mid]) / 2
}
