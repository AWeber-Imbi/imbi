import { useMemo, useState } from 'react'

import { Copy, MoreHorizontal, Trash2 } from 'lucide-react'

import { TagPicker } from '@/components/tags/TagPicker'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuTrigger,
} from '@/components/ui/dropdown-menu'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import { UserIdentity } from '@/components/ui/user-identity'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'

import type { AddTarget } from './AddStepDialog'
import { DisclosureRow } from './DisclosureRow'
import { KEY_PATTERN, type StepTypes } from './graph'
import { JsonBlock } from './JsonBlock'
import { LLMCallPanel } from './LLMCallPanel'
import { LLM_CALL, type StepPrompt } from './llmCallPrompt'
import { ParamsForm } from './ParamsForm'
import { ancestorDistances, referenceGroups, usedGroups } from './references'
import { RunStatusBadge } from './RunPanel'
import {
  formatDuration,
  type StepResult,
  windowDays,
  windowSeconds,
} from './runs'
import { type ParamField, paramFields } from './schemaFields'
import { ScriptPreview } from './ScriptPreview'
import { SelectField } from './SelectField'
import { StepOutputs, StepSources } from './StepLinks'
import { StepTile } from './StepTile'
import type {
  ValidationIssue,
  Workflow,
  WorkflowDraft,
  WorkflowEdge,
  WorkflowGraph,
  WorkflowNode,
  WorkflowWrite,
} from './types'
import { useSourceOptions } from './workflowQueries'

const CONCURRENCY = [
  { label: 'Unlimited', value: 'unlimited' },
  { label: 'One run at a time', value: 'one_at_a_time' },
  { label: 'One run per key', value: 'one_per_key' },
]

const ON_FAILURE = [
  { label: 'Notify the owner team', value: 'notify_owner_team' },
  { label: 'Do nothing', value: 'none' },
]

export type InspectorTab = 'output' | 'params'

