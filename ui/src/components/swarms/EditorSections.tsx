import { useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { Plus, Trash2, X } from 'lucide-react'

import { getAgentPlatformConfig } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import { Switch } from '@/components/ui/switch'
import { Textarea } from '@/components/ui/textarea'
import type { JsonSchema } from '@/components/workflows/types'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'
import type { Agent, Team } from '@/types'

import type { Definition, Draft } from './editorModel'
import { Part, SELECT } from './parts'
import { SchemaForm } from './SchemaForm'

type Plugin = { marketplace: string; plugin: string }
/** A row of `enabled_plugins`. A new row has no `enabled`; it is on. */
type Row = Plugin & { enabled?: boolean }

type Slack = Pick<Draft, 'slack_channel' | 'slack_notify'>

/**
 * The files of the swarm: prompts and templates. An action refers to a
 * file by its path, for example `prompts/task.md`.
 */
export function FilesSection({
  files,
  onChange,
}: {
  files: Record<string, string>
  onChange: (files: Record<string, string>) => void
}) {
  const paths = Object.keys(files).sort()
  const [selected, setSelected] = useState(paths[0] ?? '')
  const [path, setPath] = useState('')
  const valid = /^(prompts|templates)\/[^\s]+$/.test(path) && !(path in files)
  const add = () => {
    onChange({ ...files, [path]: '' })
    setSelected(path)
    setPath('')
  }

  return (
    <div className="grid grid-cols-[16rem_minmax(0,1fr)] gap-6">
      <div className="flex flex-col gap-2">
        {paths.map((p) => (
          <div className="flex items-center gap-1" key={p}>
            <button
              aria-pressed={p === selected}
              className={cn(
                'flex-1 truncate rounded px-2 py-1 text-left font-mono text-xs',
                p === selected ? 'bg-secondary' : 'hover:bg-secondary',
              )}
              onClick={() => setSelected(p)}
              type="button"
            >
              {p}
            </button>
            <Button
              aria-label={`Delete ${p}`}
              onClick={() => {
                const { [p]: _, ...rest } = files
                onChange(rest)
              }}
              size="icon"
              type="button"
              variant="ghost"
            >
              <Trash2 />
            </Button>
          </div>
        ))}
        <div className="flex gap-1">
          <Input
            aria-label="New file path"
            className="h-8 font-mono text-xs"
            onChange={(e) => setPath(e.target.value.trim())}
            placeholder="prompts/task.md"
            value={path}
          />
          <Button
            aria-label="Add file"
            disabled={!valid}
            onClick={add}
            size="icon"
            type="button"
            variant="outline"
          >
            <Plus />
          </Button>
        </div>
        <p className="text-tertiary text-xs">
          A path starts with prompts/ or templates/.
        </p>
      </div>
      {selected in files ? (
        <Textarea
          aria-label={selected}
          className="min-h-96 font-mono text-xs"
          onChange={(e) => onChange({ ...files, [selected]: e.target.value })}
          value={files[selected]}
        />
      ) : (
        <p className="text-tertiary text-sm">No file selected.</p>
      )}
    </div>
  )
}

/**
 * The plugins that Claude actions load: `enabled_plugins` keys are
 * `plugin@marketplace`, from the marketplaces that the org allows (D16).
 * The plugins of the agent and of the org also load; they are read-only
 * here.
 */
export function PluginsSection({
  agentPlugins,
  definition,
  onChange,
  orgSlug,
}: {
  agentPlugins: Plugin[]
  definition: Definition
  onChange: (definition: Definition) => void
  orgSlug: string
}) {
  const platform = useQuery({
    queryFn: ({ signal }) => getAgentPlatformConfig(orgSlug, signal),
    queryKey: queryKeys.agentPlatformConfig(orgSlug),
  })
  const allowedMarketplaces = platform.data?.config.allowed_marketplaces ?? []
  const orgPlugins = platform.data?.config.default_plugins ?? []
  const config = (definition.plugins ?? {}) as Record<string, unknown>
  const enabled = (config.enabled_plugins ?? {}) as Record<string, boolean>
  const rows: Row[] = Object.entries(enabled).map(([key, on]) => {
    const at = key.lastIndexOf('@')
    return at < 0
      ? { enabled: on, marketplace: '', plugin: key }
      : {
          enabled: on,
          marketplace: key.slice(at + 1),
          plugin: key.slice(0, at),
        }
  })
  const write = (next: Row[]) => {
    const entries = next.map((r) => [
      `${r.plugin}@${r.marketplace}`,
      r.enabled ?? true,
    ])
    // Two rows with one key would become one row; refuse the edit.
    if (new Set(entries.map(([key]) => key)).size < entries.length) return
    onChange({
      ...definition,
      plugins: { ...config, enabled_plugins: Object.fromEntries(entries) },
    })
  }
  const set = (i: number, patch: Partial<Row>) =>
    write(rows.map((r, j) => (j === i ? { ...r, ...patch } : r)))

  return (
    <div className="flex max-w-2xl flex-col gap-6">
      <Part title="Swarm plugins">
        {platform.error ? (
          <ErrorBanner
            error={platform.error}
            title="Failed to load the platform configuration"
          />
        ) : platform.isPending ? (
          <p className="text-tertiary text-sm">Loading…</p>
        ) : (
          allowedMarketplaces.length === 0 && (
            <p className="text-tertiary text-sm">
              The organization allows no marketplaces. An admin adds them on the
              Platform page.
            </p>
          )
        )}
        {rows.map((r, i) => (
          <div className="flex items-center gap-2" key={i}>
            <Input
              aria-label={`Plugin ${i + 1}`}
              className="h-9 font-mono"
              onChange={(e) => set(i, { plugin: e.target.value })}
              placeholder="plugin"
              value={r.plugin}
            />
            <select
              aria-label={`Plugin ${i + 1} marketplace`}
              className={SELECT}
              onChange={(e) => set(i, { marketplace: e.target.value })}
              value={r.marketplace}
            >
              {!allowedMarketplaces.includes(r.marketplace) && (
                <option value={r.marketplace}>
                  {r.marketplace || 'Select a marketplace'}
                </option>
              )}
              {allowedMarketplaces.map((m) => (
                <option key={m}>{m}</option>
              ))}
            </select>
            <Button
              aria-label={`Remove plugin ${i + 1}`}
              onClick={() => write(rows.filter((_, j) => j !== i))}
              size="icon"
              type="button"
              variant="ghost"
            >
              <X />
            </Button>
          </div>
        ))}
        {allowedMarketplaces.length > 0 && (
          <Button
            className="self-start"
            onClick={() =>
              write([
                ...rows,
                { marketplace: allowedMarketplaces[0], plugin: '' },
              ])
            }
            size="sm"
            type="button"
            variant="outline"
          >
            <Plus /> Add plugin
          </Button>
        )}
      </Part>
      <ReadOnlyPlugins plugins={agentPlugins} title="Agent plugins" />
      {platform.data && (
        <ReadOnlyPlugins plugins={orgPlugins} title="Organization plugins" />
      )}
    </div>
  )
}

/** Git and GitHub settings of the definition. */
export function RepositorySection({
  definition,
  onChange,
  orgSlug,
  schema,
}: {
  definition: Definition
  onChange: (definition: Definition) => void
  orgSlug: string
  schema: JsonSchema
}) {
  const part = (key: 'git' | 'github', model: string) => (
    <Part title={key === 'git' ? 'Git' : 'GitHub'}>
      <SchemaForm
        idPrefix={`swarm-${key}`}
        model={model}
        onChange={(value) => onChange({ ...definition, [key]: value })}
        orgSlug={orgSlug}
        schema={schema}
        value={(definition[key] ?? {}) as Record<string, unknown>}
      />
    </Part>
  )
  const github = (definition.github ?? {}) as Record<string, unknown>
  return (
    <div className="flex max-w-2xl flex-col gap-6">
      {part('git', 'WorkflowGit')}
      {part('github', 'WorkflowGitHub')}
      {github.create_pull_request === false && (
        <p className="text-warning text-sm">
          With no pull request, the swarm pushes to the default branch of each
          repository. To activate it, you need the swarm:push_default_branch
          permission.
        </p>
      )}
      <SchemaForm
        idPrefix="swarm-config"
        model="WorkflowConfiguration"
        onChange={onChange}
        orgSlug={orgSlug}
        pick={['max_followup_cycles', 'use_devcontainers']}
        schema={schema}
        value={definition}
      />
    </div>
  )
}

/**
 * Name, slug, owner team, agent, the base prompt, and, with `slack`, the
 * Slack notices.
 */
export function SettingsSection({
  agents,
  draft,
  isNew,
  onChange,
  slack,
  teams,
}: {
  agents: Agent[]
  draft: Draft
  isNew: boolean
  onChange: (patch: Partial<Draft>) => void
  slack: boolean
  teams: Team[]
}) {
  return (
    <div className="grid max-w-2xl grid-cols-2 gap-4">
      <FormField htmlFor="swarm-name" label="Name" required>
        <Input
          id="swarm-name"
          onChange={(e) => onChange({ name: e.target.value })}
          value={draft.name}
        />
      </FormField>
      <FormField
        description={isNew ? 'Made from the name when empty.' : undefined}
        htmlFor="swarm-slug"
        label="Slug"
      >
        <Input
          disabled={!isNew}
          id="swarm-slug"
          onChange={(e) => onChange({ slug: e.target.value })}
          value={draft.slug}
        />
      </FormField>
      <div className="col-span-2">
        <FormField htmlFor="swarm-description" label="Description">
          <Textarea
            id="swarm-description"
            onChange={(e) => onChange({ description: e.target.value })}
            rows={3}
            value={draft.description}
          />
        </FormField>
      </div>
      <FormField htmlFor="swarm-team" label="Owner team" required>
        <select
          className={SELECT}
          id="swarm-team"
          onChange={(e) => onChange({ owner_team: e.target.value })}
          value={draft.owner_team}
        >
          <option value="">Select a team</option>
          {teams.map((t) => (
            <option key={t.slug} value={t.slug}>
              {t.name}
            </option>
          ))}
        </select>
      </FormField>
      <FormField htmlFor="swarm-agent" label="Agent" required>
        <select
          className={SELECT}
          id="swarm-agent"
          onChange={(e) => onChange({ agent: e.target.value })}
          value={draft.agent}
        >
          <option value="">Select an agent</option>
          {agents.map((a) => (
            <option key={a.slug} value={a.slug}>
              {a.name}
            </option>
          ))}
        </select>
      </FormField>
      <div className="col-span-2">
        <FormField
          description="A file of the swarm, for example prompts/base.md. Each Claude action gets it first."
          htmlFor="swarm-prompt"
          label="Base prompt"
        >
          <Input
            className="font-mono"
            id="swarm-prompt"
            onChange={(e) =>
              onChange({
                definition: {
                  ...draft.definition,
                  prompt: e.target.value || undefined,
                },
              })
            }
            value={String(draft.definition.prompt ?? '')}
          />
        </FormField>
      </div>
      {slack && <SlackFields onChange={onChange} value={draft} />}
    </div>
  )
}

/** The Slack notice settings, as two cells of a two-column grid. */
export function SlackFields({
  onChange,
  value,
}: {
  onChange: (patch: Partial<Slack>) => void
  value: Slack
}) {
  return (
    <>
      <label className="col-span-2 flex items-center gap-2.5">
        <Switch
          checked={value.slack_notify}
          onCheckedChange={(slack_notify) => onChange({ slack_notify })}
        />
        <span className="text-primary text-sm">
          Post to Slack when a run finishes or pauses
        </span>
      </label>
      <FormField
        description="Empty: the channel of the owner team."
        htmlFor="swarm-slack-channel"
        label="Slack channel"
      >
        <Input
          disabled={!value.slack_notify}
          id="swarm-slack-channel"
          onChange={(e) => onChange({ slack_channel: e.target.value })}
          placeholder="#channel"
          value={value.slack_channel}
        />
      </FormField>
    </>
  )
}

function ReadOnlyPlugins({
  plugins,
  title,
}: {
  plugins: Plugin[]
  title: string
}) {
  return (
    <Part title={title}>
      {plugins.length ? (
        plugins.map((p) => (
          <span
            className="text-secondary font-mono text-xs"
            key={`${p.plugin}@${p.marketplace}`}
          >
            {p.plugin}@{p.marketplace}
          </span>
        ))
      ) : (
        <span className="text-tertiary text-sm">None</span>
      )}
    </Part>
  )
}
