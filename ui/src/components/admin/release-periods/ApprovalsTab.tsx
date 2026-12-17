import { type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation } from '@tanstack/react-query'
import { ArrowRight, Lock } from 'lucide-react'
import { toast } from 'sonner'

import {
  approveReleases,
  type PendingReleaseApproval,
  type ReleaseApproval,
  type ReleasePeriod,
  revokeReleaseApproval,
} from '@/api/releasePeriods'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Alert } from '@/components/ui/alert'
import { AuthorCell, imbiAuthor } from '@/components/ui/author-cell'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { EnvironmentBadge } from '@/components/ui/environment-badge'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import { useTableFacets } from '@/components/ui/table-controls'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatDateTime } from '@/lib/formatDate'
import { settingsPath } from '@/lib/nav'
import { plural } from '@/lib/plural'
import { daysBetween, formatDay, todayIn } from '@/lib/releasePeriodDates'

import { AdminSection } from '../AdminSection'
import { ColumnPicker, useHiddenColumns } from '../ColumnPicker'
import { ApproveDialog } from './ApproveDialog'

const rowKey = (r: PendingReleaseApproval) =>
  `${r.project.id}:${r.environment.slug}`
const version = (v: { committish?: null | string; tag?: null | string }) =>
  v.tag || v.committish?.slice(0, 7) || 'nothing'

const PENDING_COLUMNS: [string, string][] = [
  ['team', 'Team'],
  ['environment', 'Environment'],
  ['change', 'Change'],
  ['drift', 'Drift'],
  ['period', 'Period'],
]

const APPROVED_COLUMNS: [string, string][] = [
  ['environment', 'Environment'],
  ['change', 'Change'],
  ['approved_by', 'Approved by'],
  ['approved', 'Approved'],
  ['reason', 'Reason'],
]