export function NodePanel({
  graph,
  issues,
  node,
  onAdd,
  onChange,
  onConnect,
  onDelete,
  onDisconnect,
  onDuplicate,
  onPortsChange,
  onPromptChange,
  onSelect,
  onTab,
  orgSlug,
  prompt,
  readOnly,
  result,
  resultSource,
  tab,
  types,
  workflowName,
  workflowSlug,
}: {
  graph: WorkflowGraph
  issues: ValidationIssue[]
  node: WorkflowNode
  /** Opens the step picker for an output of the step. */
  onAdd: (target: AddTarget) => void
  onChange: (patch: Partial<WorkflowNode>) => void
  onConnect: (edge: WorkflowEdge) => void
  onDelete: () => void
  onDisconnect: (edgeIndex: number) => void
  /** Omitted for a step that must not be copied (a retired type). */
  onDuplicate?: () => void
  onPortsChange: (
    params: Record<string, unknown>,
    mapping: (null | number)[],
  ) => void
  /** Edits the prompt of an LLM Call step. */
  onPromptChange: (prompt: StepPrompt) => void
  onSelect: (id: string) => void
  onTab: (tab: InspectorTab) => void
  orgSlug: string
  /** The edited prompt of an LLM Call step, if any. */
  prompt: StepPrompt | undefined
  readOnly: boolean
  /** What the step did in the run or the test run on show. */
  result: null | StepResult
  /** Null when no run or test run is on show. */
  resultSource: 'run' | 'test' | null
  tab: InspectorTab
  types: StepTypes
  workflowName: string
  /** The slug of the workflow. Undefined until the first save. */
  workflowSlug: string | undefined
}) {
  const type = types[node.type]
  const fields = useMemo(
    () =>
      type ? paramFields(type.params_schema, type.raw_params, type.type) : [],
    [type],
  )
  const references = useMemo(
    () => referenceGroups(graph, types, node.id),
    [graph, types, node.id],
  )
  const sources = useMemo(() => {
    const before = ancestorDistances(graph, node.id)
    const entries = graph.nodes.filter(
      (n) => types[n.type]?.trigger && before.has(n.id),
    )
    return usedGroups(node.params, references, type?.raw_params).map(
      (used) => ({
        ...used,
        // The trigger group stands for every entry point before the
        // step, so it opens one only when there is no other.
        id:
          used.group.key === 'trigger'
            ? entries.length === 1
              ? entries[0].id
              : undefined
            : graph.nodes.find((n) => n.key === used.group.key)?.id,
      }),
    )
  }, [graph, node.id, node.params, references, type?.raw_params, types])
  const incoming = graph.edges.filter((e) => e.target === node.id).length
  const keyError = !KEY_PATTERN.test(node.key)
    ? 'Use lower case letters, digits, and _, starting with a letter.'
    : graph.nodes.some((n) => n.id !== node.id && n.key === node.key)
      ? 'Another step has this key.'
      : undefined

  const paramsForm = (rows: boolean) => (
    <ParamsForm
      asRows={rows}
      disabled={readOnly}
      fields={fields}
      idPrefix={`workflow-node-${node.id}`}
      include={(field) => isSecondary(node, field) === rows}
      onChange={(patch) => onChange({ params: { ...node.params, ...patch } })}
      onPortsChange={onPortsChange}
      orgSlug={orgSlug}
      outgoingPorts={graph.edges
        .filter((edge) => edge.source === node.id)
        .map((edge) => edge.port)}
      params={node.params}
      portsFromBranches={type?.ports === null}
      references={references}
      webhookProject={graph.nodes.some((n) => n.type === 'webhook')}
      workflowSlug={workflowSlug}
    />
  )

  return (
    <>
      <div className="flex items-start gap-3 px-7 pt-6 pb-3">
        <StepTile className="size-9" step={node.type} type={type} />
        <div className="flex min-w-0 flex-1 flex-col">
          <span className="text-tertiary truncate text-xs">
            {type?.label ?? node.type} ·{' '}
            <span className="font-mono">{node.key}</span>
          </span>
          <input
            aria-label="Step title"
            className="text-h2 hover:border-tertiary focus:border-amber-border -ml-1.25 w-full rounded-sm border border-transparent bg-transparent px-1 outline-none"
            disabled={readOnly}
            onChange={(e) => onChange({ title: e.target.value })}
            value={node.title}
          />
        </div>
        {!readOnly && (
          <DropdownMenu>
            <DropdownMenuTrigger asChild>
              <Button aria-label="More actions" size="sm" variant="ghost">
                <MoreHorizontal />
              </Button>
            </DropdownMenuTrigger>
            <DropdownMenuContent align="end">
              {onDuplicate && (
                <DropdownMenuItem onSelect={onDuplicate}>
                  <Copy className="size-4" />
                  Duplicate
                </DropdownMenuItem>
              )}
              <DropdownMenuItem className="text-danger" onSelect={onDelete}>
                <Trash2 className="size-4" />
                Delete step
              </DropdownMenuItem>
            </DropdownMenuContent>
          </DropdownMenu>
        )}
      </div>
      <div className="border-tertiary flex gap-4 border-b px-7">
        {(
          [
            ['params', 'Parameters'],
            ['output', 'Output'],
          ] as const
        ).map(([value, label]) => (
          <button
            className={cn(
              '-mb-px h-9 border-b-2 text-sm font-medium',
              tab === value
                ? 'border-amber-border text-primary'
                : 'border-transparent text-tertiary hover:text-primary',
            )}
            key={value}
            onClick={() => onTab(value)}
            type="button"
          >
            {label}
          </button>
        ))}
      </div>
      {tab === 'output' ? (
        <OutputView result={result} source={resultSource} />
      ) : (
        <div className="flex min-h-0 min-w-0 flex-1 flex-col gap-5 overflow-auto px-7 py-5">
          <IssueList issues={issues} />
          {/* The links to other steps and the rows that open stay
              outside: they also work without write access. */}
          <fieldset className="contents" disabled={readOnly}>
            {node.type === LLM_CALL ? (
              <LLMCallPanel
                node={node}
                onChange={(params) => onChange({ params })}
                onPromptChange={onPromptChange}
                orgSlug={orgSlug}
                prompt={prompt}
                references={references}
                workflowName={workflowName}
                workflowSlug={workflowSlug}
              />
            ) : (
              paramsForm(false)
            )}
            {node.type === 'script' && !readOnly && (
              <ScriptPreview key={node.id} node={node} orgSlug={orgSlug} />
            )}
            {incoming > 1 && (
              <FormField
                description="Any runs the step when the first connection arrives. All waits for every connection."
                htmlFor="workflow-node-join"
                label="Run when"
              >
                <SelectField
                  id="workflow-node-join"
                  onChange={(join) => onChange({ join: join as 'all' | 'any' })}
                  options={[
                    { label: 'Any input arrives', value: 'any' },
                    { label: 'All inputs arrive', value: 'all' },
                  ]}
                  value={node.join}
                />
              </FormField>
            )}
          </fieldset>
          <StepOutputs
            graph={graph}
            node={node}
            onAdd={onAdd}
            onConnect={onConnect}
            onDisconnect={onDisconnect}
            onSelect={onSelect}
            readOnly={readOnly}
            types={types}
          />
          <StepSources onSelect={onSelect} sources={sources} />
          <div>
            {node.type !== LLM_CALL && paramsForm(true)}
            {type && !type.trigger && (
              <DisclosureRow
                disabled={readOnly}
                label="Timeout and retries"
                summary={
                  [
                    node.timeout_seconds != null && `${node.timeout_seconds} s`,
                    node.retries != null &&
                      plural(node.retries, {
                        one: '# retry',
                        other: '# retries',
                      }),
                  ]
                    .filter(Boolean)
                    .join(', ') || 'Step type defaults'
                }
              >
                <div className="grid grid-cols-2 gap-4">
                  <LimitField
                    fallback={type.timeout_seconds}
                    id="workflow-node-timeout"
                    label="Timeout (seconds)"
                    min={1}
                    onChange={(timeout_seconds) =>
                      onChange({ timeout_seconds })
                    }
                    value={node.timeout_seconds}
                  />
                  <LimitField
                    fallback={type.retries}
                    id="workflow-node-retries"
                    label="Retries"
                    max={10}
                    min={0}
                    onChange={(retries) => onChange({ retries })}
                    value={node.retries}
                  />
                </div>
              </DisclosureRow>
            )}
            <DisclosureRow
              disabled={readOnly}
              label="Key"
              summary={keyError ?? node.key}
            >
              <FormField
                description="Later steps use this name to read the step's output."
                error={keyError}
                htmlFor="workflow-node-key"
                label="Key"
                touched
              >
                <Input
                  className="font-mono text-xs"
                  id="workflow-node-key"
                  onChange={(e) => onChange({ key: e.target.value })}
                  value={node.key}
                />
              </FormField>
            </DisclosureRow>
          </div>
        </div>
      )}
    </>
  )
}

