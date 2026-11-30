import { useState } from 'react'

import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createReleasePeriod,
  deleteReleasePeriod,
  patchReleasePeriod,
  type ReleasePeriod,
  type ReleasePeriodCreate,
} from '@/api/releasePeriods'
import { AdminTable } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { EnvironmentBadge } from '@/components/ui/environment-badge'
import { ErrorBanner } from '@/components/ui/error-banner'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildDiffPatch } from '@/lib/json-patch'
import {
  daysBetween,
  formatRange,
  plural,
  todayIn,
} from '@/lib/releasePeriodDates'
import type { Environment } from '@/types'

import { PeriodFormDialog } from './PeriodFormDialog'

/** The periods of the organization, with their create/edit form. */
export function PeriodsTab({
  canWrite,
  counts,
  environments,
  error,
  invalidate,
  loading,
  orgSlug,
  periods,
  timezone,
}: {
  canWrite: boolean
  counts: (period: ReleasePeriod) => { approved: number; pending: number }
  environments: Environment[]
  error: Error | null
  invalidate: () => void
  loading: boolean
  orgSlug: string
  periods: ReleasePeriod[]
  timezone: string
}) {
  const [editing, setEditing] = useState<'new' | null | ReleasePeriod>(null)
  const envBySlug = new Map(environments.map((e) => [e.slug, e]))
  const onError = (e: Error) => toast.error(extractApiErrorDetail(e))
  const done = () => {
    invalidate()
    setEditing(null)
  }

  const save = useMutation({
    mutationFn: (values: ReleasePeriodCreate) =>
      editing === 'new' || !editing
        ? createReleasePeriod(orgSlug, values)
        : patchReleasePeriod(
            orgSlug,
            editing.slug,
            buildDiffPatch(
              {
                description: editing.description ?? null,
                end_date: editing.end_date,
                environments: editing.environments,
                name: editing.name,
                start_date: editing.start_date,
              },
              values,
            ),
          ),
    onError,
    onSuccess: done,
  })
  const remove = useMutation({
    mutationFn: (slug: string) => deleteReleasePeriod(orgSlug, slug),
    onError,
    onSuccess: invalidate,
  })

  if (error) {
    return <ErrorBanner error={error} title="Failed to load release periods" />
  }
  return (
    <div className="space-y-4">
      {canWrite && (
        <div className="flex justify-end">
          <Button onClick={() => setEditing('new')}>New release period</Button>
        </div>
      )}
      <AdminTable
        actions={(p) =>
          canWrite && (
            <Button onClick={() => setEditing(p)} size="sm" variant="ghost">
              {p.state === 'past' ? 'View' : 'Edit'}
            </Button>
          )
        }
        canDelete={(p) =>
          p.state === 'upcoming'
            ? { allowed: true }
            : {
                allowed: false,
                reason: 'A started period keeps its record; edit its end date.',
              }
        }
        columns={[
          {
            header: 'Name',
            key: 'name',
            render: (p) => (
              <div>
                <div className="font-medium">{p.name}</div>
                {p.description && (
                  <div className="text-tertiary text-xs">{p.description}</div>
                )}
              </div>
            ),
          },
          {
            header: 'Dates',
            key: 'dates',
            render: (p) => (
              <span className="text-secondary">
                {formatRange(p.start_date, p.end_date)}
              </span>
            ),
          },
          {
            header: 'Blocked environments',
            key: 'environments',
            render: (p) => (
              <span className="flex flex-wrap gap-1.5">
                {p.environments.map((slug) => (
                  <EnvironmentBadge
                    key={slug}
                    label_color={envBySlug.get(slug)?.label_color}
                    name={envBySlug.get(slug)?.name ?? slug}
                    slug={slug}
                  />
                ))}
              </span>
            ),
          },
          {
            header: 'State',
            key: 'state',
            render: (p) => <PeriodState period={p} timezone={timezone} />,
          },
          {
            cellAlign: 'right',
            header: 'Pending',
            headerAlign: 'right',
            key: 'pending',
            render: (p) => counts(p).pending,
          },
          {
            cellAlign: 'right',
            header: 'Approved',
            headerAlign: 'right',
            key: 'approved',
            render: (p) => counts(p).approved,
          },
        ]}
        emptyMessage="No release periods yet."
        getDeleteDescription={(p) =>
          `Deletes "${p.name}". It has not started, so nothing is lost.`
        }
        getDeleteLabel={(p) => p.name}
        getRowKey={(p) => p.slug}
        isDeleting={remove.isPending}
        loading={loading}
        onDelete={canWrite ? (p) => remove.mutate(p.slug) : undefined}
        rows={periods}
      />
      <p className="text-tertiary text-xs">
        Dates are inclusive in {timezone}. Ended periods keep their record; only
        the name and description stay editable.
      </p>
      {editing && (
        <PeriodFormDialog
          environments={environments}
          isSaving={save.isPending}
          onClose={() => setEditing(null)}
          onSave={(values) => save.mutate(values)}
          period={editing === 'new' ? null : editing}
          timezone={timezone}
        />
      )}
    </div>
  )
}

function PeriodState({
  period,
  timezone,
}: {
  period: ReleasePeriod
  timezone: string
}) {
  const today = todayIn(timezone)
  if (period.state === 'active') {
    const left = daysBetween(today, period.end_date)
    return (
      <Badge variant="warning">
        {left === 0
          ? 'Active, ends today'
          : `Active, ends in ${plural(left, 'day')}`}
      </Badge>
    )
  }
  if (period.state === 'upcoming') {
    return (
      <Badge variant="info">
        Upcoming, starts in{' '}
        {plural(daysBetween(today, period.start_date), 'day')}
      </Badge>
    )
  }
  return <Badge variant="neutral">Ended</Badge>
}