/** The approval queue: what waits for approval, and what was approved. */
export function ApprovalsTab({
  approved,
  canWrite,
  counts,
  error,
  includeUpcoming,
  invalidate,
  loading,
  onIncludeUpcoming,
  orgSlug,
  pending,
  periods,
  projectId,
  timezone,
}: {
  approved: ReleaseApproval[]
  canWrite: boolean
  counts: (period: ReleasePeriod) => { approved: number; pending: number }
  error: Error | null
  includeUpcoming: boolean
  invalidate: () => void
  loading: boolean
  onIncludeUpcoming: (value: boolean) => void
  orgSlug: string
  pending: PendingReleaseApproval[]
  periods: ReleasePeriod[]
  projectId: null | string
  timezone: string
}) {
  const [view, setView] = useUrlParam<string>('view', 'pending', [
    'approved',
    'pending',
  ])
  const [search, setSearch] = useUrlSearch()
  const [hiddenPending, setHiddenPending] = useHiddenColumns(
    'release-approvals-pending',
  )
  const [hiddenApproved, setHiddenApproved] = useHiddenColumns(
    'release-approvals-approved',
  )
  const active = periods.filter((p) => p.state === 'active')
  const q = search.toLowerCase()
  const scopedPending = pending.filter(
    (r) => !projectId || r.project.id === projectId,
  )
  const scopedApproved = approved.filter(
    (a) => !projectId || a.project?.id === projectId,
  )

  const upcoming = periods.some((p) => p.state === 'upcoming')

  if (
    !error &&
    !loading &&
    !active.length &&
    !upcoming &&
    !includeUpcoming &&
    !pending.length
  ) {
    return (
      <Alert title="No active release periods" variant="info">
        Deploys are not held. Create a period on the{' '}
        <Link
          className="underline"
          to={settingsPath('release-periods', 'periods')}
        >
          Release periods
        </Link>{' '}
        tab.
      </Alert>
    )
  }

  return (
    <div className="space-y-4">
      <ActiveStrip counts={counts} periods={active} timezone={timezone} />
      <AdminSection
        error={error}
        errorTitle="Failed to load approvals"
        headerActions={
          <>
            <label className="text-secondary flex items-center gap-2 text-sm">
              <Switch
                checked={includeUpcoming}
                onCheckedChange={onIncludeUpcoming}
              />
              Include upcoming
            </label>
            {view === 'pending' ? (
              <ColumnPicker
                columns={PENDING_COLUMNS}
                hidden={hiddenPending}
                onChange={setHiddenPending}
              />
            ) : (
              <ColumnPicker
                columns={APPROVED_COLUMNS}
                hidden={hiddenApproved}
                onChange={setHiddenApproved}
              />
            )}
          </>
        }
        headerExtras={
          <SegmentedControl
            ariaLabel="Approval status"
            onValueChange={setView}
            value={view}
          >
            <SegmentedControlItem value="pending">
              Pending {scopedPending.length}
            </SegmentedControlItem>
            <SegmentedControlItem value="approved">
              Approved {scopedApproved.length}
            </SegmentedControlItem>
          </SegmentedControl>
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search projects..."
      >
        {view === 'pending' ? (
          <PendingTable
            canWrite={canWrite}
            hidden={hiddenPending}
            invalidate={invalidate}
            loading={loading}
            orgSlug={orgSlug}
            rows={scopedPending.filter((r) =>
              r.project.name.toLowerCase().includes(q),
            )}
          />
        ) : (
          <ApprovedTable
            approved={scopedApproved.filter((a) =>
              (a.project?.name ?? '').toLowerCase().includes(q),
            )}
            canWrite={canWrite}
            hidden={hiddenApproved}
            invalidate={invalidate}
            orgSlug={orgSlug}
          />
        )}
        <p className="text-tertiary text-xs">
          Dates are inclusive in {timezone}. Unverified commits have no CI drift
          verdict and count as needing action.
        </p>
      </AdminSection>
    </div>
  )
}

function ActiveStrip({
  counts,
  periods,
  timezone,
}: {
  counts: (period: ReleasePeriod) => { approved: number; pending: number }
  periods: ReleasePeriod[]
  timezone: string
}) {
  const today = todayIn(timezone)
  return (
    <>
      {periods.map((p) => (
        <Alert
          icon={Lock}
          key={p.slug}
          title={`${p.name}: ${formatDay(p.start_date)} to ${formatDay(p.end_date)}, ends in ${plural(daysBetween(today, p.end_date), { one: '# day', other: '# days' })}`}
          variant="warning"
        >
          {p.environments.join(', ')} blocked. {counts(p).pending} pending,{' '}
          {counts(p).approved} approved.
        </Alert>
      ))}
    </>
  )
}

function ApprovedTable({
  approved,
  canWrite,
  hidden,
  invalidate,
  orgSlug,
}: {
  approved: ReleaseApproval[]
  canWrite: boolean
  hidden: string[]
  invalidate: () => void
  orgSlug: string
}) {
  const { displayNames } = useUserDisplayNames()
  const nameOf = (email: string) => displayNames.get(email) ?? email
  const revoke = useMutation({
    mutationFn: (id: string) => revokeReleaseApproval(orgSlug, id),
    onError: (e: Error) => toast.error(extractApiErrorDetail(e)),
    onSuccess: invalidate,
  })
  const { facet, matches } = useTableFacets(
    ['approved_by', 'environment'] as const,
    (a, key) => [key === 'environment' ? a.environment : a.approved_by],
    approved,
    hidden,
    'approved.',
  )
  const sort = useSort(
    approved.filter(matches),
    {
      approved: (a: ReleaseApproval) => Date.parse(a.created_at),
      approved_by: (a: ReleaseApproval) => nameOf(a.approved_by),
      change: (a: ReleaseApproval) => version(a),
      environment: (a: ReleaseApproval) => a.environment,
      project: (a: ReleaseApproval) => a.project?.name ?? '',
      reason: (a: ReleaseApproval) => a.reason,
    },
    undefined,
    'approved.',
  )
  const header = (
    key: Parameters<typeof sort.toggle>[0],
    label: string,
    filter?: ReactNode,
  ) => sortHeader(sort, key, label, filter)
  return (
    <AdminTable
      actions={(a) =>
        canWrite && (
          <Button
            disabled={revoke.isPending}
            onClick={() => revoke.mutate(a.id)}
            size="sm"
            variant="ghost"
          >
            Revoke
          </Button>
        )
      }
      columns={
        [
          {
            ...header('project', 'Project'),
            render: (a) => (
              <span className="font-medium">{a.project?.name ?? '—'}</span>
            ),
          },
          {
            ...header(
              'environment',
              'Environment',
              facet('environment', 'Environment'),
            ),
            render: (a) => a.environment,
          },
          {
            ...header('change', 'Change'),
            render: (a) => (
              <span className="font-mono text-xs">{version(a)}</span>
            ),
          },
          {
            ...header(
              'approved_by',
              'Approved by',
              facet('approved_by', 'Approved by', nameOf),
            ),
            cellAlign: 'center',
            // The profile link stacks above the row link.
            interactive: true,
            render: (a) => (
              <AuthorCell
                info={imbiAuthor(
                  a.approved_by,
                  displayNames,
                  nameOf(a.approved_by),
                )}
              />
            ),
          },
          {
            ...header('approved', 'Approved'),
            render: (a) => (
              <span className="text-secondary">
                {formatDateTime(a.created_at)}
              </span>
            ),
          },
          {
            ...header('reason', 'Reason'),
            render: (a) => <span className="text-secondary">{a.reason}</span>,
          },
        ] satisfies AdminTableColumn<ReleaseApproval>[]
      }
      emptyMessage="No active approvals."
      getRowHref={(a) => (a.project ? `/projects/${a.project.id}` : undefined)}
      getRowKey={(a) => a.id}
      hiddenColumns={hidden}
      rows={sort.sorted}
    />
  )
}

function DriftCell({ row }: { row: PendingReleaseApproval }) {
  if (row.ahead == null) return <span className="text-tertiary">unknown</span>
  return (
    <span>
      {plural(row.ahead, { one: '# commit', other: '# commits' })}
      {!!row.unanswered_commits && (
        <span className="text-warning ml-2 text-xs">
          {row.unanswered_commits} unverified
        </span>
      )}
    </span>
  )
}

function PendingTable({
  canWrite,
  hidden,
  invalidate,
  loading,
  orgSlug,
  rows,
}: {
  canWrite: boolean
  hidden: string[]
  invalidate: () => void
  loading: boolean
  orgSlug: string
  rows: PendingReleaseApproval[]
}) {
  const [selected, setSelected] = useState<Set<string>>(new Set())
  const [approving, setApproving] = useState<null | PendingReleaseApproval[]>(
    null,
  )
  const approve = useMutation({
    mutationFn: ({ reason, tag }: { reason: string; tag: null | string }) =>
      approveReleases(
        orgSlug,
        (approving ?? []).map((r) => ({
          committish: r.from.committish ?? '',
          environment: r.environment.slug,
          project_id: r.project.id,
          tag: approving?.length === 1 ? tag : null,
        })),
        reason,
      ),
    onError: (e: Error) => toast.error(extractApiErrorDetail(e)),
    onSuccess: (results) => {
      const failed = results.filter((r) => r.error)
      if (failed.length) {
        toast.error(
          `${plural(failed.length, { one: '# change', other: '# changes' })} not approved: ${failed[0].error}`,
        )
      }
      setApproving(null)
      setSelected(new Set())
      invalidate()
    },
  })
  // Slugs are unique per entity type only, so keep one map per facet.
  const labeller = (pairs: [string, string][]) => {
    const names = new Map(pairs)
    return (slug: string) => names.get(slug) ?? slug
  }
  const envName = labeller(
    rows.map((r) => [r.environment.slug, r.environment.name]),
  )
  const periodName = labeller(
    rows.flatMap((r) =>
      r.periods.map((p): [string, string] => [p.slug, p.name]),
    ),
  )
  const teamName = labeller(
    rows.flatMap((r): [string, string][] =>
      r.team ? [[r.team.slug, r.team.name]] : [],
    ),
  )
  const { facet, matches } = useTableFacets(
    ['environment', 'period', 'team'] as const,
    (r, key) =>
      key === 'environment'
        ? [r.environment.slug]
        : key === 'period'
          ? r.periods.map((p) => p.slug)
          : r.team
            ? [r.team.slug]
            : [],
    rows,
    hidden,
    'pending.',
  )
  const visible = rows.filter(matches)
  const sort = useSort(
    visible,
    {
      change: (r: PendingReleaseApproval) => version(r.from),
      drift: (r: PendingReleaseApproval) => r.ahead ?? -1,
      environment: (r: PendingReleaseApproval) => r.environment.name,
      period: (r: PendingReleaseApproval) =>
        r.periods.map((p) => p.name).join(', '),
      project: (r: PendingReleaseApproval) => r.project.name,
      team: (r: PendingReleaseApproval) => r.team?.name ?? '',
    },
    undefined,
    'pending.',
  )
  const header = (
    key: Parameters<typeof sort.toggle>[0],
    label: string,
    filter?: ReactNode,
  ) => sortHeader(sort, key, label, filter)
  // Only the visible rows: a filter can hide a selected one.
  const selectedRows = visible.filter((r) => selected.has(rowKey(r)))
  const toggle = (key: string, on: boolean) =>
    setSelected((s) => {
      const next = new Set(s)
      if (on) next.add(key)
      else next.delete(key)
      return next
    })

  return (
    <div className="space-y-2">
      {canWrite && selectedRows.length > 0 && (
        <Button onClick={() => setApproving(selectedRows)} size="sm">
          Approve selected ({selectedRows.length})
        </Button>
      )}
      <AdminTable
        actions={(r) =>
          canWrite && (
            <Button
              onClick={() => setApproving([r])}
              size="sm"
              variant="outline"
            >
              Approve
            </Button>
          )
        }
        columns={
          [
            ...(canWrite
              ? [
                  {
                    header: '',
                    interactive: true,
                    key: 'select',
                    render: (r: PendingReleaseApproval) => (
                      <Checkbox
                        aria-label={`Select ${r.project.name}`}
                        checked={selected.has(rowKey(r))}
                        onCheckedChange={(on) => toggle(rowKey(r), on === true)}
                      />
                    ),
                  },
                ]
              : []),
            {
              ...header('project', 'Project'),
              render: (r) => (
                <span className="font-medium">{r.project.name}</span>
              ),
            },
            {
              ...header('team', 'Team', facet('team', 'Team', teamName)),
              render: (r) => (
                <span className="text-secondary">{r.team?.name ?? '—'}</span>
              ),
            },
            {
              ...header(
                'environment',
                'Environment',
                facet('environment', 'Environment', envName),
              ),
              render: (r) => (
                <span className="flex items-center gap-1.5">
                  <EnvironmentBadge {...r.from_environment} />
                  <ArrowRight className="text-tertiary size-3.5" />
                  <EnvironmentBadge {...r.environment} />
                </span>
              ),
            },
            {
              ...header('change', 'Change'),
              render: (r) => (
                <span className="font-mono text-xs">
                  {version(r.current)} → {version(r.from)}
                </span>
              ),
            },
            {
              ...header('drift', 'Drift'),
              render: (r) => <DriftCell row={r} />,
            },
            {
              ...header(
                'period',
                'Period',
                facet('period', 'Period', periodName),
              ),
              render: (r) => (
                <span className="text-secondary">
                  {r.periods.map((p) => p.name).join(', ')}
                </span>
              ),
            },
          ] satisfies AdminTableColumn<PendingReleaseApproval>[]
        }
        emptyMessage="No pending approvals."
        getRowHref={(r) => `/projects/${r.project.id}`}
        getRowKey={rowKey}
        hiddenColumns={hidden}
        loading={loading}
        rows={sort.sorted}
      />
      {approving && (
        <ApproveDialog
          count={approving.length}
          isSaving={approve.isPending}
          onApprove={(reason, tag) => approve.mutate({ reason, tag })}
          onClose={() => setApproving(null)}
        />
      )}
    </div>
  )
}
