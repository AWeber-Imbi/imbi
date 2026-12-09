import { useMemo, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Blocks, Package, Plus } from 'lucide-react'
import { toast } from 'sonner'

import {
  deleteIntegration,
  listIntegrations,
  listPluginPackages,
} from '@/api/endpoints'
import { SettingsCreateButton } from '@/components/settings/SettingsCreateButton'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAdminNav } from '@/hooks/useAdminNav'
import { extractApiErrorDetail } from '@/lib/apiError'
import { capabilityMeta, orderCapabilities } from '@/lib/capabilities'
import { queryKeys } from '@/lib/queryKeys'
import { statusBadgeVariant } from '@/lib/status-colors'
import { cn } from '@/lib/utils'
import type { Integration } from '@/types'

import { AdminSection } from '../AdminSection'
import { ColumnPicker, useHiddenColumns } from '../ColumnPicker'
import { IntegrationDetail } from './IntegrationDetail'
import { IntegrationWizard } from './IntegrationWizard'

const UNAVAILABLE = 'plugin unavailable'

const FACET_KEYS = ['capability', 'plugin', 'status'] as const

const OPTIONAL_COLUMNS: [string, string][] = [
  ['capabilities', 'Capabilities'],
  ['status', 'Status'],
]

interface IntegrationsFirstRunProps {
  onNew: () => void
  quickStart: { name: string; slug: string }[]
}

// fallow-ignore-next-line complexity
export function IntegrationsManagement() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const queryClient = useQueryClient()
  const { detailPath, goToCreate, goToDetail, goToList, slug, viewMode } =
    useAdminNav()

  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('settings-integrations')

  const {
    data: integrations = [],
    error,
    isLoading,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listIntegrations(orgSlug!, signal),
    queryKey: orgSlug ? queryKeys.integrations(orgSlug) : ['integrations'],
  })

  // Enabled plugin packages back the first-run quick-start cards and the
  // "plugin unavailable" degraded state.
  const { data: plugins = [] } = useQuery({
    queryFn: ({ signal }) => listPluginPackages(signal),
    queryKey: queryKeys.pluginPackages(),
    staleTime: 60 * 1000,
  })

  const enabledPluginSlugs = useMemo(
    () => new Set(plugins.filter((p) => p.enabled).map((p) => p.slug)),
    [plugins],
  )

  // A plugin with no capabilities (for example one that only adds a
  // secret provider) cannot back an Integration.
  const integrationPlugins = useMemo(
    () => plugins.filter((p) => p.enabled && p.capabilities.length > 0),
    [plugins],
  )

  const pluginIconBySlug = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of plugins) if (p.icon) map.set(p.slug, p.icon)
    return map
  }, [plugins])

  const deleteMutation = useMutation({
    mutationFn: (integration: Integration) =>
      deleteIntegration(orgSlug!, integration.slug),
    onError: (err) => {
      toast.error(`Failed to delete integration: ${extractApiErrorDetail(err)}`)
    },
    onSuccess: () => {
      if (orgSlug) {
        void queryClient.invalidateQueries({
          queryKey: queryKeys.integrations(orgSlug),
        })
      }
    },
  })

  const selected = useMemo(
    () => integrations.find((i) => i.slug === slug) ?? null,
    [integrations, slug],
  )

  const statusOf = (i: Integration) =>
    enabledPluginSlugs.has(i.plugin) ? i.status : UNAVAILABLE
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (i: Integration, key) =>
      key === 'plugin'
        ? [i.plugin]
        : key === 'status'
          ? [statusOf(i)]
          : enabledCapabilities(i),
    integrations,
  )
  const q = search.trim().toLowerCase()
  const filtered = integrations.filter(
    (i) =>
      matches(i) && `${i.name} ${i.slug} ${i.plugin}`.toLowerCase().includes(q),
  )
  // ponytail: statusOf reads the plugin list, so the sort reruns each
  // render; fine for a page of integrations.
  const sort = useSort(filtered, {
    name: (i: Integration) => i.name,
    status: statusOf,
  })

  if (viewMode === 'create') {
    return (
      <IntegrationWizard
        onCancel={goToList}
        onCreated={(created) => goToDetail(created.slug)}
        plugins={integrationPlugins}
      />
    )
  }

  if (viewMode === 'detail' || viewMode === 'edit') {
    return (
      <IntegrationDetail
        onBack={goToList}
        // Seed from the list while the detail query loads.
        seed={selected}
        slug={slug ?? ''}
      />
    )
  }

  // First-run experience: no integrations at all.
  if (!isLoading && !error && integrations.length === 0) {
    return (
      <IntegrationsFirstRun
        onNew={goToCreate}
        quickStart={integrationPlugins.slice(0, 4)}
      />
    )
  }

  const columns: AdminTableColumn<Integration>[] = [
    {
      ariaSort: sort.ariaSort('name'),
      header: headerWithFilter(
        <SortButton column="name" sort={sort}>
          Name
        </SortButton>,
        facet('plugin', 'Plugin', (v) => v),
      ),
      key: 'name',
      render: (i) => {
        const unavailable = !enabledPluginSlugs.has(i.plugin)
        const icon = pluginIconBySlug.get(i.plugin)
        return (
          <div className="flex min-w-0 items-center gap-3">
            {icon ? (
              <EntityIcon
                className="text-tertiary size-5 shrink-0"
                icon={icon}
              />
            ) : (
              <Blocks className="text-tertiary size-5 shrink-0" />
            )}
            <div className="flex min-w-0 flex-col">
              <span
                className={cn(
                  'truncate font-semibold',
                  unavailable ? 'text-tertiary' : 'text-primary',
                )}
              >
                {i.name}
              </span>
              {i.id && (
                <span className="text-tertiary truncate font-mono text-xs">
                  {i.id}
                </span>
              )}
            </div>
          </div>
        )
      },
    },
    {
      header: headerWithFilter(
        'Capabilities',
        facet('capability', 'Capability', (k) => capabilityMeta(k)?.label ?? k),
      ),
      // Stack above the full-row link overlay so the icon tooltips get hover.
      interactive: true,
      key: 'capabilities',
      render: (i) => {
        const kinds = enabledCapabilities(i)
        if (kinds.length === 0) {
          return <span className="text-tertiary text-sm">—</span>
        }
        return (
          <div className="text-tertiary flex flex-wrap items-center gap-2.5">
            {kinds.map((kind) => {
              const meta = capabilityMeta(kind)
              if (!meta) return null
              const Icon = meta.icon
              return (
                <IconTooltip key={kind} label={meta.label}>
                  <span aria-label={meta.label}>
                    <Icon className="size-4" />
                  </span>
                </IconTooltip>
              )
            })}
          </div>
        )
      },
    },
    {
      ariaSort: sort.ariaSort('status'),
      cellAlign: 'center',
      header: headerWithFilter(
        <SortButton column="status" sort={sort}>
          Status
        </SortButton>,
        facet('status', 'Status', (v) => v),
      ),
      headerAlign: 'center',
      key: 'status',
      render: (i) =>
        enabledPluginSlugs.has(i.plugin) ? (
          <Badge variant={statusBadgeVariant(i.status)}>{i.status}</Badge>
        ) : (
          <Badge variant="warning">{UNAVAILABLE}</Badge>
        ),
    },
  ]

  return (
    <AdminSection
      error={error}
      errorTitle="Failed to load integrations"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Filter integrations…"
    >
      <SettingsCreateButton label="New integration" onClick={goToCreate} />
      <AdminTable<Integration>
        columns={columns.filter((c) => !hidden.includes(c.key))}
        emptyMessage={
          filtered.length < integrations.length
            ? 'No integrations match your filter.'
            : 'No integrations yet.'
        }
        getDeleteLabel={(i) => i.name}
        getRowHref={(i) => detailPath(i.slug)}
        getRowKey={(i) => i.slug}
        isDeleting={deleteMutation.isPending}
        loading={isLoading}
        onDelete={(i) => deleteMutation.mutate(i)}
        rows={sort.sorted}
      />
    </AdminSection>
  )
}

