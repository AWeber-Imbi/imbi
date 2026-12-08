import { useState } from 'react'

import { Link } from 'react-router-dom'

import { AdminSection } from '@/components/admin/AdminSection'
import { teamPath, Trend } from '@/components/teams/parts'
import { type TeamStats, useTeamStats } from '@/components/teams/teamData'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { settingsPath } from '@/lib/nav'

type TeamRow = ReturnType<typeof useTeamStats>['teams'][number]

/** Catalog › Teams: every team with its projects, health and work. */
export function TeamsPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canManage = useHasPermission('team:update', orgSlug)
  const { error, isLoading, stats, teams } = useTeamStats(orgSlug)
  const [filter, setFilter] = useState('')
  const q = filter.trim().toLowerCase()
  const shown = teams.filter(
    (t) => !q || `${t.name} ${t.slug}`.toLowerCase().includes(q),
  )
  return (
    <ZonePage>
      <AdminSection
        error={error}
        errorTitle="Failed to load teams"
        headerActions={
          canManage && (
            <Button asChild size="sm" variant="outline">
              <Link to={settingsPath('teams')}>Manage teams</Link>
            </Button>
          )
        }
        headerExtras={
          <span className="text-tertiary text-sm">{teams.length} teams</span>
        }
        onSearchChange={setFilter}
        search={filter}
        searchPlaceholder="Search teams"
      >
        <AdminTable
          columns={[
            {
              header: 'Team',
              key: 'team',
              render: (t) => (
                <div>
                  <div className="text-primary font-medium">{t.name}</div>
                  <div className="text-tertiary font-mono text-xs">
                    {t.slug}
                  </div>
                </div>
              ),
            },
            num('Projects', stats, (s) => s.projects),
            num('Score', stats, (s) =>
              s.score == null ? null : Math.round(s.score),
            ),
            {
              cellAlign: 'right',
              header: '30 days',
              headerAlign: 'right',
              key: 'trend',
              render: (t) => <Trend value={stats.get(t.slug)?.trend ?? null} />,
            },
            num('Open tickets', stats, (s) => s.openTickets),
            num('Open PRs', stats, (s) => s.openPrs),
            num('Unshipped merges', stats, (s) => s.unshipped),
            num('Members', stats, (s) => s.members),
            num('Agents', stats, (s) => s.agents),
          ]}
          emptyMessage="No teams match this search."
          getRowHref={(t) => teamPath(t.slug)}
          getRowKey={(t) => t.slug}
          getRowLabel={(t) => t.name}
          loading={isLoading}
          rows={shown}
        />
      </AdminSection>
    </ZonePage>
  )
}

/** A right-aligned number column of the team stats. */
function num(
  header: string,
  stats: Map<string, TeamStats>,
  value: (s: TeamStats) => null | number | undefined,
): AdminTableColumn<TeamRow> {
  return {
    cellAlign: 'right',
    header,
    headerAlign: 'right',
    key: header,
    render: (t) => {
      const s = stats.get(t.slug)
      return (
        <span className="text-secondary font-mono tabular-nums">
          {(s && value(s)) ?? '—'}
        </span>
      )
    },
  }
}
