import { type ReactNode, useState } from 'react'

import { useMutation } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createReleasePeriod,
  deleteReleasePeriod,
  patchReleasePeriod,
  type ReleasePeriod,
  type ReleasePeriodCreate,
} from '@/api/releasePeriods'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { EnvironmentBadge } from '@/components/ui/environment-badge'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { extractApiErrorDetail } from '@/lib/apiError'
import { buildDiffPatch } from '@/lib/json-patch'
import {
  daysBetween,
  formatRange,
  plural,
  todayIn,
} from '@/lib/releasePeriodDates'
import type { Environment } from '@/types'

import { AdminSection } from '../AdminSection'
import { ColumnPicker, useHiddenColumns } from '../ColumnPicker'
import { PeriodFormDialog } from './PeriodFormDialog'

const STATES = { active: 'Active', past: 'Ended', upcoming: 'Upcoming' }
const stateLabel = (state: string) =>
  STATES[state as keyof typeof STATES] ?? state

const FACET_KEYS = ['environments', 'state'] as const

const OPTIONAL_COLUMNS: [string, string][] = [
  ['dates', 'Dates'],
  ['environments', 'Blocked environments'],
  ['state', 'State'],
  ['pending', 'Pending'],
  ['approved', 'Approved'],
]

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
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('release-periods')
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

  const envName = (slug: string) => envBySlug.get(slug)?.name ?? slug
  const q = search.toLowerCase()
  const searched = periods.filter(
    (p) =>
      p.name.toLowerCase().includes(q) ||
      (p.description ?? '').toLowerCase().includes(q),
  )
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (p, key) => (key === 'state' ? [p.state] : p.environments),
    searched,
  )
  const sort = useSort(searched.filter(matches), {
    approved: (p: ReleasePeriod) => counts(p).approved,
    dates: (p: ReleasePeriod) => p.start_date,
    name: (p: ReleasePeriod) => p.name,
    pending: (p: ReleasePeriod) => counts(p).pending,
    state: (p: ReleasePeriod) => stateLabel(p.state),
  })
  const header = (
    key: 'approved' | 'dates' | 'name' | 'pending' | 'state',
    label: string,
    filter?: ReactNode,
  ) => {
    const button = (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    )
    return {
      ariaSort: sort.ariaSort(key),
      header: filter ? headerWithFilter(button, filter) : button,
      key,
    }
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load release periods"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search release periods..."
    >
      <SettingsCreateButton
        label="New release period"
        onClick={canWrite ? () => setEditing('new') : undefined}
      />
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
        columns={(
          [
            {
              ...header('name', 'Name'),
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
              ...header('dates', 'Dates'),
              render: (p) => (
                <span className="text-secondary">
                  {formatRange(p.start_date, p.end_date)}
                </span>
              ),
            },
            {
              header: headerWithFilter(
                'Blocked environments',
                facet('environments', 'Blocked environments', envName),
              ),
              key: 'environments',
              render: (p) => (
                <span className="flex flex-wrap gap-1.5">
                  {p.environments.map((slug) => (
                    <EnvironmentBadge
                      key={slug}
                      label_color={envBySlug.get(slug)?.label_color}
                      name={envName(slug)}
                      slug={slug}
                    />
                  ))}
                </span>
              ),
            },
            {
              ...header('state', 'State', facet('state', 'State', stateLabel)),
              render: (p) => <PeriodState period={p} timezone={timezone} />,
            },
            {
              ...header('pending', 'Pending'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (p) => counts(p).pending,
            },
            {
              ...header('approved', 'Approved'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (p) => counts(p).approved,
            },
          ] satisfies AdminTableColumn<ReleasePeriod>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          periods.length
            ? 'No release periods match.'
            : 'No release periods yet.'
        }
        getDeleteDescription={(p) =>
          `Deletes "${p.name}". It has not started, so nothing is lost.`
        }
        getDeleteLabel={(p) => p.name}
        getRowKey={(p) => p.slug}
        isDeleting={remove.isPending}
        loading={loading}
        onDelete={canWrite ? (p) => remove.mutate(p.slug) : undefined}
        rows={sort.sorted}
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
    </AdminSection>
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
