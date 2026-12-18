import { type ReactNode, useEffect, useMemo, useRef, useState } from 'react'

import { Link, useNavigate } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import {
  AlertTriangle,
  ArrowLeft,
  FlaskConical,
  Play,
  Trash2,
} from 'lucide-react'
import {
  Group,
  Panel,
  Separator,
  useDefaultLayout,
} from 'react-resizable-panels'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  activateWorkflow,
  deleteWorkflow,
  pauseWorkflow,
  startWorkflowRun,
  testRunWorkflow,
  validateWorkflow,
} from '@/api/endpoints'
import { agentsPath } from '@/components/agents/agentsNav'
import { useStoredState } from '@/components/agents/useStoredState'
import { Button } from '@/components/ui/button'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { Switch } from '@/components/ui/switch'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { IconTooltip } from '@/components/ui/tooltip'
import { useHasPermission, useInTeam } from '@/hooks/useHasPermission'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { extractApiErrorDetail } from '@/lib/apiError'
import { lastSearch } from '@/lib/lastSearch'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'

import { AddStepDialog, type AddTarget } from './AddStepDialog'
import {
  connect,
  createNode,
  currentIssues,
  duplicateNode,
  insertNode,
  issueNode,
  removeEdge,
  replacePorts,
  spliceNode,
  type StepTypes,
  updateNode,
} from './graph'
import { type InspectorTab, NodePanel, SettingsPanel } from './Inspector'
import {
  nodePrompt,
  pinNodes,
  saveWorkflow,
  type StepPrompt,
} from './llmCallPrompt'
import { buildOutline, keysTo, type NodeSummary } from './outline'
import { RunsView, TestPanel } from './RunPanel'
import { manualTrigger, runResults, testResults } from './runs'
import { paramSummary } from './schemaFields'
import { StartRunDialog } from './StartRunDialog'
import {
  type StepType,
  type TestRunResult,
  type ValidationIssue,
  type Workflow,
  type WorkflowDraft,
  type WorkflowEdge,
  type WorkflowGraph,
  type WorkflowWrite,
} from './types'
import { VersionsTab } from './VersionsTab'
import { WorkflowMap } from './WorkflowMap'
import { Outline } from './WorkflowOutline'
import {
  useOrgRunCounts,
  useSourceOptions,
  useWorkflowRun,
  useWorkflowVersion,
} from './workflowQueries'
import { WorkflowStatusBadge } from './WorkflowStatusBadge'

const NEW_SETTINGS: WorkflowWrite['settings'] = {
  concurrency_key: null,
  concurrency_mode: 'unlimited',
  dedupe_key: null,
  dedupe_window_seconds: null,
  max_run_time_seconds: 7200,
  notify_ticket_on_failure: false,
  on_failure: 'notify_owner_team',
}

const SAVE_BEFORE_ACTIVATE = 'Save your changes before you activate.'

const EDITOR_TABS = ['editor', 'runs', 'settings', 'versions'] as const
type EditorTab = (typeof EDITOR_TABS)[number]

/** The days of runs that the Runs tab counts. */
const COUNT_DAYS = 30

interface WorkflowEditorProps {
  orgSlug: string
  stepTypes: StepType[]
  /** Null for a workflow that is not created yet. */
  workflow: null | Workflow
}

/** The editor for one workflow: its steps as an outline or a map with
 * a side panel, and its settings, runs, and versions. */
