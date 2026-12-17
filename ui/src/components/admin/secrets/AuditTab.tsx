import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { listSecretAuditEvents } from '@/api/endpoints'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useUrlParam } from '@/hooks/useUrlParam'
import { useUrlPatch } from '@/hooks/useUrlPatch'

import { ResolutionChip } from './controls'
import { AUDIT_CATEGORIES, type SecretAuditEvent } from './types'

const RESULT_VARIANT = {
  allowed: 'success',
  denied: 'danger',
  failed: 'danger',
  succeeded: 'neutral',
} as const

const ALL = 'all'

const AUDIT_FACETS = ['actor', 'purpose'] as const
// The columns the user can hide; When always shows.
const AUDIT_COLUMNS: [string, string][] = [
  ['type', 'Event'],
  ['result', 'Result'],
  ['actor', 'Actor'],
  ['purpose', 'Purpose'],
  ['resolution', 'Resolution'],
]
const AUDIT_SORT = {
  actor: (row: SecretAuditEvent) => row.actor,
  at: (row: SecretAuditEvent) => new Date(row.at),
  purpose: (row: SecretAuditEvent) => row.purpose,
  result: (row: SecretAuditEvent) => row.result,
  type: (row: SecretAuditEvent) => row.type,
}

/**
 * The newest 100 audit events, from ClickHouse: the history. The
 * Resolutions tab shows what is active now. `?resolution=<id>` shows
 * the events of one resolution.
 */
// fallow-ignore-next-line complexity
export function AuditTab({ orgSlug }: { orgSlug: string }) {
  const [params, patch] = useUrlPatch()
  const resolutionId = params.get('resolution') ?? ''
  const [category, setCategory] = useUrlParam<string>('category', ALL, [
    ALL,
    ...Object.keys(AUDIT_CATEGORIES),
  ])
  const [result, setResult] = useUrlParam<string>('result', ALL, [
    ALL,
    ...Object.keys(RESULT_VARIANT),
  ])
  const filter = {
    resolution_id: resolutionId,
    result: result === ALL ? '' : result,
    type:
      category === ALL
        ? []
        : [...AUDIT_CATEGORIES[category as keyof typeof AUDIT_CATEGORIES]],
  }
  const auditQuery = useQuery({
    queryFn: ({ signal }) => listSecretAuditEvents(orgSlug, filter, signal),
    queryKey: ['secret-audit-events', orgSlug, filter],
  })
  const [hidden, setHidden] = useHiddenColumns('settings-secret-audit')
  const { facet, matches } = useTableFacets(
    AUDIT_FACETS,
    (row: SecretAuditEvent, key) => [key === 'actor' ? row.actor : row.purpose],
    auditQuery.data ?? [],
    hidden,
  )
  const sort = useSort((auditQuery.data ?? []).filter(matches), AUDIT_SORT)

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <FilterSelect
          all="All categories"
          label="Category"
          onChange={setCategory}
          options={Object.keys(AUDIT_CATEGORIES)}
          value={category}
        />
        <FilterSelect
          all="All results"
          label="Result"
          onChange={setResult}
          options={Object.keys(RESULT_VARIANT)}
          value={result}
        />
        {resolutionId && (
          <ResolutionChip
            id={resolutionId}
            onClear={() => patch({ resolution: null })}
            title="Show the events of all resolutions"
          />
        )}
        <div className="ml-auto">
          <ColumnPicker
            columns={AUDIT_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        </div>
      </div>
      {auditQuery.error ? (
        <ErrorBanner
          error={auditQuery.error}
          title="Failed to load audit events"
        />
      ) : (
        <AdminTable<SecretAuditEvent>
          columns={
            [
              {
                ...sortHeader(sort, 'at', 'When'),
                render: (row) => <RelativeTime value={row.at} />,
              },
              {
                ...sortHeader(sort, 'type', 'Event'),
                render: (row) => <span className="font-mono">{row.type}</span>,
              },
              {
                ...sortHeader(sort, 'result', 'Result'),
                render: (row) => (
                  <Badge
                    variant={
                      RESULT_VARIANT[
                        row.result as keyof typeof RESULT_VARIANT
                      ] ?? 'neutral'
                    }
                  >
                    {row.reason ? `${row.result}: ${row.reason}` : row.result}
                  </Badge>
                ),
              },
              {
                ...sortHeader(sort, 'actor', 'Actor', facet('actor', 'Actor')),
                render: (row) => row.actor,
              },
              {
                ...sortHeader(
                  sort,
                  'purpose',
                  'Purpose',
                  facet('purpose', 'Purpose'),
                ),
                render: (row) => row.purpose,
              },
              {
                header: 'Resolution',
                interactive: true,
                key: 'resolution',
                render: (row) =>
                  row.resolution_id && (
                    <IconTooltip label="Open the resolution">
                      <Link
                        className="text-info font-mono text-xs hover:underline"
                        to={`${agentsPath('secrets', 'resolutions')}?resolution=${row.resolution_id}`}
                      >
                        {row.resolution_id.slice(0, 8)}
                      </Link>
                    </IconTooltip>
                  ),
              },
            ] satisfies AdminTableColumn<SecretAuditEvent>[]
          }
          emptyMessage="No audit events."
          getRowKey={(row) => row.event_id}
          hiddenColumns={hidden}
          loading={auditQuery.isLoading}
          rows={sort.sorted}
        />
      )}
    </div>
  )
}

function FilterSelect({
  all,
  label,
  onChange,
  options,
  value,
}: {
  all: string
  label: string
  onChange: (value: string) => void
  options: string[]
  value: string
}) {
  return (
    <Select onValueChange={onChange} value={value}>
      <SelectTrigger aria-label={label} className="h-8 w-44">
        <SelectValue />
      </SelectTrigger>
      <SelectContent>
        <SelectItem value={ALL}>{all}</SelectItem>
        {options.map((o) => (
          <SelectItem key={o} value={o}>
            <span className="capitalize">{o}</span>
          </SelectItem>
        ))}
      </SelectContent>
    </Select>
  )
}
