import { type ReactNode, useMemo, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { Blocks } from 'lucide-react'
import { toast } from 'sonner'

import {
  listIntegrations,
  listPluginPackages,
  setPluginPackageEnabled,
} from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { EntityIcon } from '@/components/ui/entity-icon'
import { SortButton, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { extractApiErrorDetail } from '@/lib/apiError'
import { capabilityMeta } from '@/lib/capabilities'
import { settingsPath } from '@/lib/nav'
import { queryKeys } from '@/lib/queryKeys'
import type { PluginPackage } from '@/types'

// fallow-ignore-next-line complexity
export function PluginsManagement() {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug

  const [toDisable, setToDisable] = useState<null | PluginPackage>(null)
  const [hidden, setHidden] = useHiddenColumns('settings-plugins')
  const [search, setSearch] = useState('')

  const {
    data: plugins = [],
    error,
    isLoading,
  } = useQuery({
    queryFn: ({ signal }) => listPluginPackages(signal),
    queryKey: queryKeys.pluginPackages(),
    staleTime: 60 * 1000,
  })

  // Integration counts are per current organization (integrations are
  // org-scoped; plugins are installed system-wide).
  const { data: integrations = [] } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listIntegrations(orgSlug!, signal),
    queryKey: orgSlug ? queryKeys.integrations(orgSlug) : ['integrations'],
  })

  const countByPlugin = useMemo(() => {
    const counts: Record<string, number> = {}
    for (const i of integrations) {
      counts[i.plugin] = (counts[i.plugin] ?? 0) + 1
    }
    return counts
  }, [integrations])

  const setEnabled = useMutation({
    mutationFn: ({ enabled, slug }: { enabled: boolean; slug: string }) =>
      setPluginPackageEnabled(slug, enabled),
    onError: (err) =>
      toast.error(extractApiErrorDetail(err) ?? 'Failed to update plugin'),
    onSuccess: (_data, { enabled, slug }) => {
      toast.success(`${slug} ${enabled ? 'enabled' : 'disabled'}`)
      void queryClient.invalidateQueries({
        queryKey: queryKeys.pluginPackages(),
      })
      setToDisable(null)
    },
  })

  const q = search.trim().toLowerCase()
  const searched = plugins.filter(
    (p) => !q || `${p.name} ${p.slug}`.toLowerCase().includes(q),
  )
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, searched)
  const sortKeys = useMemo(
    () => ({
      integrations: (p: PluginPackage) => countByPlugin[p.slug] ?? 0,
      name: (p: PluginPackage) => p.name,
      status: (p: PluginPackage) => statusOf(p),
    }),
    [countByPlugin],
  )
  const sort = useSort(searched.filter(matches), sortKeys)
  const header = (
    key: keyof typeof sortKeys,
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
    <div className="space-y-6">
      <p className="text-secondary text-sm">
        Installed plugin packages. Plugins are installed with the server
        deployment — there is no install or uninstall from here.
      </p>

      <AdminSection
        error={error}
        errorTitle="Failed to load plugins"
        headerActions={
          <ColumnPicker
            columns={OPTIONAL_COLUMNS}
            hidden={hidden}
            onChange={setHidden}
          />
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Search plugins..."
      >
        <AdminTable
          columns={(
            [
              {
                ...header('name', 'Plugin'),
                render: (plugin) => (
                  <div className="flex items-center gap-3">
                    {plugin.icon ? (
                      <EntityIcon
                        className="text-tertiary size-6 shrink-0"
                        icon={plugin.icon}
                      />
                    ) : (
                      <Blocks className="text-tertiary size-6 shrink-0" />
                    )}
                    <div>
                      <div className="text-primary font-semibold">
                        {plugin.name}
                      </div>
                      <div className="flex items-center gap-2">
                        <span className="text-tertiary font-mono text-xs">
                          {plugin.slug}
                        </span>
                        <span className="text-muted-foreground font-mono text-xs">
                          {plugin.package_version}
                        </span>
                      </div>
                    </div>
                  </div>
                ),
              },
              {
                header: headerWithFilter(
                  'Capabilities',
                  facet(
                    'capabilities',
                    'Capabilities',
                    (k) => capabilityMeta(k)?.label ?? k,
                  ),
                ),
                key: 'capabilities',
                render: (plugin) => (
                  <div className="text-tertiary flex flex-wrap items-center gap-2">
                    {plugin.capabilities.length === 0 ? (
                      <span className="text-muted-foreground text-sm">—</span>
                    ) : (
                      plugin.capabilities.map((cap) => {
                        const meta = capabilityMeta(cap.kind)
                        if (!meta) return null
                        const Icon = meta.icon
                        return (
                          <IconTooltip key={cap.kind} label={cap.label}>
                            <span aria-label={cap.label}>
                              <Icon className="size-4" />
                            </span>
                          </IconTooltip>
                        )
                      })
                    )}
                  </div>
                ),
              },
              {
                ...header('integrations', 'Integrations'),
                interactive: (plugin) => (countByPlugin[plugin.slug] ?? 0) > 0,
                render: (plugin) => {
                  const count = countByPlugin[plugin.slug] ?? 0
                  return count > 0 ? (
                    <Button
                      className="h-auto p-0 text-sm"
                      onClick={() => navigate(settingsPath('integrations'))}
                      variant="link"
                    >
                      {count}
                    </Button>
                  ) : (
                    <span className="text-muted-foreground text-sm">None</span>
                  )
                },
              },
              {
                ...header(
                  'status',
                  'Status',
                  facet('status', 'Status', (s) => s),
                ),
                cellAlign: 'center',
                headerAlign: 'center',
                render: (plugin) => (
                  <Badge variant={plugin.enabled ? 'success' : 'warning'}>
                    {statusOf(plugin)}
                  </Badge>
                ),
              },
              {
                cellAlign: 'right',
                header: 'Enabled',
                headerAlign: 'right',
                interactive: true,
                key: 'enabled',
                render: (plugin) => (
                  <div className="flex justify-end">
                    <Switch
                      aria-label={`Toggle ${plugin.name}`}
                      checked={plugin.enabled}
                      disabled={setEnabled.isPending}
                      onCheckedChange={(next) => {
                        if (next) {
                          setEnabled.mutate({
                            enabled: true,
                            slug: plugin.slug,
                          })
                        } else {
                          setToDisable(plugin)
                        }
                      }}
                    />
                  </div>
                ),
              },
            ] satisfies AdminTableColumn<PluginPackage>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            plugins.length === 0
              ? 'No plugins are installed.'
              : 'No plugins match these filters.'
          }
          getRowKey={(plugin) => plugin.slug}
          loading={isLoading}
          rows={sort.sorted}
        />
      </AdminSection>

      <ConfirmDialog
        confirmLabel="Disable"
        description={
          toDisable
            ? `Disable ${toDisable.name}? ${
                countByPlugin[toDisable.slug] ?? 0
              } integration(s) in this organization will go inactive. Configuration is preserved and the plugin can be re-enabled at any time.`
            : ''
        }
        onCancel={() => {
          if (!setEnabled.isPending) setToDisable(null)
        }}
        onConfirm={() => {
          if (toDisable) {
            setEnabled.mutate({ enabled: false, slug: toDisable.slug })
          }
        }}
        open={toDisable !== null}
        title="Disable plugin"
      />
    </div>
  )
}

const FACET_KEYS = ['capabilities', 'status'] as const

// The columns the user can hide; Plugin always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['capabilities', 'Capabilities'],
  ['integrations', 'Integrations'],
  ['status', 'Status'],
  ['enabled', 'Enabled'],
]

function facetValues(
  p: PluginPackage,
  key: (typeof FACET_KEYS)[number],
): string[] {
  if (key === 'status') return [statusOf(p)]
  return p.capabilities.map((c) => c.kind)
}

function statusOf(p: PluginPackage) {
  return p.enabled ? 'enabled' : 'disabled'
}