export function WorkflowEditor({
  orgSlug,
  stepTypes,
  workflow,
}: WorkflowEditorProps) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const canWrite = useHasPermission(
    workflow ? 'workflow:write' : 'workflow:create',
    orgSlug,
  )
  const readOnly = !canWrite
  const [confirmDelete, setConfirmDelete] = useState(false)
  const types: StepTypes = useMemo(
    () => Object.fromEntries(stepTypes.map((t) => [t.type, t])),
    [stepTypes],
  )
  const [current, setCurrent] = useState(workflow)
  // A member of the owner team deletes it with workflow:write only.
  const inTeam = useInTeam(orgSlug, current?.owner_team_slug)
  const hasWrite = useHasPermission('workflow:write', orgSlug)
  const canDelete =
    useHasPermission('workflow:delete', orgSlug) || (hasWrite && inTeam)
  const [draft, setDraft] = useState<WorkflowDraft>(() => ({
    graph: workflow?.version.graph ?? { edges: [], nodes: [] },
    name: workflow?.name ?? 'Untitled workflow',
    owner_team_slug: workflow?.owner_team_slug ?? '',
    settings: workflow?.version.settings ?? NEW_SETTINGS,
    tags: workflow?.tags ?? [],
  }))
  // The edited prompts of LLM Call steps, by node id. They are written
  // to the Prompt CMS on save.
  const [prompts, setPrompts] = useState<Record<string, StepPrompt>>({})
  const [dirty, setDirty] = useState(false)
  // Counts the edits. A save clears `dirty` only when no edit came
  // while it was pending.
  const revision = useRef(0)
  const markDirty = () => {
    revision.current += 1
    setDirty(true)
  }
  const [selectedId, setSelectedId] = useState<null | string>(null)
  const [view, setView] = useStoredState<'map' | 'outline'>(
    'imbi:workflows:editor-view',
    'outline',
    (raw) => (raw === 'map' || raw === 'outline' ? raw : undefined),
  )
  const outline = useMemo(
    () => buildOutline(draft.graph, types),
    [draft.graph, types],
  )
  // The flows after the main one start collapsed.
  const [collapsed, setCollapsed] = useState<ReadonlySet<string>>(
    () =>
      new Set(
        outline
          .filter((f) => f.triggers.length > 0)
          .slice(1)
          .map((f) => f.id),
      ),
  )
  const collapse = (keys: string[], on: boolean) =>
    setCollapsed((current) => {
      const next = new Set(current)
      for (const key of keys) {
        if (on) next.add(key)
        else next.delete(key)
      }
      return next
    })
  const toggle = (key: string) => collapse([key], !collapsed.has(key))
  /** Selects a step and opens the flow and the branches that hold it. */
  const select = (id: null | string, flows = outline) => {
    setSelectedId(id)
    if (id) collapse(keysTo(flows, id), false)
  }
  const [adding, setAdding] = useState<AddTarget | null>(null)
  // The last validation, with the connections that it read.
  const [validated, setValidated] = useState<{
    edges: WorkflowEdge[]
    issues: ValidationIssue[]
  }>(() => ({
    edges: draft.graph.edges,
    issues: workflow?.version.validation.issues ?? [],
  }))
  const issues = useMemo(
    () => currentIssues(draft.graph, validated),
    [draft.graph, validated],
  )
  const slug = current?.slug
  const canRun = useHasPermission('workflow:run', orgSlug)
  // `?run=<id>` opens that run, as the attention list links to it.
  // `?tab=` is the tab; with a run it is Runs when the URL has no tab.
  const [params, patch] = useUrlPatch()
  const runId = params.get('run')
  const tab =
    EDITOR_TABS.find(
      (t) =>
        t === params.get('tab') &&
        // A workflow that is not saved has no runs and no versions.
        (slug || t === 'editor' || t === 'settings'),
    ) ?? (runId ? 'runs' : 'editor')
  const setTab = (tab: EditorTab) => patch({ tab })
  const [testOpen, setTestOpen] = useState(false)
  // The run or the test run whose results the side panel shows.
  const [source, setSource] = useState<'run' | 'test'>(runId ? 'run' : 'test')
  const [testRun, setTestRun] = useState<null | TestRunResult>(null)
  const [inspectorTab, setInspectorTab] = useState<InspectorTab>('params')
  const [startOpen, setStartOpen] = useState(false)
  const runDetail = useWorkflowRun(orgSlug, slug ?? '', runId)

  const change = (patch: Partial<WorkflowDraft>) => {
    setDraft((d) => ({ ...d, ...patch }))
    markDirty()
  }
  const updateGraph = (fn: (graph: WorkflowGraph) => WorkflowGraph) => {
    setDraft((d) => ({ ...d, graph: fn(d.graph) }))
    markDirty()
  }

  // Validate a short time after the last change.
  useEffect(() => {
    if (!slug) return
    const controller = new AbortController()
    const timer = setTimeout(() => {
      validateWorkflow(
        orgSlug,
        slug,
        { graph: draft.graph, settings: draft.settings },
        controller.signal,
      )
        .then(({ issues }) =>
          setValidated({ edges: draft.graph.edges, issues }),
        )
        .catch(() => undefined)
    }, 600)
    return () => {
      clearTimeout(timer)
      controller.abort()
    }
  }, [draft.graph, draft.settings, orgSlug, slug])

  const deleteSelection = () => {
    if (!selectedId || readOnly) return
    updateGraph((g) => spliceNode(g, selectedId, types))
    setSelectedId(null)
  }

  const hasSelection = useRef(false)
  hasSelection.current = !!selectedId && !readOnly && tab === 'editor'
  const keyHandler = useRef(deleteSelection)
  keyHandler.current = deleteSelection
  useEffect(() => {
    const onKey = (e: KeyboardEvent) => {
      const target = e.target
      if (
        target instanceof Element &&
        target.closest(
          'input, textarea, select, [contenteditable="true"], [role="dialog"], [role="listbox"], [role="menu"]',
        )
      ) {
        return
      }
      if (e.key === 'Escape') setSelectedId(null)
      if (
        (e.key === 'Delete' || e.key === 'Backspace') &&
        hasSelection.current
      ) {
        e.preventDefault()
        keyHandler.current()
      }
    }
    window.addEventListener('keydown', onKey)
    return () => window.removeEventListener('keydown', onKey)
  }, [])

  const stored = (saved: Workflow) => {
    setCurrent(saved)
    queryClient.setQueryData(queryKeys.workflow(orgSlug, saved.slug), saved)
    void queryClient.invalidateQueries({
      exact: true,
      queryKey: queryKeys.workflows(orgSlug),
    })
  }

  const save = useMutation({
    // A retry after a failed save of a new workflow updates it.
    mutationFn: () => {
      const saving = revision.current
      const { edges } = draft.graph
      return saveWorkflow(orgSlug, slug, draft, prompts, stored).then(
        (result) => ({ ...result, edges, saving }),
      )
    },
    onError: (error) =>
      toast.error(
        `Failed to save the workflow: ${extractApiErrorDetail(error)}`,
      ),
    onSuccess: ({ edges, pins, saved, saving }) => {
      const clean = saving === revision.current
      setDraft((d) => ({
        ...d,
        graph: pinNodes(d.graph, pins),
      }))
      stored(saved)
      if (clean) setDirty(false)
      setValidated({ edges, issues: saved.version.validation.issues })
      // Not `slug`: `stored` sets it when the save creates the workflow.
      // The navigation remounts the editor, so it waits for a save with
      // no edit during it; until then the editor keeps the edits.
      if (!workflow && clean) {
        navigate(agentsPath('workflows', saved.slug), { replace: true })
      }
    },
  })

  const toggleActive = useMutation({
    // A number activates that version; true activates the latest.
    mutationFn: (active: boolean | number) =>
      active === false
        ? pauseWorkflow(orgSlug, slug!)
        : activateWorkflow(
            orgSlug,
            slug!,
            active === true ? undefined : active,
          ),
    onError: (error, active, edges) => {
      const detail =
        error instanceof ApiError
          ? (error.data as { detail?: { issues?: ValidationIssue[] } })?.detail
          : undefined
      if (detail?.issues && edges) {
        setValidated({ edges, issues: detail.issues })
      }
      toast.error(activationError(error, active !== false))
    },
    onMutate: () => draft.graph.edges,
    onSuccess: stored,
  })

  const remove = useMutation({
    mutationFn: () => deleteWorkflow(orgSlug, slug!),
    onError: (error) =>
      toast.error(
        `Failed to delete the workflow: ${extractApiErrorDetail(error)}`,
      ),
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.workflows(orgSlug),
      })
      toast.success(`Deleted ${current?.name}`)
      navigate(`${agentsPath('workflows')}?view=definitions`)
    },
  })

  const test = useMutation({
    mutationFn: () => testRunWorkflow(orgSlug, slug!),
    onError: (error) =>
      toast.error(`The test run failed: ${extractApiErrorDetail(error)}`),
    onMutate: () => {
      setTab('editor')
      setTestOpen(true)
      setSource('test')
    },
    onSuccess: setTestRun,
  })

  // A run starts the active version, which may not be the version in
  // the editor: read its manual trigger from that version.
  const activeVersion = current?.active_version ?? null
  const latestVersion = current?.latest_version ?? null
  // Saving does not change the active version, so it can be older.
  const olderActive = activeVersion !== null && activeVersion !== latestVersion
  const otherVersion = useWorkflowVersion(
    orgSlug,
    slug,
    olderActive ? activeVersion : null,
  )
  const activeGraph =
    activeVersion === null
      ? null
      : olderActive
        ? (otherVersion.data?.graph ?? null)
        : (current?.version.graph ?? null)
  const trigger = activeGraph ? manualTrigger(activeGraph) : null
  const showRun = (id: null | string) => {
    patch({ run: id, tab: 'runs' })
    setSource('run')
  }
  const start = useMutation({
    mutationFn: (inputs: Record<string, boolean | number | string>) =>
      startWorkflowRun(orgSlug, slug!, inputs),
    onError: (error) =>
      toast.error(`Failed to start the run: ${extractApiErrorDetail(error)}`),
    onSuccess: () => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.workflowRuns(orgSlug, slug!),
      })
      void queryClient.invalidateQueries({
        queryKey: queryKeys.workflowOrgRuns(orgSlug),
      })
    },
  })
  // `showRun` is not in useMutation: here it does not run after an unmount,
  // so a late start does not bring the user back to the editor.
  const startRun = (inputs: Record<string, boolean | number | string>) =>
    start.mutate(inputs, {
      onSuccess: (run) => {
        setStartOpen(false)
        showRun(run.id)
      },
    })
  const onRun = () => {
    if (trigger?.inputs.length) setStartOpen(true)
    else startRun({})
  }

  const onSave = () => {
    if (!draft.name.trim()) {
      toast.error('Give the workflow a name.')
      return
    }
    if (!draft.owner_team_slug) {
      setTab('settings')
      toast.error('Choose an owner team in the workflow settings.')
      return
    }
    save.mutate()
  }

  const onAdd = (type: StepType) => {
    if (!adding) return
    const after = adding.kind === 'after' ? adding : undefined
    const at = draft.graph.nodes.find((n) => n.id === after?.source)?.position
    // The editor lays the steps out; the API needs a position.
    const node = createNode(draft.graph, type, {
      x: (at?.x ?? 0) + (at ? 320 : 0),
      y: at?.y ?? 0,
    })
    const graph = insertNode(draft.graph, node, types, after)
    change({ graph })
    select(node.id, buildOutline(graph, types))
    setInspectorTab('params')
    setAdding(null)
  }

  const agents = useSourceOptions(orgSlug, 'agent').options
  const summaries = useMemo(() => {
    const out: Record<string, NodeSummary> = {}
    for (const node of draft.graph.nodes) {
      const own = issues.filter((i) => issueNode(draft.graph, i) === node.id)
      const error = own.find((i) => i.severity === 'error')
      const agent = agents.find((a) => a.value === node.params.agent_id)?.label
      out[node.id] = error
        ? { agent, text: error.message, tone: 'danger' }
        : own.length > 0
          ? { agent, text: own[0].message, tone: 'warning' }
          : {
              agent,
              text:
                paramSummary(node.params, node.type) ||
                types[node.type]?.description ||
                '',
              tone: 'normal',
            }
    }
    return out
  }, [agents, draft.graph, issues, types])
  const needConfig = new Set(
    issues
      .filter((i) => i.severity === 'warning' && i.node_id)
      .map((i) => i.node_id),
  ).size

  const resultSource =
    source === 'run' && runId && runDetail.data
      ? 'run'
      : source === 'test' && testRun
        ? 'test'
        : null
  // The Runs tab shows these also while the side panel shows a test.
  const runStepResults =
    runId && runDetail.data
      ? runResults(runDetail.data.steps, draft.graph, types)
      : {}
  const results =
    resultSource === 'run'
      ? runStepResults
      : resultSource === 'test'
        ? testResults(testRun!)
        : {}
  // A new run changes the total; a status change does not: no poll.
  const runCounts = useOrgRunCounts(
    slug ? orgSlug : undefined,
    COUNT_DAYS,
    slug,
    false,
  )
  const runCount = runCounts.data?.reduce((sum, c) => sum + c.count, 0)
  const showOutput = (id: string, from: 'run' | 'test') => {
    setSource(from)
    setTab('editor')
    select(id)
    setInspectorTab('output')
  }

  const selectedNode = draft.graph.nodes.find((n) => n.id === selectedId)
  // The map takes the full width until a step is selected.
  const sidePanel = view === 'outline' || !!selectedNode
  const { defaultLayout, onLayoutChanged } = useDefaultLayout({
    id: `imbi:workflow-editor:${view}-split`,
    panelIds: sidePanel ? ['steps', 'inspector'] : ['steps'],
    storage,
  })
  const status = current?.status ?? 'draft'
  // Show a newer saved version, because Run and the triggers do not
  // use it.
  const newerSaved = status === 'active' && olderActive
  const savedLabel = dirty
    ? 'Unsaved changes'
    : newerSaved
      ? `Active: v${activeVersion} · Saved: v${latestVersion}`
      : current
        ? `Saved · v${current.latest_version}`
        : 'Not saved yet'

  return (
    <div
      className="flex flex-col"
      style={{ height: 'calc(100vh - var(--app-top))' }}
    >
      <div className="border-tertiary flex h-14 shrink-0 items-center gap-2.5 border-b px-4">
        <Link
          className="text-secondary hover:bg-secondary hover:text-primary flex h-8 items-center gap-1.5 rounded-md px-2 text-sm"
          to={
            agentsPath('workflows') +
            lastSearch(agentsPath('workflows'), 'view=definitions')
          }
        >
          <ArrowLeft className="size-3.5" />
          Workflows
        </Link>
        <span className="text-tertiary">/</span>
        <input
          aria-label="Workflow name"
          className="hover:border-tertiary focus:border-amber-border h-8 w-55 rounded-md border border-transparent bg-transparent px-2 font-medium outline-none"
          disabled={readOnly}
          onChange={(e) => change({ name: e.target.value })}
          value={draft.name}
        />
        <WorkflowStatusBadge status={status} />
        <span className="text-tertiary text-xs whitespace-nowrap">
          {savedLabel}
        </span>
        {needConfig > 0 && (
          <span className="text-amber-text flex items-center gap-1 text-xs whitespace-nowrap">
            <AlertTriangle className="size-3.25" />
            {plural(needConfig, {
              one: '# step needs configuration',
              other: '# steps need configuration',
            })}
          </span>
        )}
        <div className="flex-1" />
        {current && canRun && (
          <Button
            disabled={dirty || test.isPending}
            onClick={() => test.mutate()}
            size="sm"
            title={
              dirty
                ? 'Save first: a test run walks the saved workflow.'
                : 'Walk the workflow with sample output. Nothing is sent.'
            }
            variant="outline"
          >
            <FlaskConical />
            Test run
          </Button>
        )}
        {current && canRun && (
          <Button
            disabled={status !== 'active' || !trigger || start.isPending}
            onClick={onRun}
            size="sm"
            title={
              status !== 'active'
                ? 'Activate the workflow to run it.'
                : trigger
                  ? `Starts a run of v${activeVersion}, the active version.`
                  : 'The active version has no manual trigger.'
            }
            variant="outline"
          >
            <Play />
            Run
          </Button>
        )}
        {newerSaved && canWrite && (
          <Button
            disabled={dirty || toggleActive.isPending}
            onClick={() => toggleActive.mutate(latestVersion!)}
            size="sm"
            title={
              dirty
                ? SAVE_BEFORE_ACTIVATE
                : 'Make the latest saved version the active version.'
            }
            variant="outline"
          >
            Activate v{latestVersion}
          </Button>
        )}
        {current && canWrite && (
          <label
            className="flex items-center gap-2 text-sm"
            title={dirty ? SAVE_BEFORE_ACTIVATE : undefined}
          >
            <Switch
              checked={status === 'active'}
              disabled={dirty || toggleActive.isPending}
              onCheckedChange={(active) => toggleActive.mutate(active)}
            />
            {status === 'active' ? 'Active' : 'Inactive'}
          </label>
        )}
        {current && canDelete && (
          <Button
            aria-label="Delete workflow"
            disabled={remove.isPending}
            onClick={() => setConfirmDelete(true)}
            size="sm"
            title="Delete the workflow"
            variant="outline"
          >
            <Trash2 />
          </Button>
        )}
        {canWrite && (
          <Button
            disabled={save.isPending || (!!current && !dirty)}
            onClick={onSave}
            size="sm"
          >
            Save
          </Button>
        )}
      </div>

      <Tabs
        className="flex min-h-0 flex-1 flex-col"
        onValueChange={(next) => setTab(next as EditorTab)}
        value={tab}
      >
        <div className="border-tertiary bg-primary flex shrink-0 items-center gap-4 border-b px-5">
          <TabsList className="h-11 w-auto flex-1 border-b-0">
            <TabsTrigger value="editor">Editor</TabsTrigger>
            <TabsTrigger value="settings">Settings</TabsTrigger>
            {slug && (
              <>
                <IconTooltip label={`Runs in the last ${COUNT_DAYS} days`}>
                  <TabsTrigger value="runs">
                    Runs
                    <TabCount>{runCount}</TabCount>
                  </TabsTrigger>
                </IconTooltip>
                <TabsTrigger value="versions">
                  Versions
                  <TabCount>{latestVersion}</TabCount>
                </TabsTrigger>
              </>
            )}
          </TabsList>
          {tab === 'editor' && (
            <SegmentedControl
              ariaLabel="View"
              onValueChange={(next) => setView(next as 'map' | 'outline')}
              value={view}
            >
              <SegmentedControlItem value="outline">
                Outline
              </SegmentedControlItem>
              <SegmentedControlItem value="map">Map</SegmentedControlItem>
            </SegmentedControl>
          )}
        </div>
        <TabsContent className="flex min-h-0 flex-1 flex-col" value="editor">
          <Group
            className="min-h-0 flex-1"
            defaultLayout={defaultLayout}
            key={view}
            onLayoutChanged={onLayoutChanged}
            orientation="horizontal"
          >
            <Panel className="flex min-w-0 flex-col" id="steps" minSize="30%">
              {view === 'outline' ? (
                <Outline
                  collapsed={collapsed}
                  flows={outline}
                  onAdd={setAdding}
                  onSelect={select}
                  onToggle={toggle}
                  readOnly={readOnly}
                  selectedId={selectedId}
                  summaries={summaries}
                  types={types}
                />
              ) : (
                <WorkflowMap
                  collapsed={collapsed}
                  flows={outline}
                  onCollapse={collapse}
                  onSelect={select}
                  onToggle={toggle}
                  selectedId={selectedId}
                  summaries={summaries}
                  types={types}
                />
              )}
              {testOpen && (
                <TestPanel
                  onClose={() => setTestOpen(false)}
                  onSelectNode={(id) => showOutput(id, 'test')}
                  testPending={test.isPending}
                  testRun={testRun}
                  types={types}
                />
              )}
            </Panel>
            {sidePanel && (
              <>
                <Separator
                  aria-label="Resize the side panel"
                  className="hover:after:bg-amber-border focus-visible:after:bg-amber-border relative z-20 -mx-0.75 w-1.5 cursor-col-resize bg-transparent outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:bg-(--ds-border-primary) after:transition-colors"
                />
                <Panel
                  className="bg-primary flex min-h-0 flex-col"
                  defaultSize={view === 'outline' ? '48%' : '36%'}
                  id="inspector"
                  maxSize="70%"
                  minSize="360px"
                >
                  {selectedNode ? (
                    <NodePanel
                      graph={draft.graph}
                      issues={issues.filter(
                        (i) => issueNode(draft.graph, i) === selectedNode.id,
                      )}
                      key={selectedNode.id}
                      node={selectedNode}
                      onAdd={setAdding}
                      onChange={(patch) =>
                        updateGraph((g) =>
                          updateNode(g, selectedNode.id, patch),
                        )
                      }
                      onConnect={(edge) =>
                        updateGraph((g) => connect(g, types, edge))
                      }
                      onDelete={deleteSelection}
                      onDisconnect={(index) =>
                        updateGraph((g) => removeEdge(g, index))
                      }
                      onDuplicate={() => {
                        const copy = duplicateNode(
                          draft.graph,
                          selectedNode.id,
                        ).node
                        if (!copy) return
                        updateGraph((g) => insertNode(g, copy, types))
                        const edited = nodePrompt(prompts, selectedNode.id)
                        if (edited)
                          setPrompts((p) => ({ ...p, [copy.id]: edited }))
                        setSelectedId(copy.id)
                      }}
                      onPortsChange={(params, mapping) =>
                        updateGraph((current) =>
                          replacePorts(
                            current,
                            selectedNode.id,
                            params,
                            mapping,
                          ),
                        )
                      }
                      onPromptChange={(prompt) => {
                        setPrompts((p) => ({ ...p, [selectedNode.id]: prompt }))
                        markDirty()
                      }}
                      onSelect={select}
                      onTab={setInspectorTab}
                      orgSlug={orgSlug}
                      prompt={nodePrompt(prompts, selectedNode.id)}
                      readOnly={readOnly}
                      result={results[selectedNode.id] ?? null}
                      resultSource={resultSource}
                      tab={inspectorTab}
                      types={types}
                      workflowName={draft.name}
                      workflowSlug={slug}
                    />
                  ) : (
                    <p className="text-tertiary m-auto p-6 text-sm">
                      Select a step to edit it.
                    </p>
                  )}
                </Panel>
              </>
            )}
          </Group>
        </TabsContent>
        <TabPage value="settings">
          <SettingsPanel
            draft={draft}
            issues={issues.filter((i) => !issueNode(draft.graph, i))}
            onChange={change}
            orgSlug={orgSlug}
            readOnly={readOnly}
            workflow={current}
          />
        </TabPage>
        {slug && latestVersion !== null && (
          <>
            <TabPage value="runs" wide>
              <RunsView
                canRun={canRun}
                onRunId={showRun}
                onSelectNode={(id) => showOutput(id, 'run')}
                orgSlug={orgSlug}
                results={runStepResults}
                run={runDetail.data}
                runId={runId}
                slug={slug}
                types={types}
              />
            </TabPage>
            <TabPage value="versions" wide>
              <VersionsTab
                activeVersion={activeVersion}
                latestVersion={latestVersion}
                orgSlug={orgSlug}
                slug={slug}
              />
            </TabPage>
          </>
        )}
      </Tabs>
      {adding && (
        <AddStepDialog
          graph={draft.graph}
          onClose={() => setAdding(null)}
          onPick={onAdd}
          target={adding}
          types={types}
        />
      )}
      {trigger && startOpen && (
        <StartRunDialog
          inputs={trigger.inputs}
          onClose={() => setStartOpen(false)}
          onStart={startRun}
          open
          pending={start.isPending}
        />
      )}
      <ConfirmDialog
        confirmLabel="Delete workflow"
        description={`This deletes ${current?.name} and all of its versions. You cannot undo this. A workflow with a queued or running run cannot be deleted.`}
        onCancel={() => setConfirmDelete(false)}
        onConfirm={() => {
          setConfirmDelete(false)
          remove.mutate()
        }}
        open={confirmDelete}
        title={`Delete ${current?.name}?`}
      />
    </div>
  )
}

