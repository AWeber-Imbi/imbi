import { useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  createSecretGrant,
  deleteSecretGrant,
  getProjectsSlim,
  listAgents,
  listSecretBindings,
  listSecretGrants,
  listWorkflows,
  updateSecretGrant,
} from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import { useTableFacets } from '@/components/ui/table-controls'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'

import { CopyId } from './CopyId'
import { GrantDialog } from './GrantDialog'
import { sortHeader } from './tableHeader'
import {
  type SecretGrant,
  type SecretGrantCreate,
  type SecretGrantPatch,
  titleList,
} from './types'

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

// fallow-ignore-next-line complexity
export function GrantsTab({ orgSlug }: { orgSlug: string }) {
  const queryClient = useQueryClient()
  // 'new' for the create form, a row for the edit form.
  const [editing, setEditing] = useState<'new' | null | SecretGrant>(null)
  const queryKey = ['secret-grants', orgSlug]
  const grantsQuery = useQuery({
    queryFn: ({ signal }) => listSecretGrants(orgSlug, signal),
    queryKey,
  })
  const bindingsQuery = useQuery({
    queryFn: ({ signal }) => listSecretBindings(orgSlug, signal),
    queryKey: ['secret-bindings', orgSlug],
  })
  const agentsQuery = useQuery({
    queryFn: ({ signal }) => listAgents(orgSlug, signal),
    queryKey: queryKeys.agents(orgSlug),
  })
  const workflowsQuery = useQuery({
    queryFn: ({ signal }) => listWorkflows(orgSlug, signal),
    queryKey: queryKeys.workflows(orgSlug),
  })
  const projectsQuery = useQuery({
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: ['projects', orgSlug, 'slim'],
  })
  const projectNames = new Map(
    (projectsQuery.data ?? []).map((p) => [p.id, p.name]),
  )
  const references = new Map(
    (bindingsQuery.data ?? []).map((b) => [b.id, b.reference]),
  )
  const agentNames = new Map(
    (agentsQuery.data ?? []).map((a) => [a.id, a.name]),
  )
  const workflowNames = new Map(
    (workflowsQuery.data ?? []).map((w) => [w.id, w.name]),
  )
  const refresh = () => queryClient.invalidateQueries({ queryKey })
  const agentList = (g: SecretGrant) =>
    g.agent_ids.map((id) => agentNames.get(id) ?? id).join(', ')
  const workflowList = (g: SecretGrant) =>
    g.workflow_ids.map((id) => workflowNames.get(id) ?? id).join(', ')
  const bindingList = (g: SecretGrant) =>
    g.binding_ids.map((id) => references.get(id) ?? id).join(', ')
  const projectList = (g: SecretGrant) =>
    g.project_ids.map((id) => projectNames.get(id) ?? id).join(', ') || 'Any'
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('settings-secret-grants')
  const grants = grantsQuery.data ?? []
  const q = search.trim().toLowerCase()
  const searched = grants.filter(
    (g) =>
      !q ||
      [g.id, g.description ?? '', agentList(g), workflowList(g), bindingList(g)]
        .join(' ')
        .toLowerCase()
        .includes(q),
  )
  const { facet, matches } = useTableFacets(
    GRANT_FACETS,
    grantFacetValues,
    searched,
  )
  // Rebuilt each render: the name maps come from four queries.
  const sort = useSort(searched.filter(matches), {
    agents: agentList,
    bindings: bindingList,
    delivery: (g: SecretGrant) => titleList(g.delivery_modes),
    enabled: (g: SecretGrant) => (g.enabled ? 1 : 0),
    projects: projectList,
    purposes: (g: SecretGrant) => titleList(g.purposes),
    ttl: (g: SecretGrant) => g.max_ttl_seconds,
    workflows: workflowList,
  })
  const nameOf = (names: Map<string, string>) => (id: string) =>
    names.get(id) ?? id

  const saveMutation = useMutation({
    mutationFn: ({
      body,
      id,
    }: {
      body: Record<string, unknown>
      id?: string
    }) =>
      id
        ? updateSecretGrant(orgSlug, id, body as SecretGrantPatch)
        : createSecretGrant(orgSlug, body as SecretGrantCreate),
    onSuccess: () => void refresh(),
  })
  const open = (target: 'new' | SecretGrant) => {
    saveMutation.reset()
    setEditing(target)
  }
  const row = editing === 'new' ? undefined : (editing ?? undefined)
  const enableMutation = useMutation({
    mutationFn: ({ enabled, id }: { enabled: boolean; id: string }) =>
      updateSecretGrant(orgSlug, id, { enabled }),
    onError,
    onSuccess: refresh,
  })
  const deleteMutation = useMutation({
    mutationFn: (id: string) => deleteSecretGrant(orgSlug, id),
    onError,
    onSuccess: refresh,
  })

  return (
    <AdminSection
      errorTitle="Failed to load secret grants"
      headerActions={
        <ColumnPicker
          columns={GRANT_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search grants..."
    >
      <SettingsCreateButton label="New grant" onClick={() => open('new')} />
      <AdminTable<SecretGrant>
        actions={(row) => (
          <Button onClick={() => open(row)} size="sm" variant="outline">
            Edit
          </Button>
        )}
        columns={(
          [
            {
              header: 'Id',
              interactive: true,
              key: 'id',
              render: (row) => <CopyId id={row.id} />,
            },
            {
              ...sortHeader(
                sort,
                'agents',
                'Agents',
                facet('agents', 'Agent', nameOf(agentNames)),
              ),
              render: agentList,
            },
            {
              ...sortHeader(
                sort,
                'workflows',
                'Workflows',
                facet('workflows', 'Workflow', nameOf(workflowNames)),
              ),
              render: workflowList,
            },
            {
              ...sortHeader(
                sort,
                'bindings',
                'Bindings',
                facet('bindings', 'Binding', nameOf(references)),
              ),
              render: (row) => (
                <span className="font-mono text-xs">{bindingList(row)}</span>
              ),
            },
            {
              ...sortHeader(sort, 'projects', 'Projects'),
              render: projectList,
            },
            {
              ...sortHeader(
                sort,
                'purposes',
                'Purposes',
                facet('purposes', 'Purpose', (p) => titleList([p])),
              ),
              render: (row) => titleList(row.purposes),
            },
            {
              ...sortHeader(
                sort,
                'delivery',
                'Delivery',
                facet('delivery', 'Delivery', (d) => titleList([d])),
              ),
              render: (row) => titleList(row.delivery_modes),
            },
            {
              ...sortHeader(sort, 'ttl', 'Max TTL'),
              cellAlign: 'right',
              headerAlign: 'right',
              render: (row) => `${row.max_ttl_seconds}s`,
            },
            {
              ...sortHeader(
                sort,
                'enabled',
                'Enabled',
                facet('enabled', 'Enabled', (e) =>
                  e === 'yes' ? 'Enabled' : 'Disabled',
                ),
              ),
              interactive: true,
              render: (row) => (
                <Switch
                  aria-label="Enable grant"
                  checked={row.enabled}
                  onCheckedChange={(enabled) =>
                    enableMutation.mutate({ enabled, id: row.id })
                  }
                />
              ),
            },
          ] satisfies AdminTableColumn<SecretGrant>[]
        ).filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          grants.length
            ? 'No grants match.'
            : 'No secret grants. Without a grant, every request is denied.'
        }
        getRowKey={(row) => row.id}
        getRowLabel={(row) => row.description || 'this grant'}
        isDeleting={deleteMutation.isPending}
        loading={grantsQuery.isLoading}
        onDelete={(row) => deleteMutation.mutate(row.id)}
        rows={sort.sorted}
      />
      {editing && (
        <GrantDialog
          agents={(agentsQuery.data ?? []).map((a) => ({
            label: a.name,
            value: a.id,
          }))}
          bindings={bindingsQuery.data ?? []}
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
          projects={(projectsQuery.data ?? [])
            .map((p) => ({
              hint: p.project_types.map((t) => t.name).join(', '),
              label: p.name,
              value: p.id,
            }))
            .sort((a, b) => a.label.localeCompare(b.label))}
          purposes={(grantsQuery.data ?? []).flatMap((g) => g.purposes)}
          workflows={(workflowsQuery.data ?? []).map((w) => ({
            label: w.name,
            value: w.id,
          }))}
        />
      )}
    </AdminSection>
  )
}

const GRANT_FACETS = [
  'agents',
  'bindings',
  'delivery',
  'enabled',
  'purposes',
  'workflows',
] as const
// The columns the user can hide.
const GRANT_COLUMNS: [string, string][] = [
  ['id', 'Id'],
  ['agents', 'Agents'],
  ['workflows', 'Workflows'],
  ['bindings', 'Bindings'],
  ['projects', 'Projects'],
  ['purposes', 'Purposes'],
  ['delivery', 'Delivery'],
  ['ttl', 'Max TTL'],
  ['enabled', 'Enabled'],
]

function grantFacetValues(
  g: SecretGrant,
  key: (typeof GRANT_FACETS)[number],
): string[] {
  if (key === 'agents') return g.agent_ids
  if (key === 'bindings') return g.binding_ids
  if (key === 'delivery') return g.delivery_modes
  if (key === 'enabled') return [g.enabled ? 'yes' : 'no']
  if (key === 'purposes') return g.purposes
  return g.workflow_ids
}
