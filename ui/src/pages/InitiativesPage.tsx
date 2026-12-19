import { useState } from 'react'

import { Plus } from 'lucide-react'

import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { formatMoney } from '@/components/agents/agentDraft'
import { formatShare } from '@/components/agents/agentUsage'
import { matches as textMatches } from '@/components/agents/taskSearch'
import {
  emptyRoles,
  initiativePath,
  labelOf,
  LEVELS,
  progressOf,
  useInitiatives,
  usePoolShares,
} from '@/components/initiatives/initiativeData'
import { NewInitiativeDialog } from '@/components/initiatives/NewInitiativeDialog'
import {
  HealthBadge,
  LevelBadge,
  Num,
  ProgressCell,
} from '@/components/initiatives/parts'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { ZonePage } from '@/components/ZonePage'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { formatDate } from '@/lib/formatDate'
import type { Initiative } from '@/types'

const COLUMNS: [string, string][] = [
  ['level', 'Level'],
  ['kind', 'Kind'],
  ['health', 'Health'],
  ['progress', 'Progress'],
  ['share', 'Agent share'],
  ['cost', 'Agent cost'],
  ['target', 'Target'],
]

const FACETS = ['level', 'kind', 'health'] as const

const SORT = {
  cost: (i: Initiative) => Number(i.cost_total),
  health: (i: Initiative) => i.health ?? null,
  kind: (i: Initiative) => i.kind,
  level: (i: Initiative) => LEVELS.indexOf(i.level),
  name: (i: Initiative) => i.name,
  progress: (i: Initiative) => (i.tickets ? progressOf(i) : null),
  target: (i: Initiative) => i.target_date ?? null,
}

const STATUSES = ['active', 'done', 'cancelled'] as const

/** Work › Initiatives: every initiative with its level and its progress. */
export function InitiativesPage() {
  const orgSlug = useOrganization().selectedOrganization?.slug ?? ''
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const { data = [], error, isLoading } = useInitiatives(orgSlug)
  const { data: pool, error: shareError } = usePoolShares(orgSlug)
  const shareOf = (i: Initiative) =>
    pool?.shares.find((s) => s.initiative?.key === i.key)
  const [creating, setCreating] = useState(false)
  const [search, setSearch] = useUrlSearch()
  const [status, setStatus] = useUrlParam<Initiative['status']>(
    'status',
    'active',
    STATUSES,
  )
  const [hidden, setHidden] = useHiddenColumns('initiatives')
  const inStatus = data.filter((i) => i.status === status)
  const { facet, matches } = useTableFacets(
    FACETS,
    (i: Initiative, key) => (i[key] ? [i[key]] : []),
    inStatus,
    hidden,
  )
  const shown = inStatus.filter(
    (i) => textMatches(`${i.name} ${i.key}`, search) && matches(i),
  )
  const sort = useSort(
    shown,
    { ...SORT, share: (i) => shareOf(i)?.actual_share ?? null },
    { dir: 'desc', key: 'level' },
  )
  const filtered = (key: (typeof FACETS)[number], label: string) =>
    sortHeader(sort, key, label, facet(key, label, labelOf))
  return (
    <ZonePage
      actions={
        canWrite && (
          <Button onClick={() => setCreating(true)}>
            <Plus className="mr-2 size-4" />
            New initiative
          </Button>
        )
      }
    >
      <AdminSection
        error={error}
        errorTitle="Failed to load initiatives"
        headerActions={
          <ColumnPicker
            columns={COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        }
        headerExtras={
          <SegmentedControl
            ariaLabel="Status"
            onValueChange={(v) => setStatus(v as Initiative['status'])}
            value={status}
          >
            {STATUSES.map((value) => (
              <SegmentedControlItem key={value} value={value}>
                {labelOf(value)} {data.filter((i) => i.status === value).length}
              </SegmentedControlItem>
            ))}
          </SegmentedControl>
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search initiatives"
      >
        {shareError && !pool && (
          <ErrorBanner error={shareError} title="Failed to load the shares" />
        )}
        <AdminTable
          columns={[
            {
              ...sortHeader(sort, 'name', 'Initiative'),
              render: (i) => (
                <div>
                  <div className="text-primary font-medium">{i.name}</div>
                  <div className="text-tertiary font-mono text-xs">{i.key}</div>
                  {emptyRoles(i).length > 0 && (
                    <div className="text-warning text-xs">
                      Nobody has the role {emptyRoles(i).join(', ')}
                    </div>
                  )}
                </div>
              ),
            },
            {
              ...filtered('level', 'Level'),
              render: (i) => <LevelBadge level={i.level} />,
            },
            {
              ...filtered('kind', 'Kind'),
              render: (i) => (
                <span className="text-secondary">{labelOf(i.kind)}</span>
              ),
            },
            {
              ...filtered('health', 'Health'),
              render: (i) => (
                <HealthBadge capReached={i.cap_reached} health={i.health} />
              ),
            },
            {
              ...sortHeader(sort, 'progress', 'Progress'),
              render: (i) => <ProgressCell initiative={i} />,
            },
            {
              ...sortHeader(sort, 'share', 'Agent share'),
              render: (i) => {
                const share = shareOf(i)
                return (
                  <Num>
                    {formatShare(share?.actual_share ?? null)}
                    {share?.due_share != null && (
                      <span className="text-tertiary">
                        {' '}
                        of {formatShare(share.due_share)} due
                      </span>
                    )}
                  </Num>
                )
              },
            },
            {
              ...sortHeader(sort, 'cost', 'Agent cost'),
              render: (i) => <Num>{formatMoney(i.cost_total)}</Num>,
            },
            {
              ...sortHeader(sort, 'target', 'Target'),
              render: (i) => (
                <span className="text-secondary">
                  {formatDate(i.target_date)}
                </span>
              ),
            },
          ]}
          emptyMessage={
            inStatus.length
              ? 'No initiatives match.'
              : `No ${status} initiatives.`
          }
          getRowHref={(i) => initiativePath(i.key)}
          getRowKey={(i) => i.id}
          getRowLabel={(i) => i.name}
          hiddenColumns={hidden}
          loading={isLoading}
          rows={sort.sorted}
        />
      </AdminSection>
      {creating && (
        <NewInitiativeDialog
          onClose={() => setCreating(false)}
          orgSlug={orgSlug}
        />
      )}
    </ZonePage>
  )
}
