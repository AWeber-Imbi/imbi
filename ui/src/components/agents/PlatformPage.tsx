import { type ReactNode, useState } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { RefreshCw } from 'lucide-react'
import { toast } from 'sonner'

import {
  createAgentMarketplace,
  deleteAgentMarketplace,
  getAgentPlatformConfig,
  listAgentMarketplaces,
  putAgentPlatformConfig,
  setAgentMarketplaceBinding,
  syncAgentMarketplace,
} from '@/api/endpoints'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { BindingReferenceSelect } from '@/components/admin/secrets/BindingReferenceSelect'
import { ServicePromptTab } from '@/components/admin/ServicePromptTab'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Alert } from '@/components/ui/alert'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { Sk } from '@/components/ui/skeleton'
import { SortButton, useSort } from '@/components/ui/sortable'
import { Switch } from '@/components/ui/switch'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { Textarea } from '@/components/ui/textarea'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { formatRelativeDate } from '@/lib/formatDate'
import { queryKeys } from '@/lib/queryKeys'
import type {
  AgentMarketplace,
  AgentPlatformConfig,
  AgentPlatformConfigResponse,
} from '@/types'

import { isGitHubAppBinding } from './access'
import {
  parseLabels,
  parseSettingsText,
  SETTINGS_HELP,
  SETTINGS_PATHS,
  settingsText,
} from './agentDraft'
import { Field } from './OverviewTab'

const MODES: AgentPlatformConfig['permission_mode'][] = [
  'plan',
  'default',
  'acceptEdits',
  'bypassPermissions',
]

const MARKETPLACE_SORT = {
  marketplace: (m: AgentMarketplace) => m.slug,
  plugins: (m: AgentMarketplace) => m.plugins?.length ?? 0,
  synced: (m: AgentMarketplace) =>
    m.synced_at ? Date.parse(m.synced_at) : null,
}

type MarketplaceSortKey = keyof typeof MARKETPLACE_SORT

const MARKETPLACE_COLUMNS: [string, string][] = [
  ['binding', 'GitHub App binding'],
  ['plugins', 'Plugins'],
  ['head', 'Head'],
  ['synced', 'Synced'],
]

/** The base configuration card while it loads. */
function ConfigSkeleton() {
  return (
    <Card aria-busy className="flex flex-col gap-5 p-5">
      <div className="flex flex-col gap-1.5">
        <Sk h={15} w={150} />
        <Sk h={11} w={260} />
      </div>
      {[0, 1, 2, 3, 4].map((i) => (
        <div className="flex flex-col gap-1.5" key={i}>
          <Sk h={12} w={120} />
          <Sk h={36} r={6} w="100%" />
        </div>
      ))}
    </Card>
  )
}

function syncState(m: AgentMarketplace): string {
  if (m.sync_error) return 'Sync failed'
  return m.synced_at ? 'Synced' : 'Never synced'
}

const onError = (err: unknown) => toast.error(extractApiErrorDetail(err))

interface ConfigForm {
  allowedTools: string
  approvalTools: string
  claudeSettings: string
  config: AgentPlatformConfig
  deniedTools: string
}

/**
 * The organization's base agent configuration and its plugin
 * marketplaces (ADR 0022). Agents can only narrow the configuration.
 * Each save writes a new version; a task pins the version it starts
 * with.
 */
