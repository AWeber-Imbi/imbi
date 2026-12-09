import { useState } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  createEgressDestination,
  deleteEgressDestination,
  getEgressSyncStatus,
  listEgressDestinations,
  updateEgressDestination,
} from '@/api/endpoints'
import { PageCreateButton } from '@/components/PageActions'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { useTableFacets } from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { useAuth } from '@/hooks/useAuth'
import { useHasPermission } from '@/hooks/useHasPermission'
import { formatRelativeDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'
import type { EgressDestination, EgressDestinationCreate } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import { EgressDestinationForm } from './egress-destinations/EgressDestinationForm'
import { formatPorts } from './egress-destinations/ports'

/**
 * The egress destinations of the selected organization. A destination
 * is pending until the egress sync makes the network policy of its
 * current generation. Only platform administrators see the time of the
 * last sync.
 */
export function EgressDestinationManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const canWrite = useHasPermission('egress_destination:write', orgSlug)
  const isAdmin = useAuth().user?.is_admin === true
  const { editPath, goToCreate, goToList, slug, viewMode } = useAdminNav()
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('settings-egress')
  const sync = useQuery({
    enabled: isAdmin,
    queryFn: ({ signal }) => getEgressSyncStatus(signal),
    queryKey: queryKeys.egressSyncStatus(),
  })
  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items,
    updateMutation,
  } = useAdminCrud<
    EgressDestination,
    EgressDestinationCreate,
    EgressDestinationCreate,
    string
  >({
    createFn: (body) => createEgressDestination(orgSlug, body),
    deleteErrorLabel: 'egress destination',
    deleteFn: (slug) => deleteEgressDestination(orgSlug, slug),
    extraInvalidateKeys: [
      queryKeys.egressDestinationChangesAll(),
      queryKeys.egressDestinationsAll(),
    ],
    listFn: orgSlug
      ? (signal) => listEgressDestinations(orgSlug, signal)
      : null,
    onMutationSuccess: goToList,
    queryKey: queryKeys.egressDestinations(orgSlug),
    // The API compares the values: an unchanged field changes nothing.
    updateFn: ({ slug, ...body }) =>
      updateEgressDestination(orgSlug, slug, body),
  })

  const query = search.toLowerCase()
  const searched = items.filter(
    (d) =>
      d.slug.includes(query) ||
      d.name.toLowerCase().includes(query) ||
      [...d.cidrs, ...d.hostnames].some((c) => c.includes(query)),
  )
  const { facet, matches } = useTableFacets(
    EGRESS_FACETS,
    egressFacetValues,
    searched,
    hidden,
  )
  const sort = useSort(searched.filter(matches), EGRESS_SORT)

  if (viewMode === 'create' || viewMode === 'edit') {
    const mutation = viewMode === 'create' ? createMutation : updateMutation
    const destination = items.find((d) => d.slug === slug) ?? null
    if (viewMode === 'edit' && !destination) {
      return <p className="text-tertiary text-sm">Loading…</p>
    }
    return (
      <EgressDestinationForm
        destination={destination}
        error={mutation.error}
        isLoading={mutation.isPending}
        onCancel={goToList}
        onSave={(body) => mutation.mutate(body)}
        orgSlug={orgSlug}
      />
    )
  }

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load egress destinations"
      headerActions={
        <ColumnPicker
          columns={EGRESS_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      headerExtras={
        isAdmin && (
          <span className="text-tertiary text-xs whitespace-nowrap">
            Last sync:{' '}
            {sync.data?.synced_at
              ? formatRelativeDate(sync.data.synced_at)
              : sync.isLoading
                ? '…'
                : 'never'}
          </span>
        )
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search destinations..."
    >
      {canWrite && (
        <PageCreateButton label="New destination" onClick={goToCreate} />
      )}
      <AdminTable
        canDelete={(d) =>
          !canWrite
            ? { allowed: false, reason: 'Needs egress_destination:write' }
            : d.agents.length
              ? { allowed: false, reason: `Used by ${d.agents.join(', ')}` }
              : { allowed: true }
        }
        columns={
          [
            {
              ...sortHeader(sort, 'name', 'Destination'),
              render: (d) => (
                <div>
                  <div className="text-primary">{d.name}</div>
                  <div className="text-tertiary font-mono text-xs">
                    {d.slug}
                  </div>
                </div>
              ),
            },
            {
              ...sortHeader(sort, 'cidrs', 'CIDRs / host names'),
              render: (d) => (
                <span className="font-mono text-xs">
                  {[...d.cidrs, ...d.hostnames].join(', ')}
                </span>
              ),
            },
            {
              ...sortHeader(sort, 'ports', 'Ports'),
              render: (d) => (
                <span className="font-mono text-xs">
                  {formatPorts(d.ports)}
                </span>
              ),
            },
            {
              ...sortHeader(
                sort,
                'scope',
                'Scope',
                facet('scope', 'Scope', (v) =>
                  v === GLOBAL ? 'Global' : 'Selected by agents',
                ),
              ),
              render: (d) =>
                d.global ? (
                  <Badge variant="info">global</Badge>
                ) : (
                  <span className="text-secondary text-xs">agents</span>
                ),
            },
            {
              ...sortHeader(
                sort,
                'generation',
                'Generation',
                facet('generation', 'Sync state', (v) =>
                  v === 'pending' ? 'Pending' : 'Applied',
                ),
              ),
              render: (d) => (
                <span className="flex items-center gap-2 font-mono text-xs">
                  g{d.generation}
                  {d.pending && (
                    <IconTooltip
                      label={`Applied: ${d.applied_generation == null ? 'none' : `g${d.applied_generation}`}`}
                    >
                      <Badge tabIndex={0} variant="warning">
                        pending
                      </Badge>
                    </IconTooltip>
                  )}
                </span>
              ),
            },
            {
              ...sortHeader(sort, 'agents', 'Agents'),
              cellAlign: 'right',
              render: (d) => d.agents.length,
            },
          ] satisfies AdminTableColumn<EgressDestination>[]
        }
        emptyMessage={
          items.length
            ? 'No destinations match.'
            : 'No egress destinations yet.'
        }
        getDeleteLabel={(d) => d.name}
        getRowHref={(d) => editPath(d.slug)}
        getRowKey={(d) => d.slug}
        hiddenColumns={hidden}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={(d) => deleteMutation.mutate(d.slug)}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

const GLOBAL = '__global'
const AGENTS = '__agents'
const EGRESS_FACETS = ['generation', 'scope'] as const
// The columns the user can hide; Destination always shows.
const EGRESS_COLUMNS: [string, string][] = [
  ['cidrs', 'CIDRs / host names'],
  ['ports', 'Ports'],
  ['scope', 'Scope'],
  ['generation', 'Generation'],
  ['agents', 'Agents'],
]
const EGRESS_SORT = {
  agents: (d: EgressDestination) => d.agents.length,
  cidrs: (d: EgressDestination) => [...d.cidrs, ...d.hostnames].join(', '),
  generation: (d: EgressDestination) => d.generation,
  name: (d: EgressDestination) => d.name,
  ports: (d: EgressDestination) => formatPorts(d.ports),
  scope: (d: EgressDestination) => (d.global ? GLOBAL : AGENTS),
}

function egressFacetValues(
  d: EgressDestination,
  key: (typeof EGRESS_FACETS)[number],
): string[] {
  if (key === 'generation') return [d.pending ? 'pending' : 'applied']
  return [d.global ? GLOBAL : AGENTS]
}
