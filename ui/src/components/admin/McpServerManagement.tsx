import { type ReactNode, useMemo, useState } from 'react'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { KeyRound, Server, ShieldCheck, Unlock } from 'lucide-react'

import {
  createMcpServer,
  deleteMcpServer,
  listMcpServers,
  updateMcpServer,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminCrud } from '@/hooks/useAdminCrud'
import { useAdminNav } from '@/hooks/useAdminNav'
import { queryKeys } from '@/lib/queryKeys'
import type { MCPServer, MCPServerCreate, MCPServerUpdate } from '@/types'

import { AdminSection } from './AdminSection'
import { ColumnPicker, useHiddenColumns } from './ColumnPicker'
import {
  McpServerForm,
  type McpServerSaveData,
} from './mcp-servers/McpServerForm'
import {
  McpServerStatusPill,
  mcpStatusLabel,
} from './mcp-servers/McpServerStatusPill'

type Filter = 'all' | 'disabled' | 'enabled' | 'issues'

const FACET_KEYS = ['auth', 'status'] as const

const SORT = {
  auth: (srv: MCPServer) => authSummary(srv).text,
  enabled: (srv: MCPServer) => Number(srv.enabled),
  endpoint: (srv: MCPServer) => srv.url.replace(/^https?:\/\//, ''),
  server: (srv: MCPServer) => srv.name,
  status: mcpStatusLabel,
  tools: (srv: MCPServer) => srv.tools_discovered,
}

type SortKey = keyof typeof SORT

const OPTIONAL_COLUMNS: [string, string][] = [
  ['endpoint', 'Endpoint'],
  ['auth', 'Auth'],
  ['tools', 'Tools'],
  ['status', 'Status'],
  ['enabled', 'Enabled'],
]

export function McpServerManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const queryKey = queryKeys.mcpServers(orgSlug)
  const org = () => {
    if (!orgSlug) throw new Error('No organization selected')
    return orgSlug
  }
  const { editPath, goToCreate, goToList, slug, viewMode } = useAdminNav()
  const queryClient = useQueryClient()
  const [searchQuery, setSearchQuery] = useState('')
  const [filter, setFilter] = useState<Filter>('all')
  const [hidden, setHidden] = useHiddenColumns('settings-mcp-servers')

  const {
    createMutation,
    deleteMutation,
    error,
    isLoading,
    items: servers,
    updateMutation,
  } = useAdminCrud<
    MCPServer,
    MCPServerCreate,
    { data: MCPServerUpdate; id: string },
    string
  >({
    createFn: (data) => createMcpServer(org(), data),
    deleteErrorLabel: 'MCP server',
    deleteFn: (id) => deleteMcpServer(org(), id),
    listFn: orgSlug ? (signal) => listMcpServers(orgSlug, signal) : null,
    onMutationSuccess: goToList,
    queryKey,
    updateFn: ({ data, id }) => updateMcpServer(org(), id, data),
  })

  // Inline enable/disable from the list, without leaving the list view.
  const toggleMutation = useMutation({
    mutationFn: ({ enabled, id }: { enabled: boolean; id: string }) =>
      updateMcpServer(org(), id, { enabled }),
    onSuccess: () => queryClient.invalidateQueries({ queryKey }),
  })

  const selectedServer = useMemo(
    () => servers.find((srv) => srv.slug === slug) ?? null,
    [servers, slug],
  )

  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (srv: MCPServer, key) =>
      key === 'auth' ? [authSummary(srv).text] : [mcpStatusLabel(srv)],
    servers,
  )
  const filtered = servers.filter(
    (srv) =>
      matchesFilter(srv, filter) &&
      matches(srv) &&
      matchesQuery(srv, searchQuery),
  )
  const sort = useSort(filtered, SORT)
  const header = (key: SortKey, label: string, control?: ReactNode) => ({
    ariaSort: sort.ariaSort(key),
    header: headerWithFilter(
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>,
      control,
    ),
    key,
  })

  const handleSave = (payload: McpServerSaveData) => {
    if (payload.mode === 'create') {
      createMutation.mutate(payload.data)
    } else {
      updateMutation.mutate({ data: payload.data, id: payload.id })
    }
  }

  if (viewMode === 'create' || viewMode === 'edit') {
    return (
      <McpServerForm
        error={createMutation.error ?? updateMutation.error}
        isLoading={createMutation.isPending || updateMutation.isPending}
        onCancel={goToList}
        onSave={handleSave}
        server={viewMode === 'edit' ? selectedServer : null}
      />
    )
  }

  const filterChips: { count: number; key: Filter; label: string }[] = [
    { count: servers.length, key: 'all', label: 'All' },
    {
      count: servers.filter((srv) => srv.enabled).length,
      key: 'enabled',
      label: 'Enabled',
    },
    {
      count: servers.filter((srv) => !srv.enabled).length,
      key: 'disabled',
      label: 'Disabled',
    },
    {
      count: servers.filter((srv) => matchesFilter(srv, 'issues')).length,
      key: 'issues',
      label: 'With issues',
    },
  ]

  return (
    <div className="space-y-6">
      {servers.length === 0 && !isLoading && !error ? (
        <McpEmptyState onCreate={goToCreate} />
      ) : (
        <AdminSection
          error={error}
          errorTitle="Failed to load MCP servers"
          headerActions={
            <ColumnPicker
              columns={OPTIONAL_COLUMNS}
              hidden={hidden}
              onChange={setHidden}
            />
          }
          headerExtras={
            <SegmentedControl
              ariaLabel="Filter servers"
              onValueChange={(v) => setFilter(v as Filter)}
              value={filter}
            >
              {filterChips.map((chip) => (
                <SegmentedControlItem key={chip.key} value={chip.key}>
                  {chip.label}
                  <span className="text-tertiary ml-1 tabular-nums">
                    {chip.count}
                  </span>
                </SegmentedControlItem>
              ))}
            </SegmentedControl>
          }
          onSearchChange={setSearchQuery}
          search={searchQuery}
          searchPlaceholder="Search servers by name, slug, or URL..."
        >
          <SettingsCreateButton label="New MCP server" onClick={goToCreate} />
          <AdminTable
            columns={(
              [
                {
                  ...header('server', 'Server'),
                  render: (srv) => (
                    <div className="flex items-center gap-3">
                      <div className="bg-secondary text-secondary flex size-9 shrink-0 items-center justify-center rounded-lg font-mono text-xs font-semibold">
                        {monogram(srv.name)}
                      </div>
                      <div className="min-w-0">
                        <div className="text-primary flex items-center gap-2 font-medium">
                          {srv.name}
                          <span className="text-tertiary font-mono text-xs">
                            /{srv.slug}
                          </span>
                        </div>
                        {srv.description && (
                          <div className="text-tertiary max-w-sm truncate text-sm">
                            {srv.description}
                          </div>
                        )}
                      </div>
                    </div>
                  ),
                },
                {
                  ...header('endpoint', 'Endpoint'),
                  // Above the row link, so the full-URL tooltip gets hover.
                  interactive: true,
                  render: (srv) => (
                    <IconTooltip label={srv.url}>
                      <span className="text-secondary block max-w-[16rem] truncate font-mono text-xs">
                        {srv.url.replace(/^https?:\/\//, '')}
                      </span>
                    </IconTooltip>
                  ),
                },
                {
                  ...header(
                    'auth',
                    'Auth',
                    facet('auth', 'Auth', (v) => v),
                  ),
                  render: (srv) => {
                    const { Icon, text } = authSummary(srv)
                    return (
                      <span className="text-secondary inline-flex items-center gap-1.5 text-sm">
                        <Icon className="text-tertiary size-3.5" />
                        {text}
                      </span>
                    )
                  },
                },
                {
                  ...header('tools', 'Tools'),
                  cellAlign: 'right',
                  headerAlign: 'right',
                  render: (srv) => (
                    <span className="text-secondary font-mono text-sm tabular-nums">
                      {srv.tools_discovered ?? '—'}
                      {srv.ignored_tools.length > 0 && (
                        <span className="text-tertiary">
                          {' · '}
                          {srv.ignored_tools.length} hidden
                        </span>
                      )}
                    </span>
                  ),
                },
                {
                  ...header(
                    'status',
                    'Status',
                    facet('status', 'Status', (v) => v),
                  ),
                  render: (srv) => <McpServerStatusPill server={srv} />,
                },
                {
                  ...header('enabled', 'Enabled'),
                  interactive: true,
                  render: (srv) => (
                    <span
                      className="inline-flex"
                      onClick={(e) => e.stopPropagation()}
                      onKeyDown={(e) => e.stopPropagation()}
                    >
                      <Switch
                        aria-label={`${srv.enabled ? 'Disable' : 'Enable'} ${srv.name}`}
                        checked={srv.enabled}
                        disabled={toggleMutation.isPending}
                        onCheckedChange={(enabled) =>
                          toggleMutation.mutate({ enabled, id: srv.id })
                        }
                      />
                    </span>
                  ),
                },
              ] satisfies AdminTableColumn<MCPServer>[]
            ).filter((c) => !hidden.includes(c.key))}
            emptyMessage={
              filtered.length < servers.length
                ? 'No servers match your filters.'
                : 'No MCP servers configured yet.'
            }
            getDeleteLabel={(srv) => srv.name}
            getRowHref={(srv) => editPath(srv.slug)}
            getRowKey={(srv) => srv.slug}
            isDeleting={deleteMutation.isPending}
            loading={isLoading}
            onDelete={(srv) => deleteMutation.mutate(srv.id)}
            rows={sort.sorted}
          />
          <div className="text-tertiary flex items-center justify-between text-xs">
            <span>
              Showing {filtered.length} of {servers.length} servers · tools
              surface as{' '}
              <code className="bg-secondary rounded px-1 py-0.5 font-mono">
                mcp_&#123;prefix&#125;_&#123;tool&#125;
              </code>
            </span>
          </div>
        </AdminSection>
      )}
    </div>
  )
}

function authSummary(server: MCPServer): {
  Icon: typeof KeyRound
  text: string
} {
  switch (server.auth_type) {
    case 'oauth_client_credentials':
      return { Icon: ShieldCheck, text: 'OAuth · client creds' }
    case 'static':
      return {
        Icon: KeyRound,
        text: `Static · ${server.static_header ?? 'header'}`,
      }
    default:
      return { Icon: Unlock, text: 'No auth' }
  }
}

function matchesFilter(server: MCPServer, filter: Filter): boolean {
  if (filter === 'enabled') return server.enabled
  if (filter === 'disabled') return !server.enabled
  if (filter === 'issues') {
    return server.status === 'degraded' || server.status === 'unreachable'
  }
  return true
}

function matchesQuery(server: MCPServer, query: string): boolean {
  if (!query) return true
  const q = query.toLowerCase()
  return (
    server.name.toLowerCase().includes(q) ||
    server.slug.toLowerCase().includes(q) ||
    server.url.toLowerCase().includes(q) ||
    (server.description?.toLowerCase().includes(q) ?? false)
  )
}

function McpEmptyState({ onCreate }: { onCreate: () => void }) {
  return (
    <Card>
      <CardContent className="flex flex-col items-center py-16 text-center">
        <div className="bg-secondary text-tertiary mb-4 flex size-12 items-center justify-center rounded-xl">
          <Server className="size-6" />
        </div>
        <div className="text-primary text-base font-medium">
          No MCP servers configured
        </div>
        <p className="text-secondary mt-1.5 max-w-md text-sm">
          Connect a Model Context Protocol server to give the assistant access
          to external tools — GitHub, SonarQube, code search, anything that
          speaks streamable-HTTP MCP.
        </p>
        <Button
          className="bg-action text-action-foreground hover:bg-action-hover mt-5"
          onClick={onCreate}
        >
          Add your first server
        </Button>
      </CardContent>
    </Card>
  )
}

function monogram(name: string): string {
  return (name.trim() || '?').slice(0, 2).toUpperCase()
}
