import { useEffect, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  activateSwarm,
  createSwarm,
  exportSwarmVersion,
  getSwarmSchema,
  renderSwarmToml,
  saveSwarm,
  setSwarmSlack,
} from '@/api/endpoints'
import { useAgentList } from '@/components/agents/agentQueries'
import { agentsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { ErrorBanner } from '@/components/ui/error-banner'
import type { JsonSchema } from '@/components/workflows/types'
import { useDirtyState } from '@/hooks/useDirtyState'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import { extractApiErrorDetail } from '@/lib/apiError'
import { downloadBlob } from '@/lib/csv'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

import { ActionsSection } from './ActionsSection'
import { ConditionList } from './ConditionList'
import {
  type Action,
  type Definition,
  type Draft,
  errorsByPlace,
  type Section,
  SECTIONS,
} from './editorModel'
import {
  FilesSection,
  PluginsSection,
  RepositorySection,
  SettingsSection,
  SlackFields,
} from './EditorSections'
import { Crumbs, ErrorList, PageState } from './parts'
import { capabilities } from './runs'
import { SchemaForm } from './SchemaForm'
import { useSwarm, useSwarmVersion } from './swarmQueries'
import type { Swarm } from './types'

const EMPTY: Draft = {
  agent: '',
  definition: { actions: [], name: '' },
  description: '',
  files: {},
  name: '',
  owner_team: '',
  slack_channel: '',
  slack_notify: true,
  slug: '',
}

/**
 * The swarm editor (design 2): `/agents/swarms/new` or
 * `/agents/swarms/<slug>/edit`. It loads the swarm, its draft (or active)
 * version, and the definition schema, then shows the form.
 */
export function SwarmEditor({
  orgSlug,
  slug,
}: {
  orgSlug: string
  /** `null` for a new swarm. */
  slug: null | string
}) {
  const swarm = useSwarm(orgSlug, slug ?? '', slug !== null)
  const s = swarm.data
  const versionNumber = s ? (s.draft_version ?? s.active_version) : null
  const version = useSwarmVersion(orgSlug, slug ?? '', versionNumber)
  const schema = useQuery({
    queryFn: ({ signal }) => getSwarmSchema(orgSlug, signal),
    // Not under the swarms key: a save does not refetch the schema.
    queryKey: ['swarm-schema', orgSlug],
    staleTime: Infinity,
  })
  // With no agent:read the agent list never loads; show the swarm read-only.
  const canReadAgents = useHasPermission('agent:read', orgSlug)
  const agents = useAgentList(orgSlug)
  const teams = useTeams(orgSlug)
  const back = slug ? agentsPath('swarms', slug) : agentsPath('swarms')
  // A failed background refetch keeps its cached data; the editor stays
  // mounted so that the unsaved draft is not lost.
  const error = [swarm, version, schema, agents, teams].find(
    (q) => q.error && !q.data,
  )?.error
  // After the form shows, a save can move the swarm to a new draft
  // version; the form stays mounted while that version loads.
  const [shown, setShown] = useState(false)
  // A paused query (offline) is not isLoading; wait for the data itself.
  const loading =
    (slug !== null &&
      (!s || (versionNumber !== null && !version.data && !shown))) ||
    !schema.data ||
    (canReadAgents && !agents.data) ||
    !teams.data
  if (!loading && !shown) setShown(true)

  if (error) {
    return (
      <PageState
        back={back}
        backLabel="Back"
        error={error}
        title="Failed to load the editor"
      />
    )
  }
  if (loading) return <div className="text-tertiary p-8 text-sm">Loading…</div>
  const initial: Draft = s
    ? {
        agent: agents.data?.find((a) => a.id === s.agent_id)?.slug ?? '',
        definition: (version.data?.definition ??
          EMPTY.definition) as Definition,
        description: s.description,
        files: Object.fromEntries(
          (version.data?.files ?? []).map((f) => [f.path, f.content]),
        ),
        name: s.name,
        owner_team: s.owner_team?.slug ?? '',
        slack_channel: s.slack_channel ?? '',
        slack_notify: s.slack_notify,
        slug: s.slug,
      }
    : EMPTY
  return (
    <EditorForm
      agents={agents.data ?? []}
      canReadAgents={canReadAgents}
      initial={initial}
      orgSlug={orgSlug}
      schema={schema.data as JsonSchema}
      swarm={s ?? null}
      teams={teams.data!}
    />
  )
}

/**
 * Activate the draft: show what it can do, warn about code that runs on
 * the runner, and confirm a push to the default branch.
 */
function ActivateDialog({
  onClose,
  orgSlug,
  swarm,
}: {
  onClose: () => void
  orgSlug: string
  swarm: Swarm
}) {
  const queryClient = useQueryClient()
  const canPush = useHasPermission('swarm:push_default_branch', orgSlug)
  const version = useSwarmVersion(orgSlug, swarm.slug, swarm.draft_version)
  // The draft revision the push was confirmed for; a new revision needs
  // a new confirmation.
  const [confirmedAt, setConfirmedAt] = useState<null | string>(null)
  const activate = useMutation({
    // The revision makes the API refuse a draft that changed after this read.
    mutationFn: (updatedAt: string) =>
      activateSwarm(orgSlug, swarm.slug, swarm.draft_version!, updatedAt),
    onError: (error) => {
      if (error instanceof ApiError && error.status === 409) {
        toast.error('The draft changed. Review it again.')
        setConfirmedAt(null)
        void queryClient.invalidateQueries({
          queryKey: queryKeys.swarms(orgSlug, swarm.slug),
        })
        return
      }
      toast.error(`Failed to activate: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug),
      })
      toast.success(`Version ${swarm.draft_version} is active`)
      onClose()
    },
  })
  const v = version.data
  const actions = (v?.definition.actions ?? []) as { type?: string }[]
  const runsCode = actions.some(
    (a) => a.type === 'shell' || a.type === 'callable',
  )
  const pushes = v?.pushes_default_branch ?? false
  const confirmed = v !== undefined && confirmedAt === v.updated_at

  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent>
        <DialogHeader>
          <DialogTitle>Activate version {swarm.draft_version}</DialogTitle>
          <DialogDescription>
            New runs use the active version. Runs that are open keep their
            version.
          </DialogDescription>
        </DialogHeader>
        {v ? (
          <div className="flex flex-col gap-3 text-sm">
            <ul className="list-disc pl-5">
              {capabilities(v.definition, pushes).map((line) => (
                <li key={line}>{line}</li>
              ))}
            </ul>
            {runsCode && (
              <p className="text-warning">
                This swarm runs shell commands or Python callables on the
                runner, in the clone of each repository. Read them before you
                activate it.
              </p>
            )}
            {pushes &&
              (canPush ? (
                <label className="flex items-start gap-2">
                  <Checkbox
                    checked={confirmed}
                    onCheckedChange={(c) =>
                      setConfirmedAt(c === true ? v.updated_at : null)
                    }
                  />
                  I understand that this swarm pushes to the default branch of
                  each repository with no review.
                </label>
              ) : (
                <p className="text-danger">
                  This swarm pushes to the default branch. You need the
                  swarm:push_default_branch permission to activate it.
                </p>
              ))}
          </div>
        ) : version.error ? (
          <ErrorBanner
            error={version.error}
            title="Failed to load the version"
          />
        ) : (
          <p className="text-tertiary text-sm">Loading…</p>
        )}
        <DialogFooter>
          <Button onClick={onClose} variant="outline">
            Cancel
          </Button>
          <Button
            disabled={
              !v || activate.isPending || (pushes && (!canPush || !confirmed))
            }
            onClick={() => v && activate.mutate(v.updated_at)}
          >
            Activate
          </Button>
        </DialogFooter>
      </DialogContent>
    </Dialog>
  )
}

function EditorForm({
  agents,
  canReadAgents,
  initial,
  orgSlug,
  schema,
  swarm,
  teams,
}: {
  agents: NonNullable<ReturnType<typeof useAgentList>['data']>
  canReadAgents: boolean
  initial: Draft
  orgSlug: string
  schema: JsonSchema
  swarm: null | Swarm
  teams: NonNullable<ReturnType<typeof useTeams>['data']>
}) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const canWrite = useHasPermission('swarm:write', orgSlug)
  const sourced = swarm !== null && swarm.origin !== 'imbi'
  const readOnly = sourced || !canWrite || !canReadAgents
  const [draft, setDraft] = useState(initial)
  const [saved, setSaved] = useState(initial)
  const [errors, setErrors] = useState<string[]>([])
  const [section, setSection] = useState<Section>('settings')
  const [dialog, setDialog] = useState<'activate' | 'toml' | null>(null)
  const [created, setCreated] = useState<null | string>(null)

  const save = useMutation({
    mutationFn: (submitted: Draft) => {
      const body = {
        agent: submitted.agent,
        definition: submitted.definition,
        description: submitted.description,
        files: submitted.files,
        name: submitted.name,
        owner_team: submitted.owner_team,
        slack_channel: submitted.slack_channel,
        slack_notify: submitted.slack_notify,
      }
      return swarm
        ? saveSwarm(orgSlug, swarm.slug, body)
        : createSwarm(orgSlug, { ...body, slug: submitted.slug || null })
    },
    onError: (error) => {
      const detail = error instanceof ApiError ? error.data : undefined
      const invalid = (detail as { detail?: { errors?: string[] } })?.detail
      if (Array.isArray(invalid?.errors)) {
        setErrors(invalid.errors)
        toast.error('The swarm has errors. See the marked sections.')
      } else {
        toast.error(`Failed to save: ${extractApiErrorDetail(error)}`)
      }
    },
    // Edits made while the save of an existing swarm runs stay unsaved
    // changes. A new swarm cannot change while it saves.
    onSuccess: (result, submitted) => {
      setErrors([])
      setSaved(submitted)
      queryClient.setQueryData(queryKeys.swarms(orgSlug, result.slug), result)
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug),
      })
      toast.success('Draft saved')
      if (!swarm) setCreated(result.slug)
    },
  })
  const dirty = useDirtyState(saved, draft, { enabled: !readOnly })
  // Go to the edit page of a new swarm after the save clears `dirty`.
  useEffect(() => {
    if (created)
      navigate(agentsPath('swarms', created, 'edit'), { replace: true })
  }, [created, navigate])

  const placed = errorsByPlace(errors)
  const definition = draft.definition
  const setDefinition = (next: Definition) =>
    setDraft((d) => ({ ...d, definition: next }))
  const agent = agents.find((a) => a.slug === draft.agent)

  const exportVersion = async () => {
    if (!swarm) return
    const n = swarm.draft_version ?? swarm.active_version
    if (n === null) return
    try {
      const blob = await exportSwarmVersion(orgSlug, swarm.slug, n)
      downloadBlob(`${swarm.slug}-v${n}.tar.gz`, blob)
    } catch (error) {
      toast.error(`Failed to export: ${extractApiErrorDetail(error)}`)
    }
  }

  const body = (() => {
    switch (section) {
      case 'actions':
        return (
          <ActionsSection
            actions={definition.actions ?? []}
            errors={placed.actions}
            files={Object.keys(draft.files).sort()}
            onChange={(actions: Action[], shifted?: boolean) => {
              setDefinition({ ...definition, actions })
              // An error at an action index no longer points to its action.
              if (shifted)
                setErrors((e) => e.filter((x) => !/^actions\.\d/.test(x)))
            }}
            orgSlug={orgSlug}
            readOnly={readOnly}
            schema={schema}
          />
        )
      case 'conditions':
        return (
          <ConditionList
            conditions={
              (definition.conditions ?? []) as Record<string, unknown>[]
            }
            conditionType={String(definition.condition_type ?? 'all')}
            id="swarm-conditions"
            onChange={(patch) => setDefinition({ ...definition, ...patch })}
          />
        )
      case 'files':
        return (
          <FilesSection
            files={draft.files}
            onChange={(files) => setDraft((d) => ({ ...d, files }))}
          />
        )
      case 'filter':
        return (
          <div className="flex max-w-2xl flex-col gap-3">
            <p className="text-secondary text-sm">
              A run selects only the projects that match the filter.
            </p>
            <SchemaForm
              idPrefix="swarm-filter"
              json={['project']}
              model="WorkflowFilter"
              onChange={(value) =>
                setDefinition({ ...definition, filter: value })
              }
              orgSlug={orgSlug}
              schema={schema}
              value={(definition.filter ?? {}) as Record<string, unknown>}
            />
          </div>
        )
      case 'plugins':
        return (
          <PluginsSection
            agentPlugins={agent?.settings?.plugins ?? []}
            definition={definition}
            onChange={setDefinition}
            orgSlug={orgSlug}
          />
        )
      case 'repository':
        return (
          <RepositorySection
            definition={definition}
            onChange={setDefinition}
            orgSlug={orgSlug}
            schema={schema}
          />
        )
      case 'settings':
        return (
          <SettingsSection
            agents={agents}
            draft={draft}
            isNew={!swarm}
            onChange={(patch) => setDraft((d) => ({ ...d, ...patch }))}
            slack={!sourced}
            teams={teams}
          />
        )
    }
  })()
  const sectionErrors = placed.sections.get(section) ?? []

  return (
    <div className="flex flex-col gap-5 p-8">
      <Crumbs
        current={swarm ? 'Edit' : 'New swarm'}
        links={[
          [agentsPath('swarms'), 'Swarms'],
          ...(swarm
            ? ([[agentsPath('swarms', swarm.slug), swarm.name]] as [
                string,
                string,
              ][])
            : []),
        ]}
      />
      <div className="flex flex-wrap items-center justify-between gap-3">
        <h1 className="text-h1">{draft.name || 'New swarm'}</h1>
        <div className="flex gap-2">
          <Button onClick={() => setDialog('toml')} variant="outline">
            View as TOML
          </Button>
          {swarm && (
            <Button onClick={() => void exportVersion()} variant="outline">
              Export
            </Button>
          )}
          {!readOnly && (
            <>
              <Button
                disabled={save.isPending || (!!swarm && !dirty)}
                onClick={() => save.mutate(draft)}
                variant={dirty ? 'default' : 'outline'}
              >
                {save.isPending ? 'Saving…' : 'Save draft'}
              </Button>
              {swarm && (
                <Button
                  disabled={dirty || swarm.draft_version === null}
                  onClick={() => setDialog('activate')}
                  title={dirty ? 'Save the draft first' : undefined}
                >
                  Activate
                </Button>
              )}
            </>
          )}
        </div>
      </div>
      {sourced && (
        <p className="border-tertiary text-secondary rounded-md border p-3 text-sm">
          This swarm comes from the source {swarm.origin}. It is read-only here,
          except its Slack notices (Settings); change it in its repository.
        </p>
      )}
      {!sourced && canWrite && !canReadAgents && (
        <p className="border-tertiary text-secondary rounded-md border p-3 text-sm">
          You need the agent:read permission to edit a swarm. It is read-only
          here.
        </p>
      )}
      <div className="grid grid-cols-[11rem_minmax(0,1fr)] gap-6">
        <nav aria-label="Editor sections" className="flex flex-col gap-0.5">
          {SECTIONS.map((s) => (
            <button
              aria-current={s.id === section ? 'page' : undefined}
              className={cn(
                'flex items-center justify-between rounded px-2 py-1.5 text-left text-sm',
                s.id === section
                  ? 'bg-secondary font-medium'
                  : 'hover:bg-secondary',
              )}
              key={s.id}
              onClick={() => setSection(s.id)}
              type="button"
            >
              {s.label}
              {placed.sections.has(s.id) && (
                <span className="text-danger text-xs">
                  {placed.sections.get(s.id)!.length}
                </span>
              )}
            </button>
          ))}
        </nav>
        {/* The actions section disables only its edit controls. A new
            swarm locks while it saves, because the editor reloads after. */}
        <div className="flex min-w-0 flex-col gap-4">
          <fieldset
            className="min-w-0"
            disabled={
              (readOnly && section !== 'actions') || (!swarm && save.isPending)
            }
          >
            {section !== 'actions' && (
              <div className="mb-4">
                <ErrorList errors={sectionErrors} />
              </div>
            )}
            {body}
          </fieldset>
          {sourced && section === 'settings' && (
            <fieldset disabled={!canWrite}>
              <SourcedSlackSettings orgSlug={orgSlug} swarm={swarm} />
            </fieldset>
          )}
        </div>
      </div>
      {dialog === 'toml' && (
        <TomlDialog
          definition={{
            ...definition,
            // As the API saves it: the name and description are the swarm's.
            description: draft.description || undefined,
            name: draft.name,
          }}
          onClose={() => setDialog(null)}
          orgSlug={orgSlug}
        />
      )}
      {dialog === 'activate' && swarm && (
        <ActivateDialog
          onClose={() => setDialog(null)}
          orgSlug={orgSlug}
          swarm={swarm}
        />
      )}
    </div>
  )
}

/**
 * The Slack notice settings of a sourced swarm. They save on their own
 * route, as the rest of the swarm is read-only.
 */
function SourcedSlackSettings({
  orgSlug,
  swarm,
}: {
  orgSlug: string
  swarm: Swarm
}) {
  const queryClient = useQueryClient()
  const stored = (s: Swarm) => ({
    slack_channel: s.slack_channel ?? '',
    slack_notify: s.slack_notify,
  })
  const [value, setValue] = useState(() => stored(swarm))
  const save = useMutation({
    mutationFn: () => setSwarmSlack(orgSlug, swarm.slug, value),
    onError: (error) =>
      toast.error(`Failed to save: ${extractApiErrorDetail(error)}`),
    onSuccess: (result) => {
      setValue(stored(result))
      queryClient.setQueryData(queryKeys.swarms(orgSlug, result.slug), result)
      toast.success('Slack settings saved')
    },
  })
  const saved = stored(swarm)
  const dirty =
    value.slack_notify !== saved.slack_notify ||
    value.slack_channel !== saved.slack_channel
  return (
    <div className="grid max-w-2xl grid-cols-2 gap-4">
      <SlackFields
        onChange={(patch) => setValue((v) => ({ ...v, ...patch }))}
        value={value}
      />
      <div className="col-span-2">
        <Button
          disabled={!dirty || save.isPending}
          onClick={() => save.mutate()}
        >
          {save.isPending ? 'Saving…' : 'Save Slack settings'}
        </Button>
      </div>
    </div>
  )
}

function TomlDialog({
  definition,
  onClose,
  orgSlug,
}: {
  definition: Definition
  onClose: () => void
  orgSlug: string
}) {
  const toml = useQuery({
    gcTime: 0,
    queryFn: ({ signal }) => renderSwarmToml(orgSlug, definition, signal),
    queryKey: ['swarm-toml', orgSlug, definition],
  })
  return (
    <Dialog onOpenChange={(open) => !open && onClose()} open>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>workflow.toml</DialogTitle>
          <DialogDescription>
            The definition as the file that a source keeps. It shows the draft,
            also when it is not saved.
          </DialogDescription>
        </DialogHeader>
        {toml.error ? (
          <ErrorBanner error={toml.error} title="Failed to render the TOML" />
        ) : (
          <pre className="bg-secondary max-h-[60vh] overflow-auto rounded-md p-3 font-mono text-xs">
            {toml.data?.toml ?? 'Loading…'}
          </pre>
        )}
      </DialogContent>
    </Dialog>
  )
}
