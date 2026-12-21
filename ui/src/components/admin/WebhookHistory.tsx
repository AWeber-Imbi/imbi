import { useMemo, useState } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  type AdminEventsFilters,
  type EventRecord,
  listWebhooks,
} from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import {
  RefreshControl,
  toRefetchInterval,
} from '@/components/ui/refresh-control'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Sk } from '@/components/ui/skeleton'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useInfiniteWebhookEvents } from '@/hooks/useInfiniteWebhookEvents'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import { useUrlParam, useUrlSearch } from '@/hooks/useUrlParam'
import { useWebhookEvent } from '@/hooks/useWebhookEvent'
import { queryKeys } from '@/lib/queryKeys'

import { WebhookHistoryRow } from './WebhookHistoryRow'

const TIME_RANGES = [
  { label: 'Last 24 hours', value: '24h' },
  { label: 'Last 7 days', value: '7d' },
  { label: 'Last 30 days', value: '30d' },
  { label: 'All time', value: 'all' },
] as const

type TimeRange = (typeof TIME_RANGES)[number]['value']

// Auto-refresh choices, in seconds. 0 turns it off.
const INTERVALS = [
  ['Off', 0],
  ['30s', 30],
  ['1m', 60],
  ['5m', 300],
  ['15m', 900],
  ['30m', 1800],
] as const

interface WebhookHistoryProps {
  eventId?: string
}