export function PlatformPage() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug
  const canWrite = useHasPermission('agent_platform_config:write', orgSlug)
  const config = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getAgentPlatformConfig(orgSlug!, signal),
    queryKey: queryKeys.agentPlatformConfig(orgSlug ?? ''),
  })
  const marketplaces = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listAgentMarketplaces(orgSlug!, signal),
    queryKey: queryKeys.agentMarketplaces(orgSlug ?? ''),
  })

  if (!orgSlug) {
    return (
      <div className="text-tertiary p-8 text-center">
        Select an organization to see its agent platform.
      </div>
    )
  }
  return (
    <div className="flex flex-col gap-6">
      {!canWrite && (
        <Alert>
          You can read this page. Changes need the agent_platform_config:write
          permission.
        </Alert>
      )}
      {(config.error || marketplaces.error) && (
        <ErrorBanner
          error={config.error ?? marketplaces.error}
          title="Failed to load the agent platform"
        />
      )}
      <MarketplacesCard
        canWrite={canWrite}
        loading={marketplaces.isLoading}
        marketplaces={marketplaces.data ?? []}
        orgSlug={orgSlug}
      />
      {config.isLoading && <ConfigSkeleton />}
      {config.data && (
        <ConfigCard
          canWrite={canWrite}
          // A new version resets the form to what the API stored.
          key={config.data.version ?? 0}
          marketplaces={marketplaces.data ?? []}
          orgSlug={orgSlug}
          stored={config.data}
        />
      )}
      <Card className="flex flex-col gap-4 p-5">
        <div className="text-[15px] font-medium">Workflow descriptions</div>
        <ServicePromptTab
          label="Workflow description"
          note={
            <>
              When a save changes the name, steps, or connections of a workflow,
              imbi-api writes its description with the version that
              imbi-api/workflow-description@stable points at and the model of
              that version. Without the prompt, it uses its built-in prompt and
              its default Anthropic model. Every organization uses this prompt.
              Run imbi-api setup-prompts to create a missing prompt.
            </>
          }
          service="imbi-api"
          slug="workflow-description"
        />
      </Card>
      <Card className="flex flex-col gap-4 p-5">
        <div className="text-[15px] font-medium">Agent descriptions</div>
        <ServicePromptTab
          label="Agent description"
          note={
            <>
              When a save changes the name, system prompt, tools, or subagents
              of an agent, imbi-api writes its description with the version that
              imbi-api/agent-description@stable points at and the model of that
              version. Without the prompt, it uses its built-in prompt and its
              default Anthropic model. Every organization uses this prompt. Run
              imbi-api setup-prompts to create a missing prompt.
            </>
          }
          service="imbi-api"
          slug="agent-description"
        />
      </Card>
    </div>
  )
}

