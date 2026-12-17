import { formatShare } from '@/components/agents/agentUsage'
import { AdminTable } from '@/components/ui/admin-table'
import { ErrorBanner } from '@/components/ui/error-banner'

import { initiativePath, usePoolShares } from './initiativeData'
import { LevelBadge } from './parts'

/** How the starts of the people of a team split, in the last 30 days. */
export function TeamShares({
  orgSlug,
  team,
}: {
  orgSlug: string
  team: string
}) {
  const { data, error } = usePoolShares(orgSlug, team)
  if (error) return <ErrorBanner error={error} title="Failed to load shares" />
  // With no initiative, a split says nothing.
  if (!data?.shares.some((s) => s.initiative)) return null
  const number = (value: number | string) => (
    <span className="font-mono text-xs tabular-nums">{value}</span>
  )
  return (
    <section aria-labelledby="team-shares" className="mt-6">
      <h2 className="text-primary mb-3 text-sm font-medium" id="team-shares">
        Starts by initiative
        <span className="text-tertiary ml-2 font-normal">
          The people of the team, last {data.days} days
        </span>
      </h2>
      <AdminTable
        columns={[
          {
            header: 'Initiative',
            key: 'initiative',
            render: (s) => s.initiative?.name ?? 'No initiative',
          },
          {
            header: 'Level',
            key: 'level',
            render: (s) =>
              s.initiative ? <LevelBadge level={s.initiative.level} /> : '—',
          },
          {
            cellAlign: 'right',
            header: 'Starts',
            headerAlign: 'right',
            key: 'starts',
            render: (s) => number(s.starts),
          },
          {
            cellAlign: 'right',
            header: 'Share',
            headerAlign: 'right',
            key: 'actual',
            render: (s) => number(formatShare(s.actual_share)),
          },
          {
            cellAlign: 'right',
            header: 'Due now',
            headerAlign: 'right',
            key: 'due',
            render: (s) => number(formatShare(s.due_share)),
          },
        ]}
        getRowHref={(s) =>
          s.initiative ? initiativePath(s.initiative.key) : undefined
        }
        getRowKey={(s) => s.initiative?.key ?? ''}
        getRowLabel={(s) => s.initiative?.name ?? 'No initiative'}
        rows={data.shares}
      />
    </section>
  )
}