// Capability kinds that are enabled on an integration, in display order.
function enabledCapabilities(integration: Integration): string[] {
  return orderCapabilities(
    Object.entries(integration.capabilities)
      .filter(([, toggle]) => toggle.enabled)
      .map(([kind]) => kind),
  )
}

function IntegrationsFirstRun({
  onNew,
  quickStart,
}: IntegrationsFirstRunProps) {
  return (
    <Card>
      <CardContent className="flex flex-col items-center px-10 py-14 text-center">
        <div className="bg-secondary text-tertiary mb-4 flex size-13 items-center justify-center rounded-xl">
          <Blocks className="size-6" />
        </div>
        <div className="text-primary text-lg font-semibold">
          No integrations yet
        </div>
        <div className="text-secondary mt-1.5 max-w-md text-sm">
          Connect GitHub, AWS, and other platforms to your projects. Pick a
          plugin, name the connection, and flip on what you want.
        </div>
        <Button
          className="bg-action text-action-foreground hover:bg-action-hover mt-5"
          onClick={onNew}
        >
          <Plus className="mr-2 size-4" />
          New integration
        </Button>
        {quickStart.length > 0 && (
          <>
            <div className="text-tertiary mt-9 mb-3 text-xs font-semibold tracking-wide uppercase">
              Quick start
            </div>
            <div className="grid w-full max-w-2xl grid-cols-2 gap-3 md:grid-cols-4">
              {quickStart.map((p) => (
                <Button
                  className="border-secondary bg-primary hover:border-primary h-auto flex-col items-start gap-1.5 rounded-lg p-3.5 text-left font-normal whitespace-normal"
                  key={p.slug}
                  onClick={onNew}
                  variant="outline"
                >
                  <span className="text-primary inline-flex items-center gap-2 text-sm font-semibold">
                    <Package className="text-secondary size-4" />
                    {p.name}
                  </span>
                  <span className="text-tertiary font-mono text-xs">
                    {p.slug}
                  </span>
                </Button>
              ))}
            </div>
          </>
        )}
      </CardContent>
    </Card>
  )
}
