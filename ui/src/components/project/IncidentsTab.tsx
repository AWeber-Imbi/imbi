import { useEffect, useMemo, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { AlertTriangle, ExternalLink, RefreshCw } from 'lucide-react'

import { searchProjectIncidents } from '@/api/endpoints'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import { formatDateTime } from '@/lib/formatDate'
import type { IncidentView } from '@/types'

interface IncidentsTabProps {
  orgSlug: string
  projectId: string
}

type RelativeRange = '1d' | '7d' | '30d' | '90d'

const RANGES: { key: RelativeRange; label: string; ms: number }[] = [
  { key: '1d', label: '1d', ms: 24 * 60 * 60_000 },
  { key: '7d', label: '7d', ms: 7 * 24 * 60 * 60_000 },
  { key: '30d', label: '30d', ms: 30 * 24 * 60 * 60_000 },
  { key: '90d', label: '90d', ms: 90 * 24 * 60 * 60_000 },
]

const STATUSES = ['triggered', 'acknowledged', 'resolved'] as const

const URGENCY_CLASS: Record<string, string> = {
  high: 'text-red-600 dark:text-red-400',
  low: 'text-amber-600 dark:text-amber-400',
}

const STATUS_CLASS: Record<string, string> = {
  acknowledged: 'text-amber-600 dark:text-amber-400',
  resolved: 'text-muted-foreground',
  triggered: 'text-red-600 dark:text-red-400',
}

const time = (value: null | string | undefined) =>
  value ? Date.parse(value) : null

const SORT = {
  incident: (i: IncidentView) => i.title || i.id,
  opened: (i: IncidentView) => time(i.created_at),
  resolved: (i: IncidentView) => time(i.resolved_at),
  status: (i: IncidentView) => i.status,
  urgency: (i: IncidentView) => i.urgency,
}
type SortKey = keyof typeof SORT

// fallow-ignore-next-line complexity
export function IncidentsTab({ orgSlug, projectId }: IncidentsTabProps) {
  const [range, setRange] = useState<RelativeRange>('7d')
  const [statuses, setStatuses] = useState<Set<string>>(() => new Set(STATUSES))
  // Accumulated rows across "Load more" cursor pages. Reset whenever the
  // filters change (handled by the effect below keyed on filterKey).
  const [accumulated, setAccumulated] = useState<IncidentView[]>([])
  const [cursor, setCursor] = useState<string | undefined>(undefined)

  const filterKey = `${range}|${[...statuses].sort().join(',')}`
  useEffect(() => {
    setAccumulated([])
    setCursor(undefined)
  }, [filterKey])

  const window = useMemo(() => {
    const ms = RANGES.find((r) => r.key === range)?.ms ?? RANGES[1].ms
    const end = new Date()
    return {
      end_time: end.toISOString(),
      start_time: new Date(end.getTime() - ms).toISOString(),
    }
  }, [range])

  const statusList = useMemo(() => [...statuses], [statuses])

  const query = useQuery({
    queryFn: ({ signal }) =>
      searchProjectIncidents(
        orgSlug,
        projectId,
        {
          cursor,
          end_time: window.end_time,
          start_time: window.start_time,
          status:
            statusList.length === STATUSES.length ? undefined : statusList,
        },
        signal,
      ),
    queryKey: ['projectIncidents', orgSlug, projectId, filterKey, cursor ?? ''],
  })

  // Append each fetched page to the accumulator. Keyed on the data
  // object identity so a refetch of the same cursor doesn't double-append.
  useEffect(() => {
    if (!query.data) return
    setAccumulated((prev) =>
      cursor ? [...prev, ...query.data.incidents] : query.data.incidents,
    )
  }, [query.data, cursor])

  const toggleStatus = (status: string) => {
    setStatuses((prev) => {
      const next = new Set(prev)
      if (next.has(status)) next.delete(status)
      else next.add(status)
      // Never allow an empty selection -- treat it as "all".
      return next.size === 0 ? new Set(STATUSES) : next
    })
  }

  const nextCursor = query.data?.next_cursor ?? null
  const sort = useSort<IncidentView, SortKey>(accumulated, SORT)
  const header = (key: SortKey, label: string) => ({
    ariaSort: sort.ariaSort(key),
    header: (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    ),
    key,
  })

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedControl
          onValueChange={(value) => setRange(value as RelativeRange)}
          value={range}
        >
          {RANGES.map((r) => (
            <SegmentedControlItem key={r.key} value={r.key}>
              {r.label}
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
        <div className="flex items-center gap-1">
          {STATUSES.map((status) => (
            <Button
              key={status}
              onClick={() => toggleStatus(status)}
              size="sm"
              variant={statuses.has(status) ? 'secondary' : 'ghost'}
            >
              {status}
            </Button>
          ))}
        </div>
        <Button
          aria-label="Refresh incidents"
          className="ml-auto"
          disabled={query.isFetching}
          onClick={() => void query.refetch()}
          size="sm"
          variant="ghost"
        >
          <RefreshCw
            className={`size-4 ${query.isFetching ? 'animate-spin' : ''}`}
          />
        </Button>
      </div>

      {query.isError ? (
        <div className="border-destructive/40 bg-destructive/5 text-destructive flex items-center gap-2 rounded-md border p-4 text-sm">
          <AlertTriangle className="size-4" />
          Failed to load incidents.
        </div>
      ) : (
        <AdminTable
          columns={[
            {
              ...header('incident', 'Incident'),
              interactive: true,
              render: (incident) => (
                <a
                  className="text-foreground inline-flex items-center gap-1 hover:text-amber-600 hover:underline hover:dark:text-amber-400"
                  href={incident.url}
                  rel="noreferrer"
                  target="_blank"
                >
                  {incident.title || incident.id}
                  <ExternalLink className="size-3 opacity-60" />
                </a>
              ),
            },
            {
              ...header('status', 'Status'),
              render: (incident) => (
                <span className={STATUS_CLASS[incident.status] ?? ''}>
                  {incident.status}
                </span>
              ),
            },
            {
              ...header('urgency', 'Urgency'),
              render: (incident) => (
                <span
                  className={
                    URGENCY_CLASS[incident.urgency ?? ''] ??
                    'text-muted-foreground'
                  }
                >
                  {incident.urgency ?? '—'}
                </span>
              ),
            },
            {
              ...header('opened', 'Opened'),
              render: (incident) => (
                <span className="text-muted-foreground">
                  {formatDateTime(incident.created_at)}
                </span>
              ),
            },
            {
              ...header('resolved', 'Resolved'),
              render: (incident) => (
                <span className="text-muted-foreground">
                  {formatDateTime(incident.resolved_at)}
                </span>
              ),
            },
          ]}
          emptyMessage="No incidents in the selected window."
          getRowKey={(incident) => incident.id}
          loading={query.isLoading && accumulated.length === 0}
          rows={sort.sorted}
          skeletonRows={6}
        />
      )}

      {nextCursor && (
        <div className="flex justify-center">
          <Button
            disabled={query.isFetching}
            onClick={() => setCursor(nextCursor)}
            size="sm"
            variant="outline"
          >
            Load more
          </Button>
        </div>
      )}
    </div>
  )
}
