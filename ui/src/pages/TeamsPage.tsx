import { useMemo, useState } from 'react'

import { Link } from 'react-router-dom'

import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { teamPath, Trend } from '@/components/teams/parts'
import { type TeamStats, useTeamStats } from '@/components/teams/teamData'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { SortButton, useSort } from '@/components/ui/sortable'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { settingsPath } from '@/lib/nav'

type Stat = Exclude<keyof TeamStats, 'waiting'>
type TeamRow = ReturnType<typeof useTeamStats>['teams'][number]

// The number columns, in table order. Each one sorts and can be hidden.
const NUMBERS: [Stat, string][] = [
  ['projects', 'Projects'],
  ['score', 'Score'],
  ['trend', '30 days'],
  ['openTickets', 'Open tickets'],
  ['openPrs', 'Open PRs'],
  ['unshipped', 'Unshipped merges'],
  ['members', 'Members'],
  ['agents', 'Agents'],
]

/** Catalog › Teams: every team with its projects, health and work. */
export function TeamsPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canManage = useHasPermission('team:update', orgSlug)
  const { error, isLoading, stats, teams } = useTeamStats(orgSlug)
  const [filter, setFilter] = useState('')
  const [hidden, setHidden] = useHiddenColumns('teams')
  const q = filter.trim().toLowerCase()
  const shown = teams.filter(
    (t) => !q || `${t.name} ${t.slug}`.toLowerCase().includes(q),
  )
  const sortKeys = useMemo(
    () => ({
      name: (t: TeamRow) => t.name,
      ...Object.fromEntries(
        NUMBERS.map(([key]) => [
          key,
          (t: TeamRow) => stats.get(t.slug)?.[key] ?? null,
        ]),
      ),
    }),
    [stats],
  ) as Record<'name' | Stat, (t: TeamRow) => null | number | string>
  const sort = useSort(shown, sortKeys, { dir: 'asc', key: 'name' })
  const header = (key: 'name' | Stat, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })
  return (
    <ZonePage>
      <AdminSection
        error={error}
        errorTitle="Failed to load teams"
        headerActions={
          <>
            {canManage && (
              <Button asChild size="sm" variant="outline">
                <Link to={settingsPath('teams')}>Manage teams</Link>
              </Button>
            )}
            <ColumnPicker
              columns={NUMBERS}
              hidden={hidden}
              onChange={setHidden}
            />
          </>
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
              ...header('name', 'Team'),
              render: (t) => (
                <div>
                  <div className="text-primary font-medium">{t.name}</div>
                  <div className="text-tertiary font-mono text-xs">
                    {t.slug}
                  </div>
                </div>
              ),
            },
            ...NUMBERS.filter(([key]) => !hidden.includes(key)).map(
              ([key, label]): AdminTableColumn<TeamRow> => ({
                ...header(key, label),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (t) => {
                  const v = stats.get(t.slug)?.[key]
                  if (key === 'trend') return <Trend value={v ?? null} />
                  return (
                    <span className="text-secondary font-mono tabular-nums">
                      {v == null ? '—' : key === 'score' ? Math.round(v) : v}
                    </span>
                  )
                },
              }),
            ),
          ]}
          emptyMessage="No teams match this search."
          getRowHref={(t) => teamPath(t.slug)}
          getRowKey={(t) => t.slug}
          getRowLabel={(t) => t.name}
          loading={isLoading}
          rows={sort.sorted}
        />
      </AdminSection>
    </ZonePage>
  )
}