export function SettingsPanel({
  draft,
  issues,
  onChange,
  orgSlug,
  readOnly,
  workflow,
}: {
  draft: WorkflowDraft
  issues: ValidationIssue[]
  onChange: (patch: Partial<WorkflowDraft>) => void
  orgSlug: string
  readOnly: boolean
  /** The saved workflow; undefined until a new workflow is saved. */
  workflow: null | undefined | Workflow
}) {
  const teams = useSourceOptions(orgSlug, 'team')
  const { displayNames } = useUserDisplayNames()
  const settings = draft.settings
  const setSettings = (patch: Partial<WorkflowWrite['settings']>) =>
    onChange({ settings: { ...settings, ...patch } })
  return (
    <fieldset className="flex min-w-0 flex-col gap-4" disabled={readOnly}>
      <IssueList issues={issues} />
      {workflow?.description && (
        // A model writes the description on save.
        <FormField label="Description">
          <p className="text-secondary text-sm">{workflow.description}</p>
        </FormField>
      )}
      <FormField htmlFor="workflow-team" label="Owner team" required>
        <SelectField
          id="workflow-team"
          onChange={(owner_team_slug) => onChange({ owner_team_slug })}
          options={teams.options}
          value={draft.owner_team_slug}
        />
      </FormField>
      {workflow && (
        <FormField label="Author">
          <UserIdentity
            displayNames={displayNames}
            email={workflow.created_by}
            size="small"
          />
        </FormField>
      )}
      <FormField label="Tags">
        <TagPicker
          onChange={(tags) => onChange({ tags })}
          orgSlug={orgSlug}
          value={draft.tags}
        />
      </FormField>
      <FormField
        description="Extra runs wait in a queue behind the active one."
        htmlFor="workflow-concurrency"
        label="Concurrency"
      >
        <SelectField
          id="workflow-concurrency"
          onChange={(mode) =>
            setSettings({
              concurrency_key:
                mode === 'one_per_key' ? settings.concurrency_key : null,
              concurrency_mode:
                mode as WorkflowWrite['settings']['concurrency_mode'],
            })
          }
          options={CONCURRENCY}
          value={settings.concurrency_mode}
        />
      </FormField>
      {settings.concurrency_mode === 'one_per_key' && (
        <FormField
          description="A reference to the trigger payload, for example {{ trigger.service }}."
          htmlFor="workflow-concurrency-key"
          label="Concurrency key"
        >
          <Input
            className="font-mono text-xs"
            id="workflow-concurrency-key"
            onChange={(e) => setSettings({ concurrency_key: e.target.value })}
            value={settings.concurrency_key ?? ''}
          />
        </FormField>
      )}
      <FormField
        description="A webhook or task run whose key matches an earlier run is skipped, for example {{ trigger.payload.repository.full_name }}:{{ trigger.payload.workflow_run.head_sha }}. A run that a person starts always runs."
        htmlFor="workflow-dedupe-key"
        label="Dedupe key"
      >
        <Input
          className="font-mono text-xs"
          id="workflow-dedupe-key"
          onChange={(e) => setSettings({ dedupe_key: e.target.value || null })}
          value={settings.dedupe_key ?? ''}
        />
      </FormField>
      {(!!settings.dedupe_key || !!settings.dedupe_window_seconds) && (
        <FormField
          description="How long a key skips a repeat. Leave it empty to skip repeats forever."
          htmlFor="workflow-dedupe-window"
          label="Dedupe window (days)"
        >
          <DedupeWindowInput
            onChange={(seconds) =>
              setSettings({ dedupe_window_seconds: seconds })
            }
            seconds={settings.dedupe_window_seconds ?? null}
          />
        </FormField>
      )}
      <FormField htmlFor="workflow-max-run" label="Max run time (minutes)">
        <Input
          id="workflow-max-run"
          min={1}
          onChange={(e) => {
            // An empty or non-positive value would save 0 seconds.
            const minutes = Number(e.target.value)
            if (!(minutes > 0)) return
            setSettings({ max_run_time_seconds: Math.round(minutes * 60) })
          }}
          type="number"
          value={settings.max_run_time_seconds / 60}
        />
      </FormField>
      <FormField htmlFor="workflow-on-failure" label="When a run fails">
        <SelectField
          id="workflow-on-failure"
          onChange={(on_failure) =>
            setSettings({
              on_failure: on_failure as WorkflowWrite['settings']['on_failure'],
            })
          }
          options={ON_FAILURE}
          value={settings.on_failure}
        />
      </FormField>
      <label className="flex items-start gap-2 text-sm">
        <Checkbox
          checked={settings.notify_ticket_on_failure}
          className="mt-0.5"
          id="workflow-notify-ticket"
          onCheckedChange={(checked) =>
            setSettings({ notify_ticket_on_failure: checked === true })
          }
        />
        <span className="flex flex-col">
          Comment on the ticket that started the run
          <span className="text-tertiary text-xs">
            When a run that a ticket started fails or passes its max run time.
          </span>
        </span>
      </label>
    </fieldset>
  )
}

