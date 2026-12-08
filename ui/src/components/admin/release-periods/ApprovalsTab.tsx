import { useState } from 'react'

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
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { EnvironmentBadge } from '@/components/ui/environment-badge'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Switch } from '@/components/ui/switch'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatDateTime } from '@/lib/formatDate'
import {
  daysBetween,
  formatDay,
  plural,
  todayIn,
} from '@/lib/releasePeriodDates'

import { ApproveDialog } from './ApproveDialog'
import { settingsPath } from '@/lib/nav'

const ALL = 'all'
const rowKey = (r: PendingReleaseApproval) =>
  `${r.project.id}:${r.environment.slug}`
const version = (v: { committish?: null | string; tag?: null | string }) =>
  v.tag || v.committish?.slice(0, 7) || 'nothing'

interface Filters {
  environment: string
  period: string
  search: string
  team: string
}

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
  const [view, setView] = useState('pending')
  const [filters, setFilters] = useState<Filters>({
    environment: ALL,
    period: ALL,
    search: '',
    team: ALL,
  })
  const active = periods.filter((p) => p.state === 'active')
  const scopedPending = pending.filter(
    (r) => !projectId || r.project.id === projectId,
  )
  const scopedApproved = approved.filter(
    (a) => !projectId || a.project?.id === projectId,
  )
  const rows = scopedPending.filter((r) => matches(r, filters))

  const upcoming = periods.some((p) => p.state === 'upcoming')

  if (error) {
    return <ErrorBanner error={error} title="Failed to load approvals" />
  }
  if (loading) {
    return <p className="text-tertiary py-8 text-center">Loading...</p>
  }
  if (!active.length && !upcoming && !includeUpcoming && !pending.length) {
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
      <FilterBar
        filters={filters}
        includeUpcoming={includeUpcoming}
        onChange={setFilters}
        onIncludeUpcoming={onIncludeUpcoming}
        pending={pending}
      />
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
      {view === 'pending' ? (
        <PendingTable
          canWrite={canWrite}
          invalidate={invalidate}
          orgSlug={orgSlug}
          rows={rows}
        />
      ) : (
        <ApprovedTable
          approved={scopedApproved}
          canWrite={canWrite}
          invalidate={invalidate}
          orgSlug={orgSlug}
        />
      )}
      <p className="text-tertiary text-xs">
        Dates are inclusive in {timezone}. Unverified commits have no CI drift
        verdict and count as needing action.
      </p>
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
          title={`${p.name}: ${formatDay(p.start_date)} to ${formatDay(p.end_date)}, ends in ${plural(daysBetween(today, p.end_date), 'day')}`}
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
  invalidate,
  orgSlug,
}: {
  approved: ReleaseApproval[]
  canWrite: boolean
  invalidate: () => void
  orgSlug: string
}) {
  const revoke = useMutation({
    mutationFn: (id: string) => revokeReleaseApproval(orgSlug, id),
    onError: (e: Error) => toast.error(extractApiErrorDetail(e)),
    onSuccess: invalidate,
  })
  if (!approved.length) {
    return (
      <p className="text-tertiary py-8 text-center">No active approvals.</p>
    )
  }
  return (
    <div className="border-secondary overflow-x-auto rounded-lg border">
      <table className="w-full min-w-[860px] text-sm">
        <thead className="bg-tertiary text-tertiary text-left text-xs">
          <tr>
            <th className="px-3 py-2">Project</th>
            <th className="px-3 py-2">Environment</th>
            <th className="px-3 py-2">Change</th>
            <th className="px-3 py-2">Approved</th>
            <th className="px-3 py-2">Reason</th>
            {canWrite && <th className="px-3 py-2" />}
          </tr>
        </thead>
        <tbody>
          {approved.map((a) => (
            <tr className="border-tertiary border-t" key={a.id}>
              <td className="px-3 py-2 font-medium">
                {a.project?.name ?? '—'}
              </td>
              <td className="px-3 py-2">{a.environment}</td>
              <td className="px-3 py-2 font-mono text-xs">{version(a)}</td>
              <td className="text-secondary px-3 py-2">
                {a.approved_by}, {formatDateTime(a.created_at)}
              </td>
              <td className="text-secondary px-3 py-2">{a.reason}</td>
              {canWrite && (
                <td className="px-3 py-2 text-right">
                  <Button
                    disabled={revoke.isPending}
                    onClick={() => revoke.mutate(a.id)}
                    size="sm"
                    variant="ghost"
                  >
                    Revoke
                  </Button>
                </td>
              )}
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  )
}

function DriftCell({ row }: { row: PendingReleaseApproval }) {
  if (row.ahead == null) return <span className="text-tertiary">unknown</span>
  return (
    <span>
      {plural(row.ahead, 'commit')}
      {!!row.unanswered_commits && (
        <span className="text-warning ml-2 text-xs">
          {row.unanswered_commits} unverified
        </span>
      )}
    </span>
  )
}

function FilterBar({
  filters,
  includeUpcoming,
  onChange,
  onIncludeUpcoming,
  pending,
}: {
  filters: Filters
  includeUpcoming: boolean
  onChange: (f: Filters) => void
  onIncludeUpcoming: (value: boolean) => void
  pending: PendingReleaseApproval[]
}) {
  const options = (pairs: [string, string][]) => [...new Map(pairs)]
  const choices = {
    environment: options(
      pending.map((r) => [r.environment.slug, r.environment.name]),
    ),
    period: options(
      pending.flatMap((r) =>
        r.periods.map((p): [string, string] => [p.slug, p.name]),
      ),
    ),
    team: options(
      pending.flatMap((r): [string, string][] =>
        r.team ? [[r.team.slug, r.team.name]] : [],
      ),
    ),
  }
  const labels = {
    environment: 'All environments',
    period: 'All periods',
    team: 'All teams',
  }
  return (
    <div className="flex flex-wrap items-center gap-2">
      <Input
        aria-label="Search projects"
        className="max-w-xs"
        onChange={(e) => onChange({ ...filters, search: e.target.value })}
        placeholder="Search projects..."
        value={filters.search}
      />
      {(['period', 'environment', 'team'] as const).map((key) => (
        <Select
          key={key}
          onValueChange={(value) => onChange({ ...filters, [key]: value })}
          value={filters[key]}
        >
          <SelectTrigger aria-label={labels[key]} className="w-44">
            <SelectValue />
          </SelectTrigger>
          <SelectContent>
            <SelectItem value={ALL}>{labels[key]}</SelectItem>
            {choices[key].map(([slug, name]) => (
              <SelectItem key={slug} value={slug}>
                {name}
              </SelectItem>
            ))}
          </SelectContent>
        </Select>
      ))}
      <label className="text-secondary ml-auto flex items-center gap-2 text-sm">
        <Switch checked={includeUpcoming} onCheckedChange={onIncludeUpcoming} />
        Include upcoming
      </label>
    </div>
  )
}

function matches(r: PendingReleaseApproval, f: Filters): boolean {
  return (
    (f.environment === ALL || r.environment.slug === f.environment) &&
    (f.period === ALL || r.periods.some((p) => p.slug === f.period)) &&
    (f.team === ALL || r.team?.slug === f.team) &&
    r.project.name.toLowerCase().includes(f.search.toLowerCase())
  )
}

function PendingTable({
  canWrite,
  invalidate,
  orgSlug,
  rows,
}: {
  canWrite: boolean
  invalidate: () => void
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
          `${plural(failed.length, 'change')} not approved: ${failed[0].error}`,
        )
      }
      setApproving(null)
      setSelected(new Set())
      invalidate()
    },
  })
  // Only the visible rows: a filter can hide a selected one.
  const selectedRows = rows.filter((r) => selected.has(rowKey(r)))
  const toggle = (key: string, on: boolean) =>
    setSelected((s) => {
      const next = new Set(s)
      if (on) next.add(key)
      else next.delete(key)
      return next
    })

  if (!rows.length) {
    return (
      <p className="text-tertiary py-8 text-center">No pending approvals.</p>
    )
  }
  return (
    <div className="space-y-2">
      {canWrite && selectedRows.length > 0 && (
        <Button onClick={() => setApproving(selectedRows)} size="sm">
          Approve selected ({selectedRows.length})
        </Button>
      )}
      <div className="border-secondary overflow-x-auto rounded-lg border">
        <table className="w-full min-w-[860px] text-sm">
          <thead className="bg-tertiary text-tertiary text-left text-xs">
            <tr>
              {canWrite && <th className="w-10 px-3 py-2" />}
              <th className="px-3 py-2">Project</th>
              <th className="px-3 py-2">Environment</th>
              <th className="px-3 py-2">Change</th>
              <th className="px-3 py-2">Drift</th>
              <th className="px-3 py-2">Period</th>
              {canWrite && <th className="px-3 py-2" />}
            </tr>
          </thead>
          <tbody>
            {rows.map((r) => (
              <tr className="border-tertiary border-t" key={rowKey(r)}>
                {canWrite && (
                  <td className="px-3 py-2">
                    <Checkbox
                      aria-label={`Select ${r.project.name}`}
                      checked={selected.has(rowKey(r))}
                      onCheckedChange={(on) => toggle(rowKey(r), on === true)}
                    />
                  </td>
                )}
                <td className="px-3 py-2">
                  <Link
                    className="font-medium hover:underline"
                    to={`/projects/${r.project.id}`}
                  >
                    {r.project.name}
                  </Link>
                  {r.team && (
                    <div className="text-tertiary text-xs">{r.team.name}</div>
                  )}
                </td>
                <td className="px-3 py-2">
                  <span className="flex items-center gap-1.5">
                    <EnvironmentBadge {...r.from_environment} />
                    <ArrowRight className="text-tertiary size-3.5" />
                    <EnvironmentBadge {...r.environment} />
                  </span>
                </td>
                <td className="px-3 py-2 font-mono text-xs">
                  {version(r.current)} → {version(r.from)}
                </td>
                <td className="px-3 py-2">
                  <DriftCell row={r} />
                </td>
                <td className="text-secondary px-3 py-2">
                  {r.periods.map((p) => p.name).join(', ')}
                </td>
                {canWrite && (
                  <td className="px-3 py-2 text-right">
                    <Button
                      onClick={() => setApproving([r])}
                      size="sm"
                      variant="outline"
                    >
                      Approve
                    </Button>
                  </td>
                )}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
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
