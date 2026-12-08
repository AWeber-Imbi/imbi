import { useState } from 'react'

import { Link } from 'react-router-dom'

import { teamPath, Trend } from '@/components/teams/parts'
import { useTeamStats } from '@/components/teams/teamData'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { Sk } from '@/components/ui/skeleton'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { settingsPath } from '@/lib/nav'

const COLUMNS = [
  'Projects',
  'Score',
  '30 days',
  'Open tickets',
  'Open PRs',
  'Unshipped merges',
  'Members',
  'Agents',
]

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
      <div className="mb-4 flex items-center gap-3">
        <Input
          aria-label="Filter teams"
          className="h-8 w-64 text-sm"
          onChange={(e) => setFilter(e.target.value)}
          placeholder="Filter teams"
          value={filter}
        />
        <span className="text-tertiary text-sm">{teams.length} teams</span>
        {canManage && (
          <Button asChild className="ml-auto" size="sm" variant="outline">
            <Link to={settingsPath('teams')}>Manage teams</Link>
          </Button>
        )}
      </div>
      {error ? (
        <ErrorBanner error={error} title="Failed to load teams" />
      ) : (
        <div className="border-tertiary bg-primary overflow-x-auto rounded-lg border">
          <table className="w-full text-sm">
            <thead>
              <tr className="border-tertiary text-tertiary border-b text-xs">
                <th className="px-4 py-2 text-left font-medium">Team</th>
                {COLUMNS.map((c) => (
                  <th className="px-4 py-2 text-right font-medium" key={c}>
                    {c}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {isLoading && (
                <tr>
                  <td className="p-4" colSpan={COLUMNS.length + 1}>
                    <Sk h={160} r={8} />
                  </td>
                </tr>
              )}
              {shown.map((t) => {
                const s = stats.get(t.slug)
                return (
                  <tr
                    className="border-tertiary border-b last:border-b-0"
                    key={t.slug}
                  >
                    <td className="px-4 py-3">
                      <Link
                        className="text-primary font-medium hover:underline"
                        to={teamPath(t.slug)}
                      >
                        {t.name}
                      </Link>
                      <div className="text-tertiary font-mono text-xs">
                        {t.slug}
                      </div>
                    </td>
                    <Num value={s?.projects} />
                    <Num
                      value={s?.score == null ? null : Math.round(s.score)}
                    />
                    <td className="px-4 py-3 text-right">
                      <Trend value={s?.trend ?? null} />
                    </td>
                    <Num value={s?.openTickets} />
                    <Num value={s?.openPrs} />
                    <Num value={s?.unshipped} />
                    <Num value={s?.members} />
                    <Num value={s?.agents} />
                  </tr>
                )
              })}
            </tbody>
          </table>
        </div>
      )}
    </ZonePage>
  )
}

function Num({ value }: { value: null | number | undefined }) {
  return (
    <td className="text-secondary px-4 py-3 text-right font-mono tabular-nums">
      {value ?? '—'}
    </td>
  )
}