/**
 * The dedupe window in days. The typed text is kept as a draft, so a
 * partial value such as `0.` or `1.` survives until it is a positive
 * number; only a valid value or an empty field reaches the settings.
 * On blur an invalid draft such as `0` or `-1` goes back to the saved
 * value, so the field never shows a value that is not saved. Text the
 * browser cannot parse as a number, such as `14e`, reads as empty but
 * leaves the saved value alone.
 */
function DedupeWindowInput({
  onChange,
  seconds,
}: {
  onChange: (seconds: null | number) => void
  seconds: null | number
}) {
  const [draft, setDraft] = useState(() => windowDays(seconds))
  const [synced, setSynced] = useState(seconds)
  if (seconds !== synced) {
    // The settings changed outside this field: show the new value.
    setSynced(seconds)
    setDraft(windowDays(seconds))
  }
  return (
    <Input
      id="workflow-dedupe-window"
      min={0}
      onBlur={(e) => {
        const saved = windowDays(seconds)
        if (e.target.validity.badInput) {
          // The browser reports incomplete text such as `14e` as an
          // empty value, so the draft may already match: reset the
          // field itself.
          e.target.value = saved
          setDraft(saved)
        } else if (windowSeconds(draft) === undefined) setDraft(saved)
      }}
      onChange={(e) => {
        setDraft(e.target.value)
        // Incomplete text such as `14e` reads as an empty value; it is
        // not a cleared field, so keep the saved window.
        if (e.target.validity.badInput) return
        const value = windowSeconds(e.target.value)
        if (value === undefined) return
        setSynced(value)
        onChange(value)
      }}
      step="any"
      type="number"
      value={draft}
    />
  )
}