// fallow-ignore-next-line complexity
export function WebhookHistory({ eventId }: WebhookHistoryProps) {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const { projectsById } = useProjectsSlimMap(orgSlug)

  const [webhookId, setWebhookId] = useUrlParam('webhook', '')
  const [eventType, setEventType] = useUrlSearch('event_type')
  const [projectId, setProjectId] = useUrlParam('project', '')
  const [timeRange, setTimeRange] = useUrlParam<TimeRange>(
    'range',
    '7d',
    TIME_RANGES.map((r) => r.value),
  )
  const [interval, setInterval] = useState(0)

  // fallow-ignore-next-line complexity
  const filters: AdminEventsFilters = useMemo(() => {
    // Always scope to the webhook category. The gateway records every
    // inbound delivery with `type='webhook'`; the per-source label
    // (e.g. `pull_request`) sits in `metadata.event_type` and the API
    // exposes that as the `event_type` query parameter.
    const f: AdminEventsFilters = { type: 'webhook' }
    if (webhookId) f.webhook_id = webhookId
    if (eventType) f.event_type = eventType
    if (projectId) f.project_id = projectId
    const since = sinceFromRange(timeRange)
    if (since) f.since = since
    return f
  }, [webhookId, eventType, projectId, timeRange])

  const {
    data,
    error,
    fetchNextPage,
    hasNextPage,
    isFetching,
    isFetchingNextPage,
    isLoading,
    refetch,
  } = useInfiniteWebhookEvents(orgSlug, filters, toRefetchInterval(interval))

  const pinnedQuery = useWebhookEvent(orgSlug, eventId)

  // The options come from the organization's webhooks, not from the
  // loaded rows: a busy webhook fills every loaded page, so a quiet one
  // would never show in the list.
  const { data: webhooks = [], isError: webhooksFailed } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listWebhooks(orgSlug, signal),
    queryKey: queryKeys.webhooks(orgSlug),
  })
  const webhookOptions = useMemo(
    () => [...webhooks].sort((a, b) => a.name.localeCompare(b.name)),
    [webhooks],
  )

  const projectLabel = (event: EventRecord) =>
    projectsById.get(event.project_id)?.slug ?? event.project_id

  return (
    <div className="space-y-4">
      <div className="flex flex-wrap items-end gap-2">
        <div className="min-w-40">
          <label
            className="text-secondary mb-1 block text-xs"
            htmlFor="wh-webhook"
          >
            Webhook
          </label>
          <Select
            onValueChange={(v) => setWebhookId(v === '__all' ? '' : v)}
            value={webhookId || '__all'}
          >
            <SelectTrigger className="h-8" id="wh-webhook">
              <SelectValue placeholder="All webhooks" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all">All webhooks</SelectItem>
              {webhookOptions.map((w) => (
                <SelectItem key={w.id} value={w.id}>
                  {w.name}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
          {webhooksFailed ? (
            <p className="text-danger mt-1 text-xs" role="alert">
              Could not load webhooks
            </p>
          ) : null}
        </div>
        <div className="min-w-40">
          <label
            className="text-secondary mb-1 block text-xs"
            htmlFor="wh-type"
          >
            Event type
          </label>
          <Input
            className="h-8"
            id="wh-type"
            onChange={(e) => setEventType(e.target.value)}
            placeholder="e.g. pull_request"
            value={eventType}
          />
        </div>
        <div className="min-w-40">
          <label
            className="text-secondary mb-1 block text-xs"
            htmlFor="wh-project"
          >
            Project
          </label>
          <Select
            onValueChange={(v) => setProjectId(v === '__all' ? '' : v)}
            value={projectId || '__all'}
          >
            <SelectTrigger className="h-8" id="wh-project">
              <SelectValue placeholder="All projects" />
            </SelectTrigger>
            <SelectContent>
              <SelectItem value="__all">All projects</SelectItem>
              {Array.from(projectsById.values())
                .sort((a, b) => a.slug.localeCompare(b.slug))
                .map((p) => (
                  <SelectItem key={p.id} value={p.id}>
                    {p.slug}
                  </SelectItem>
                ))}
            </SelectContent>
          </Select>
        </div>
        <div className="min-w-35">
          <label
            className="text-secondary mb-1 block text-xs"
            htmlFor="wh-range"
          >
            Time range
          </label>
          <Select
            onValueChange={(v) => setTimeRange(v as TimeRange)}
            value={timeRange}
          >
            <SelectTrigger className="h-8" id="wh-range">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {TIME_RANGES.map((r) => (
                <SelectItem key={r.value} value={r.value}>
                  {r.label}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </div>
        <div className="ml-auto flex items-center gap-2">
          {interval > 0 && (data?.pages.length ?? 0) > 1 ? (
            <span className="text-tertiary text-xs">
              Auto-refresh paused while older events are loaded. Change a filter
              to resume.
            </span>
          ) : null}
          <RefreshControl
            interval={interval}
            intervals={INTERVALS}
            isFetching={isFetching}
            onIntervalChange={setInterval}
            onRefresh={() => void refetch()}
          />
        </div>
      </div>

      {pinnedQuery.data ? (
        <div className="space-y-2">
          <div className="text-secondary text-xs font-medium uppercase">
            Pinned event
          </div>
          <WebhookHistoryRow
            defaultOpen
            event={pinnedQuery.data}
            projectLabel={projectLabel(pinnedQuery.data)}
          />
        </div>
      ) : null}
      {eventId && pinnedQuery.isError ? (
        <ErrorBanner
          error={pinnedQuery.error}
          title={`Could not load event ${eventId}`}
        />
      ) : null}

      {isLoading ? (
        <WebhookHistorySkeleton />
      ) : error ? (
        <ErrorBanner error={error} title="Failed to load webhook events" />
      ) : (
        <div className="space-y-2">
          {(data?.entries ?? []).length === 0 ? (
            <div className="text-secondary py-12 text-center text-sm">
              No webhook events match the current filters.
            </div>
          ) : (
            (data?.entries ?? []).map((event) => (
              <WebhookHistoryRow
                event={event}
                key={event.id}
                projectLabel={projectLabel(event)}
              />
            ))
          )}
          <div className="flex justify-center pt-2">
            {hasNextPage ? (
              <Button
                disabled={isFetchingNextPage}
                onClick={() => void fetchNextPage()}
                size="sm"
                variant="outline"
              >
                {isFetchingNextPage ? 'Loading...' : 'Load more'}
              </Button>
            ) : isFetching ? (
              <span className="text-secondary text-xs">Refreshing...</span>
            ) : null}
          </div>
        </div>
      )}
    </div>
  )
}

function sinceFromRange(range: TimeRange): string | undefined {
  if (range === 'all') return undefined
  const now = Date.now()
  const ms =
    range === '24h'
      ? 24 * 60 * 60 * 1000
      : range === '7d'
        ? 7 * 24 * 60 * 60 * 1000
        : 30 * 24 * 60 * 60 * 1000
  return new Date(now - ms).toISOString()
}

function WebhookHistorySkeleton() {
  return (
    <div className="space-y-2">
      {[0, 1, 2, 3, 4, 5].map((i) => (
        <div
          className="flex items-center gap-3 rounded-md border border-slate-200 bg-white px-4 py-3"
          key={i}
        >
          <Sk circle h={16} w={16} />
          <Sk line w={150} />
          <Sk h={18} r={4} w={70} />
          <Sk line w={110} />
          <Sk line w={90} />
          <Sk className="ml-auto" h={18} r={4} w={100} />
        </div>
      ))}
    </div>
  )
}
