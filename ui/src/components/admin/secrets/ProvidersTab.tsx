import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createSecretProvider,
  deleteSecretProvider,
  listSecretProviders,
  listSecretProviderTypes,
  testSecretProvider,
  updateSecretProvider,
} from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { toTitleCase } from '@/components/admin/blueprints/blueprint-schema-utils'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { PageCreateButton } from '@/components/PageActions'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { sortHeader, useSort } from '@/components/ui/sortable'
import { StatusBadge } from '@/components/ui/status-badge'
import { Switch } from '@/components/ui/switch'
import { useTableFacets } from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useUrlSearch } from '@/hooks/useUrlParam'
import { extractApiErrorDetail } from '@/lib/apiError'

import { CopyId } from './CopyId'
import { ProviderDialog } from './ProviderDialog'
import type {
  SecretProvider,
  SecretProviderCreate,
  SecretProviderPatch,
} from './types'

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

// fallow-ignore-next-line complexity
export function ProvidersTab({ orgSlug }: { orgSlug: string }) {
  const queryClient = useQueryClient()
  // 'new' for the create form, a row for the edit form.
  const [editing, setEditing] = useState<'new' | null | SecretProvider>(null)
  const queryKey = ['secret-providers', orgSlug]
  const providersQuery = useQuery({
    queryFn: ({ signal }) => listSecretProviders(orgSlug, signal),
    queryKey,
  })
  const typesQuery = useQuery({
    queryFn: ({ signal }) => listSecretProviderTypes(orgSlug, signal),
    queryKey: ['secret-provider-types', orgSlug],
  })
  const typeLabels = new Map(
    (typesQuery.data ?? []).map((t) => [t.type, t.label]),
  )
  const typeLabel = (type: string) => typeLabels.get(type) ?? toTitleCase(type)
  const [search, setSearch] = useUrlSearch()
  const [hidden, setHidden] = useHiddenColumns('settings-secret-providers')
  const q = search.trim().toLowerCase()
  const searched = (providersQuery.data ?? []).filter(
    (p) => !q || `${p.name} ${p.id} ${p.type}`.toLowerCase().includes(q),
  )
  const { facet, matches } = useTableFacets(
    PROVIDER_FACETS,
    providerFacetValues,
    searched,
    hidden,
  )
  const sort = useSort(searched.filter(matches), PROVIDER_SORT)
  const refresh = () => queryClient.invalidateQueries({ queryKey })

  const saveMutation = useMutation({
    mutationFn: ({
      body,
      id,
    }: {
      body: Record<string, unknown>
      id?: string
    }) =>
      id
        ? updateSecretProvider(orgSlug, id, body as SecretProviderPatch)
        : createSecretProvider(orgSlug, body as SecretProviderCreate),
    onSuccess: () => void refresh(),
  })
  const open = (target: 'new' | SecretProvider) => {
    saveMutation.reset()
    setEditing(target)
  }
  const row = editing === 'new' ? undefined : (editing ?? undefined)
  const enableMutation = useMutation({
    mutationFn: ({ enabled, id }: { enabled: boolean; id: string }) =>
      updateSecretProvider(orgSlug, id, { enabled }),
    onError,
    onSuccess: refresh,
  })
  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteSecretProvider(orgSlug, id),
    onError,
    onSuccess: refresh,
  })
  const testMutation = useMutation({
    mutationFn: (id: string) => testSecretProvider(orgSlug, id),
    onError,
    onSuccess: (result) => {
      if (result.status === 'healthy') {
        toast.success('Provider is healthy')
      } else {
        toast.error(`Provider is unhealthy: ${result.reason ?? 'unknown'}`)
      }
      void refresh()
    },
  })

  return (
    <AdminSection
      errorTitle="Failed to load secret providers"
      headerActions={
        <ColumnPicker
          columns={PROVIDER_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search providers..."
    >
      <PageCreateButton label="New provider" onClick={() => open('new')} />
      <AdminTable<SecretProvider>
        actions={(row) => (
          <>
            <Button onClick={() => open(row)} size="sm" variant="outline">
              Edit
            </Button>
            <TestButton
              disabled={testMutation.isPending}
              onClick={() => testMutation.mutate(row.id)}
              row={row}
            />
          </>
        )}
        columns={
          [
            {
              ...sortHeader(sort, 'name', 'Name'),
              render: (row) => row.name,
            },
            {
              header: 'Id',
              interactive: true,
              key: 'id',
              render: (row) => <CopyId id={row.id} />,
            },
            {
              ...sortHeader(
                sort,
                'type',
                'Type',
                facet('type', 'Type', typeLabel),
              ),
              render: (row) => typeLabel(row.type),
            },
            {
              ...sortHeader(
                sort,
                'health',
                'Health',
                facet('health', 'Health', (h) => HEALTH_LABEL[h] ?? h),
              ),
              render: (row) =>
                !canTest(row) ? (
                  <span className="text-tertiary">No test</span>
                ) : row.health_status ? (
                  <StatusBadge
                    status={
                      row.health_status === 'healthy' ? 'success' : 'danger'
                    }
                  >
                    {row.health_reason ?? row.health_status}
                  </StatusBadge>
                ) : (
                  <span className="text-tertiary">Not tested</span>
                ),
            },
            {
              ...sortHeader(sort, 'checked', 'Checked'),
              render: (row) =>
                canTest(row) ? (
                  <RelativeTime value={row.health_checked_at} />
                ) : (
                  <span className="text-tertiary">—</span>
                ),
            },
            {
              ...sortHeader(
                sort,
                'enabled',
                'Enabled',
                facet('enabled', 'Enabled', (e) => ENABLED_LABEL[e] ?? e),
              ),
              interactive: true,
              render: (row) => (
                <Switch
                  aria-label={`Enable ${row.name}`}
                  checked={row.enabled}
                  onCheckedChange={(enabled) =>
                    enableMutation.mutate({ enabled, id: row.id })
                  }
                />
              ),
            },
          ] satisfies AdminTableColumn<SecretProvider>[]
        }
        emptyMessage={
          providersQuery.data?.length
            ? 'No providers match.'
            : 'No secret providers.'
        }
        getRowKey={(row) => row.id}
        getRowLabel={(row) => row.name}
        hiddenColumns={hidden}
        isDeleting={deleteMutation.isPending}
        loading={providersQuery.isLoading}
        onDelete={(row) => deleteMutation.mutate(row.id)}
        rows={sort.sorted}
      />
      {editing && (
        <ProviderDialog
          error={saveMutation.error}
          isPending={saveMutation.isPending}
          onClose={() => setEditing(null)}
          onSubmit={(body) =>
            // Close in a per-call callback: open() resets the mutation,
            // so a stale save does not close a newer dialog.
            saveMutation.mutate(
              { body, id: row?.id },
              { onSuccess: () => setEditing(null) },
            )
          }
          original={row}
          types={typesQuery.data ?? []}
        />
      )}
    </AdminSection>
  )
}

/** Whether the provider type has a health check that Test can run. */
const canTest = (row: SecretProvider) =>
  row.capabilities.includes('health_check')

const ENABLED_LABEL: Record<string, string> = { no: 'Disabled', yes: 'Enabled' }
const HEALTH_LABEL: Record<string, string> = {
  healthy: 'Healthy',
  'no-test': 'No test',
  'not-tested': 'Not tested',
  unhealthy: 'Unhealthy',
}
const PROVIDER_FACETS = ['enabled', 'health', 'type'] as const
// The columns the user can hide; Name always shows.
const PROVIDER_COLUMNS: [string, string][] = [
  ['id', 'Id'],
  ['type', 'Type'],
  ['health', 'Health'],
  ['checked', 'Checked'],
  ['enabled', 'Enabled'],
]
const PROVIDER_SORT = {
  checked: (row: SecretProvider) =>
    row.health_checked_at ? new Date(row.health_checked_at) : null,
  enabled: (row: SecretProvider) => (row.enabled ? 1 : 0),
  health: (row: SecretProvider) => providerFacetValues(row, 'health')[0],
  name: (row: SecretProvider) => row.name,
  type: (row: SecretProvider) => row.type,
}

function providerFacetValues(
  row: SecretProvider,
  key: (typeof PROVIDER_FACETS)[number],
): string[] {
  if (key === 'type') return [row.type]
  if (key === 'enabled') return [row.enabled ? 'yes' : 'no']
  if (!canTest(row)) return ['no-test']
  if (!row.health_status) return ['not-tested']
  return [row.health_status === 'healthy' ? 'healthy' : 'unhealthy']
}

/** Test runs the health check; a type with none says so on hover. */
function TestButton({
  disabled,
  onClick,
  row,
}: {
  disabled: boolean
  onClick: () => void
  row: SecretProvider
}) {
  const button = (
    <Button
      disabled={disabled || !canTest(row)}
      onClick={onClick}
      size="sm"
      variant="outline"
    >
      Test
    </Button>
  )
  return canTest(row) ? (
    button
  ) : (
    <IconTooltip label="This provider type has no test">
      {/* A span, so the tooltip also shows on a disabled button. */}
      <span className="inline-flex" tabIndex={0}>
        {button}
      </span>
    </IconTooltip>
  )
}