/** An optional field that few steps set. It shows as a row. */
function isSecondary(node: WorkflowNode, field: ParamField): boolean {
  if (field.required) return false
  if (field.kind === 'outputFields') return true
  return node.type === 'agent' && field.name !== 'task_title'
}

function IssueList({ issues }: { issues: ValidationIssue[] }) {
  if (issues.length === 0) return null
  return (
    <ul className="flex flex-col gap-1.5">
      {issues.map((issue, i) => (
        <li
          className={cn(
            'rounded-md px-2.5 py-1.5 text-xs',
            issue.severity === 'error'
              ? 'bg-danger text-danger'
              : 'bg-amber-bg text-amber-text',
          )}
          key={i}
        >
          {issue.message}
        </li>
      ))}
    </ul>
  )
}

/** A limit of the step. Empty: the limit of its type. */
function LimitField({
  fallback,
  id,
  label,
  max,
  min,
  onChange,
  value,
}: {
  fallback: null | number
  id: string
  label: string
  max?: number
  min: number
  onChange: (value: null | number) => void
  value: null | number | undefined
}) {
  return (
    <FormField htmlFor={id} label={label}>
      <Input
        id={id}
        max={max}
        min={min}
        onChange={(e) => {
          if (e.target.value === '') {
            onChange(null)
            return
          }
          const next = Number(e.target.value)
          // The API refuses other values for the whole save.
          if (Number.isInteger(next) && next >= min && next <= (max ?? next))
            onChange(next)
        }}
        placeholder={fallback === null ? 'No limit' : String(fallback)}
        type="number"
        value={value ?? ''}
      />
    </FormField>
  )
}

function OutputView({
  result,
  source,
}: {
  result: null | StepResult
  source: 'run' | 'test' | null
}) {
  if (!result || result.status === 'skipped') {
    return (
      <p className="text-tertiary p-4 text-sm">
        {source === null
          ? 'Run a test to see what this step returns.'
          : result
            ? 'This step was skipped. The run took a different branch.'
            : source === 'test'
              ? 'This step did not run in the last test run. The run took a different branch.'
              : 'This step has not run yet.'}
      </p>
    )
  }
  return (
    <div className="flex min-h-0 flex-1 flex-col gap-3 overflow-auto p-4">
      <dl className="grid grid-cols-[90px_1fr] gap-x-3 gap-y-1.5 text-sm">
        <dt className="text-tertiary">Status</dt>
        <dd>
          <RunStatusBadge status={result.status} />
        </dd>
        <dt className="text-tertiary">Duration</dt>
        <dd className="font-mono text-xs">
          {source === 'test' ? 'sample' : formatDuration(result.durationMs)}
        </dd>
        {result.branch && (
          <>
            <dt className="text-tertiary">Branch</dt>
            <dd className="font-medium">{result.branch}</dd>
          </>
        )}
        {result.error && (
          <>
            <dt className="text-tertiary">Error</dt>
            <dd className="text-danger font-mono text-xs">{result.error}</dd>
          </>
        )}
      </dl>
      {result.input && <JsonBlock label="Input" value={result.input} />}
      {result.output && <JsonBlock label="Output" value={result.output} />}
    </div>
  )
}