function MarketplacesCard({
  canWrite,
  loading,
  marketplaces,
  orgSlug,
}: {
  canWrite: boolean
  loading: boolean
  marketplaces: AgentMarketplace[]
  orgSlug: string
}) {
  const queryClient = useQueryClient()
  const [slug, setSlug] = useState('')
  const [url, setUrl] = useState('')
  const refresh = () =>
    queryClient.invalidateQueries({
      queryKey: queryKeys.agentMarketplaces(orgSlug),
    })
  const report = (m: AgentMarketplace) => {
    if (m.sync_error) toast.error(`Sync of ${m.slug} failed: ${m.sync_error}`)
    else toast.success(`Synced ${m.slug}: ${m.plugins?.length ?? 0} plugins`)
  }
  const create = useMutation({
    mutationFn: () => createAgentMarketplace(orgSlug, { slug, url }),
    onError,
    onSuccess: (m) => {
      setSlug('')
      setUrl('')
      report(m)
      void refresh()
    },
  })
  const sync = useMutation({
    mutationFn: (s: string) => syncAgentMarketplace(orgSlug, s),
    onError,
    onSuccess: (m) => {
      report(m)
      void refresh()
    },
  })
  const bind = useMutation({
    mutationFn: ({ binding, slug }: { binding: null | string; slug: string }) =>
      setAgentMarketplaceBinding(orgSlug, slug, binding),
    onError,
    onSuccess: () => void refresh(),
  })
  const remove = useMutation({
    mutationFn: (s: string) => deleteAgentMarketplace(orgSlug, s),
    onError,
    onSuccess: () => void refresh(),
  })
  const [hidden, setHidden] = useHiddenColumns('settings-marketplaces')
  const { facet, matches } = useTableFacets(
    ['sync'] as const,
    (m: AgentMarketplace) => [syncState(m)],
    marketplaces,
  )
  const sort = useSort(marketplaces.filter(matches), MARKETPLACE_SORT)
  const header = (
    key: MarketplaceSortKey,
    label: string,
    control?: ReactNode,
  ) => ({
    ariaSort: sort.ariaSort(key),
    header: headerWithFilter(
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>,
      control,
    ),
    key,
  })

  return (
    <Card className="overflow-hidden p-0">
      <div className="border-tertiary border-b px-5 py-3.5">
        <div className="text-[15px] font-medium">Plugin marketplaces</div>
        <p className="text-tertiary text-xs">
          Claude Code plugin marketplaces, read through the organization's
          GitHub integration at the head of the default branch. Runners clone a
          marketplace with its GitHub App binding, or else with the agent's own;
          an agent needs a marketplace_fetch grant on the binding.
        </p>
      </div>
      <div className="flex justify-end px-5 pt-3">
        <ColumnPicker
          columns={MARKETPLACE_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      </div>
      <div className="p-5 pt-3">
        <AdminTable
          actions={
            canWrite
              ? (m) => (
                  <Button
                    aria-label={`Sync ${m.slug}`}
                    disabled={sync.isPending}
                    onClick={() => sync.mutate(m.slug)}
                    size="sm"
                    variant="ghost"
                  >
                    <RefreshCw className="size-3.5" />
                  </Button>
                )
              : undefined
          }
          columns={(
            [
              {
                ...header('marketplace', 'Marketplace'),
                render: (m) => (
                  <div className="min-w-0">
                    <div className="flex items-center gap-2">
                      <span className="text-sm font-medium">{m.slug}</span>
                      {m.name && (
                        <span className="text-tertiary font-mono text-xs">
                          {m.name}
                        </span>
                      )}
                    </div>
                    <div className="text-secondary truncate font-mono text-xs">
                      {m.url}
                    </div>
                  </div>
                ),
              },
              {
                header: 'GitHub App binding',
                interactive: true,
                key: 'binding',
                render: (m) => (
                  <div className="w-56">
                    <BindingReferenceSelect
                      disabled={!canWrite || bind.isPending}
                      emptyLabel="Agent's GitHub App"
                      filter={isGitHubAppBinding}
                      label={`GitHub App binding of ${m.slug}`}
                      onChange={(binding) =>
                        bind.mutate({ binding, slug: m.slug })
                      }
                      orgSlug={orgSlug}
                      value={m.github_app_binding ?? null}
                    />
                  </div>
                ),
              },
              {
                ...header('plugins', 'Plugins'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (m) => (
                  <span className="text-secondary text-xs">
                    {m.plugins?.length ?? 0}
                  </span>
                ),
              },
              {
                header: 'Head',
                key: 'head',
                render: (m) => (
                  <span className="text-tertiary font-mono text-xs">
                    {m.head_sha?.slice(0, 7) ?? '—'}
                  </span>
                ),
              },
              {
                ...header(
                  'synced',
                  'Synced',
                  facet('sync', 'Sync', (v) => v),
                ),
                // Above the row, so the sync error tooltip gets hover.
                interactive: true,
                render: (m) =>
                  m.sync_error ? (
                    <IconTooltip label={m.sync_error}>
                      <Badge variant="danger">sync failed</Badge>
                    </IconTooltip>
                  ) : (
                    <span className="text-tertiary text-xs whitespace-nowrap">
                      {m.synced_at ? formatRelativeDate(m.synced_at) : 'never'}
                    </span>
                  ),
              },
            ] satisfies AdminTableColumn<AgentMarketplace>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage="No marketplaces."
          getDeleteLabel={(m) => m.slug}
          getRowKey={(m) => m.slug}
          isDeleting={remove.isPending}
          loading={loading}
          onDelete={canWrite ? (m) => remove.mutate(m.slug) : undefined}
          rows={sort.sorted}
        />
      </div>
      {canWrite && (
        <form
          className="border-tertiary flex items-end gap-3 border-t px-5 py-3"
          onSubmit={(e) => {
            e.preventDefault()
            create.mutate()
          }}
        >
          <Field htmlFor="marketplace-slug" label="Slug">
            <Input
              id="marketplace-slug"
              onChange={(e) => setSlug(e.target.value)}
              placeholder="claude-code"
              value={slug}
            />
          </Field>
          <div className="flex-1">
            <Field htmlFor="marketplace-url" label="Git URL">
              <Input
                id="marketplace-url"
                onChange={(e) => setUrl(e.target.value)}
                placeholder="https://github.com/anthropics/claude-code"
                value={url}
              />
            </Field>
          </div>
          <Button disabled={!slug || !url || create.isPending} type="submit">
            Add marketplace
          </Button>
        </form>
      )}
    </Card>
  )
}

const csv = (values?: null | string[]) => (values ?? []).join(', ')

function ConfigCard({
  canWrite,
  marketplaces,
  orgSlug,
  stored,
}: {
  canWrite: boolean
  marketplaces: AgentMarketplace[]
  orgSlug: string
  stored: AgentPlatformConfigResponse
}) {
  const queryClient = useQueryClient()
  const [form, setForm] = useState<ConfigForm>(() => ({
    allowedTools:
      stored.config.allowed_tools == null
        ? ''
        : csv(stored.config.allowed_tools),
    approvalTools: csv(stored.config.approval_tools),
    claudeSettings: settingsText(stored.config.claude_settings),
    config: stored.config,
    deniedTools: csv(stored.config.denied_tools),
  }))
  const [settingsError, setSettingsError] = useState('')
  const config = form.config
  const setConfig = (patch: Partial<AgentPlatformConfig>) =>
    setForm((f) => ({ ...f, config: { ...f.config, ...patch } }))
  const sandbox = {
    allow_unsandboxed_commands:
      config.sandbox?.allow_unsandboxed_commands ?? true,
    enabled: config.sandbox?.enabled ?? false,
  }
  const allowed = new Set(config.allowed_marketplaces ?? [])
  const defaults = config.default_plugins ?? []
  const enforced = config.enforced ?? []

  const save = useMutation({
    mutationFn: (body: AgentPlatformConfig) =>
      putAgentPlatformConfig(orgSlug, body),
    onError,
    onSuccess: (saved) => {
      toast.success(`Saved version ${saved.version}`)
      queryClient.setQueryData(queryKeys.agentPlatformConfig(orgSlug), saved)
    },
  })

  const onSave = () => {
    const claudeSettings = parseSettingsText(form.claudeSettings)
    if (claudeSettings === null) {
      setSettingsError('Enter a JSON object')
      return
    }
    setSettingsError('')
    save.mutate({
      ...config,
      allowed_tools: form.allowedTools.trim()
        ? parseLabels(form.allowedTools)
        : null,
      approval_tools: parseLabels(form.approvalTools),
      claude_settings: claudeSettings,
      denied_tools: parseLabels(form.deniedTools),
    })
  }

  const toggleDefault = (marketplace: string, plugin: string, on: boolean) =>
    setConfig({
      default_plugins: on
        ? [
            ...defaults,
            { marketplace, mcp_servers: [], plugin, server_settings: {} },
          ]
        : defaults.filter(
            (p) => !(p.marketplace === marketplace && p.plugin === plugin),
          ),
    })

  return (
    <Card className="flex flex-col gap-5 p-5">
      <div className="flex items-center gap-3">
        <div>
          <div className="text-[15px] font-medium">Base configuration</div>
          <p className="text-tertiary text-xs">
            {stored.version
              ? `Version ${stored.version}, saved ${formatRelativeDate(stored.created_at ?? '')} by ${stored.created_by}`
              : 'No version yet. The defaults apply.'}
          </p>
        </div>
        {canWrite && (
          <Button
            className="ml-auto"
            disabled={save.isPending}
            onClick={onSave}
          >
            Save version
          </Button>
        )}
      </div>
      <fieldset className="grid grid-cols-3 gap-4" disabled={!canWrite}>
        <Field
          help="Agents can set a stricter mode only."
          htmlFor="permission-mode"
          label="Permission mode"
        >
          <Select
            onValueChange={(mode) =>
              setConfig({
                permission_mode: mode as AgentPlatformConfig['permission_mode'],
              })
            }
            value={config.permission_mode ?? 'default'}
          >
            <SelectTrigger id="permission-mode">
              <SelectValue />
            </SelectTrigger>
            <SelectContent>
              {MODES.map((mode) => (
                <SelectItem key={mode} value={mode!}>
                  {mode}
                </SelectItem>
              ))}
            </SelectContent>
          </Select>
        </Field>
        <Field label="Sandbox">
          <div className="flex flex-col gap-2 pt-1 text-sm">
            <label className="flex items-center gap-2">
              <Switch
                checked={!!config.sandbox?.enabled}
                onCheckedChange={(enabled) =>
                  setConfig({ sandbox: { ...sandbox, enabled } })
                }
              />
              Require the sandbox
            </label>
            <label className="flex items-center gap-2">
              <Switch
                checked={config.sandbox?.allow_unsandboxed_commands ?? true}
                onCheckedChange={(on) =>
                  setConfig({
                    sandbox: {
                      ...sandbox,
                      allow_unsandboxed_commands: on,
                    },
                  })
                }
              />
              Allow unsandboxed commands
            </label>
          </div>
        </Field>
        <div />
        <Field
          help="Built-in tools, separated by commas. Empty allows all."
          htmlFor="allowed-tools"
          label="Allowed tools"
        >
          <Input
            id="allowed-tools"
            onChange={(e) =>
              setForm((f) => ({ ...f, allowedTools: e.target.value }))
            }
            placeholder="All tools"
            value={form.allowedTools}
          />
        </Field>
        <Field
          help="Agents can deny more."
          htmlFor="denied-tools"
          label="Denied tools"
        >
          <Input
            id="denied-tools"
            onChange={(e) =>
              setForm((f) => ({ ...f, deniedTools: e.target.value }))
            }
            placeholder="None"
            value={form.deniedTools}
          />
        </Field>
        <Field
          help="Need approval when an automation starts the task."
          htmlFor="approval-tools"
          label="Approval tools"
        >
          <Input
            id="approval-tools"
            onChange={(e) =>
              setForm((f) => ({ ...f, approvalTools: e.target.value }))
            }
            placeholder="None"
            value={form.approvalTools}
          />
        </Field>
      </fieldset>
      <fieldset className="grid grid-cols-2 gap-4" disabled={!canWrite}>
        <Field
          help="Put before the system prompt of each agent."
          htmlFor="prompt-prefix"
          label="System prompt prefix"
        >
          <Textarea
            id="prompt-prefix"
            onChange={(e) =>
              setConfig({ system_prompt_prefix: e.target.value })
            }
            rows={5}
            value={config.system_prompt_prefix ?? ''}
          />
        </Field>
        <Field
          error={settingsError}
          help={SETTINGS_HELP}
          htmlFor="claude-settings"
          label="Claude Code settings"
        >
          <Textarea
            className="font-mono text-xs"
            id="claude-settings"
            onChange={(e) =>
              setForm((f) => ({ ...f, claudeSettings: e.target.value }))
            }
            placeholder="{}"
            rows={5}
            value={form.claudeSettings}
          />
          <label className="flex items-center gap-2 pt-2 text-sm">
            <Switch
              checked={!!config.allow_agent_hooks}
              onCheckedChange={(on) => setConfig({ allow_agent_hooks: on })}
            />
            Let agents set hooks (a hook runs shell commands outside the sandbox
            and the tool map)
          </label>
          <div className="pt-2 text-xs">
            <span className="text-tertiary">Enforce (agents cannot set):</span>
            <div className="grid grid-cols-2 gap-x-4 gap-y-1 pt-1">
              {SETTINGS_PATHS.map((path) => (
                <label className="flex items-center gap-2 font-mono" key={path}>
                  <Checkbox
                    checked={enforced.includes(path)}
                    onCheckedChange={(on) =>
                      setConfig({
                        enforced: on
                          ? [...enforced, path]
                          : enforced.filter((p) => p !== path),
                      })
                    }
                  />
                  {path}
                </label>
              ))}
            </div>
          </div>
        </Field>
      </fieldset>
      <section className="flex flex-col gap-2">
        <div className="text-overline text-tertiary uppercase">
          Allowed marketplaces and default plugins
        </div>
        {marketplaces.length === 0 && (
          <p className="text-tertiary text-sm">Add a marketplace first.</p>
        )}
        {marketplaces.map((m) => (
          <div className="border-tertiary rounded-lg border" key={m.slug}>
            <label className="flex items-center gap-2 px-3 py-2 text-sm">
              <Checkbox
                checked={allowed.has(m.slug)}
                disabled={!canWrite}
                onCheckedChange={(on) =>
                  setConfig({
                    allowed_marketplaces: on
                      ? [...allowed, m.slug]
                      : [...allowed].filter((s) => s !== m.slug),
                    default_plugins: on
                      ? defaults
                      : defaults.filter((p) => p.marketplace !== m.slug),
                  })
                }
              />
              <span className="font-medium">{m.slug}</span>
              <span className="text-tertiary font-mono text-xs">{m.url}</span>
            </label>
            {allowed.has(m.slug) && (
              <div className="border-tertiary grid grid-cols-3 gap-x-4 gap-y-1 border-t px-3 py-2">
                {(m.plugins ?? []).map((p) => (
                  <label
                    className="flex items-center gap-2 font-mono text-xs"
                    key={p.name}
                  >
                    <Checkbox
                      checked={defaults.some(
                        (d) => d.marketplace === m.slug && d.plugin === p.name,
                      )}
                      disabled={
                        !canWrite || (p.path == null && !p.repository_sha)
                      }
                      onCheckedChange={(on) =>
                        toggleDefault(m.slug, p.name, on === true)
                      }
                    />
                    {p.description ? (
                      <IconTooltip label={p.description}>
                        <span>{p.name}</span>
                      </IconTooltip>
                    ) : (
                      p.name
                    )}
                  </label>
                ))}
              </div>
            )}
          </div>
        ))}
      </section>
    </Card>
  )
}
