import { useState } from 'react'

import { Link, useSearchParams } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  getSecretResolution,
  listSecretResolutions,
  releaseSecretResolution,
  revokeSecretProviderLease,
} from '@/api/endpoints'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { agentsPath } from '@/components/agents/agentsNav'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { extractApiErrorDetail } from '@/lib/apiError'

import { ResolutionChip } from './controls'
import { sortHeader } from './tableHeader'
import type { SecretResolution } from './types'

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

const STATES = ['active', 'released', 'expired', 'failed'] as const

const STATE_VARIANT = {
  active: 'info',
  expired: 'neutral',
  failed: 'danger',
  released: 'neutral',
} as const

/**
 * Resolutions, newest first: what is active now, Active by default. The
 * Audit tab has the history. `?resolution=<id>` shows one resolution.
 * No handle or lease id is ever shown.
 */
// fallow-ignore-next-line complexity
export function ResolutionsTab({ orgSlug }: { orgSlug: string }) {
  const queryClient = useQueryClient()
  const [params, setParams] = useSearchParams()
  const resolutionId = params.get('resolution') ?? ''
  const [state, setState] = useState<string>('active')
  const queryKey = ['secret-resolutions', orgSlug]
  const resolutionsQuery = useQuery({
    queryFn: ({ signal }) =>
      resolutionId
        ? getSecretResolution(orgSlug, resolutionId, signal).then((r) => [r])
        : listSecretResolutions(
            orgSlug,
            state === 'all' ? undefined : state,
            signal,
          ),
    queryKey: [...queryKey, resolutionId || state],
  })
  const refresh = () => queryClient.invalidateQueries({ queryKey })
  const [hidden, setHidden] = useHiddenColumns('settings-secret-resolutions')
  const { facet, matches } = useTableFacets(
    RESOLUTION_FACETS,
    resolutionFacetValues,
    resolutionsQuery.data ?? [],
  )
  const sort = useSort(
    (resolutionsQuery.data ?? []).filter(matches),
    RESOLUTION_SORT,
  )
  const releaseMutation = useMutation({
    mutationFn: (id: string) => releaseSecretResolution(orgSlug, id),
    onError,
    onSuccess: refresh,
  })
  const revokeMutation = useMutation({
    mutationFn: (id: string) => revokeSecretProviderLease(orgSlug, id),
    onError: (err: unknown) => {
      onError(err)
      void refresh()
    },
    onSuccess: refresh,
  })

  return (
    <div className="space-y-4">
      <div className="flex items-center justify-between gap-3">
        {resolutionId ? (
          <ResolutionChip
            id={resolutionId}
            onClear={() => setParams({})}
            title="Show all resolutions"
          />
        ) : (
          <SegmentedControl
            ariaLabel="State"
            onValueChange={setState}
            value={state}
          >
            {[...STATES, 'all'].map((s) => (
              <SegmentedControlItem className="capitalize" key={s} value={s}>
                {s}
              </SegmentedControlItem>
            ))}
          </SegmentedControl>
        )}
        <ColumnPicker
          columns={RESOLUTION_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      </div>
      {resolutionsQuery.error ? (
        <ErrorBanner
          error={resolutionsQuery.error}
          title="Failed to load secret resolutions"
        />
      ) : (
        <AdminTable<SecretResolution>
          actions={(row) => (
            <div className="flex gap-2">
              <Button asChild size="sm" variant="outline">
                <Link
                  to={`${agentsPath('secrets', 'audit')}?resolution=${row.id}`}
                >
                  History
                </Link>
              </Button>
              {row.state === 'active' && (
                <Button
                  disabled={releaseMutation.isPending}
                  onClick={() => releaseMutation.mutate(row.id)}
                  size="sm"
                  variant="outline"
                >
                  Release
                </Button>
              )}
              {['failed', 'pending'].includes(
                row.provider_lease.revocation_state,
              ) && (
                <Button
                  disabled={revokeMutation.isPending}
                  onClick={() => revokeMutation.mutate(row.id)}
                  size="sm"
                  variant="outline"
                >
                  Revoke lease
                </Button>
              )}
            </div>
          )}
          columns={(
            [
              {
                ...sortHeader(sort, 'reference', 'Reference'),
                render: (row) => (
                  <span className="font-mono text-xs">{row.reference}</span>
                ),
              },
              {
                ...sortHeader(
                  sort,
                  'purpose',
                  'Purpose',
                  facet('purpose', 'Purpose', (v) => v),
                ),
                render: (row) => row.purpose,
              },
              {
                ...sortHeader(
                  sort,
                  'agent',
                  'Agent',
                  facet('agent', 'Agent', (v) => v),
                ),
                render: (row) => row.agent_id,
              },
              {
                ...sortHeader(
                  sort,
                  'delivery',
                  'Delivery',
                  facet('delivery', 'Delivery', (v) => v),
                ),
                render: (row) =>
                  row.delivery_target
                    ? `${row.delivery_mode}: ${row.delivery_target}`
                    : row.delivery_mode,
              },
              {
                ...sortHeader(sort, 'state', 'State'),
                render: (row) => (
                  <Badge
                    variant={
                      STATE_VARIANT[row.state as keyof typeof STATE_VARIANT] ??
                      'neutral'
                    }
                  >
                    {row.failure_reason ?? row.state}
                  </Badge>
                ),
              },
              {
                ...sortHeader(
                  sort,
                  'lease',
                  'Lease',
                  facet('lease', 'Lease', (v) => v),
                ),
                render: (row) =>
                  row.provider_lease.revocation_state === 'not_applicable' ? (
                    <span className="text-tertiary">None</span>
                  ) : (
                    <Badge
                      variant={
                        row.provider_lease.revocation_state === 'failed'
                          ? 'danger'
                          : 'neutral'
                      }
                    >
                      {row.provider_lease.revocation_state}
                    </Badge>
                  ),
              },
              {
                ...sortHeader(sort, 'used', 'Used'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (row) =>
                  `${row.materialization_count}/${row.materialization_limit}`,
              },
              {
                ...sortHeader(sort, 'created', 'Created'),
                render: (row) => <RelativeTime value={row.created_at} />,
              },
              {
                ...sortHeader(sort, 'expires', 'Expires'),
                render: (row) => <RelativeTime value={row.expires_at} />,
              },
            ] satisfies AdminTableColumn<SecretResolution>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            state === 'active' && !resolutionId
              ? 'No active secret resolutions.'
              : 'No secret resolutions.'
          }
          getRowKey={(row) => row.id}
          loading={resolutionsQuery.isLoading}
          rows={sort.sorted}
        />
      )}
    </div>
  )
}

const RESOLUTION_FACETS = ['agent', 'delivery', 'lease', 'purpose'] as const
// The columns the user can hide; Reference always shows.
const RESOLUTION_COLUMNS: [string, string][] = [
  ['purpose', 'Purpose'],
  ['agent', 'Agent'],
  ['delivery', 'Delivery'],
  ['state', 'State'],
  ['lease', 'Lease'],
  ['used', 'Used'],
  ['created', 'Created'],
  ['expires', 'Expires'],
]
const RESOLUTION_SORT = {
  agent: (r: SecretResolution) => r.agent_id,
  created: (r: SecretResolution) => new Date(r.created_at),
  delivery: (r: SecretResolution) => r.delivery_mode,
  expires: (r: SecretResolution) => new Date(r.expires_at),
  lease: (r: SecretResolution) => r.provider_lease.revocation_state,
  purpose: (r: SecretResolution) => r.purpose,
  reference: (r: SecretResolution) => r.reference,
  state: (r: SecretResolution) => r.state,
  used: (r: SecretResolution) => r.materialization_count,
}

function resolutionFacetValues(
  r: SecretResolution,
  key: (typeof RESOLUTION_FACETS)[number],
): string[] {
  if (key === 'agent') return [r.agent_id]
  if (key === 'delivery') return [r.delivery_mode]
  if (key === 'lease') return [r.provider_lease.revocation_state]
  return [r.purpose]
}