function activationError(error: unknown, active: boolean): string {
  if (error instanceof ApiError && error.status === 403) {
    const detail = (error.data as { detail?: { permissions?: string[] } })
      ?.detail
    if (detail?.permissions?.length) {
      return `You need ${detail.permissions.join(', ')} to activate this workflow.`
    }
  }
  if (error instanceof ApiError && error.status === 422 && active) {
    return 'Fix every issue before you activate the workflow.'
  }
  const verb = active ? 'activate' : 'pause'
  return `Failed to ${verb} the workflow: ${extractApiErrorDetail(error)}`
}

/** The count next to the label of a tab. */
function TabCount({ children }: { children: ReactNode }) {
  return <span className="text-tertiary ml-1.5 font-normal">{children}</span>
}

/** A tab with one column of content that scrolls. */
function TabPage({
  children,
  value,
  wide = false,
}: {
  children: ReactNode
  value: EditorTab
  wide?: boolean
}) {
  return (
    <TabsContent
      className="bg-tertiary min-h-0 flex-1 overflow-auto p-6"
      value={value}
    >
      <div
        className={
          wide
            ? 'mx-auto max-w-280'
            : 'border-secondary bg-primary mx-auto max-w-170 rounded-xl border p-6'
        }
      >
        {children}
      </div>
    </TabsContent>
  )
}
