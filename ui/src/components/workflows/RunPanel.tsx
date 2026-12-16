import { type ReactNode, useState } from 'react'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { ArrowLeft } from 'lucide-react'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import { cancelWorkflowRun } from '@/api/endpoints'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { StatusBadge } from '@/components/ui/status-badge'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'

import type { StepTypes } from './graph'
import {
  duplicateOf,
  durationMs,
  formatDuration,
  isOpen,
  STATUS,
  type StepResult,
} from './runs'
import type {
  RunStatus,
  StepRunStatus,
  TestRunResult,
  WorkflowRunDetail,
} from './types'
import { useWorkflowRuns } from './workflowQueries'

interface RunsViewProps {
  canRun: boolean
  onRunId: (id: null | string) => void
  onSelectNode: (id: string) => void
  orgSlug: string
  /** Step results of the run on show, by node id. */
  results: Record<string, StepResult>
  /** The run that `runId` names, while it loads `undefined`. */
  run: undefined | WorkflowRunDetail
  runId: null | string
  slug: string
  types: StepTypes
}

interface TestPanelProps {
  onClose: () => void
  onSelectNode: (id: string) => void
  testPending: boolean
  testRun: null | TestRunResult
  types: StepTypes
}

export function RunStatusBadge({
  status,
}: {
  status: RunStatus | StepRunStatus
}) {
  const { kind, label } = STATUS[status]
  return (
    <StatusBadge className="justify-self-start" status={kind}>
      {label}
    </StatusBadge>
  )
}

/** The Runs tab of the editor: the run history, or one run. */
export function RunsView(props: RunsViewProps) {
  return (
    <div className="border-secondary bg-primary overflow-hidden rounded-xl border">
      <div className="border-tertiary flex min-h-11 items-center gap-2 border-b px-4">
        <span className="text-tertiary min-w-0 flex-1 truncate text-xs">
          {runSummary(props)}
        </span>
        <RunActions {...props} />
      </div>
      {props.runId ? <RunSteps {...props} /> : <RunList {...props} />}
    </div>
  )
}

/** The log of a test run, below the steps until it closes. */
export function TestPanel(props: TestPanelProps) {
  return (
    <section
      aria-label="Test log"
      className="border-tertiary bg-primary shrink-0 border-t"
    >
      <div className="flex h-10 items-center gap-3 px-4">
        <span className="text-sm font-medium">Test log</span>
        <span className="text-tertiary min-w-0 flex-1 truncate text-xs">
          {testSummary(props)}
        </span>
        <SmallButton onClick={props.onClose}>Close</SmallButton>
      </div>
      <div className="border-tertiary h-45 overflow-auto border-t">
        <TestLog {...props} />
      </div>
    </section>
  )
}

function branchLabel(result: StepResult | undefined): string {
  return result?.branch ? `→ ${result.branch}` : ''
}

function Duration({ ms }: { ms: null | number }) {
  return (
    <span className="text-tertiary text-right font-mono text-xs">
      {formatDuration(ms)}
    </span>
  )
}

function Empty({ children }: { children: ReactNode }) {
  return <div className="text-tertiary p-7 text-center text-sm">{children}</div>
}

function Row({
  children,
  onClick,
}: {
  children: ReactNode
  onClick: () => void
}) {
  return (
    <button
      className="border-tertiary hover:bg-secondary grid w-full grid-cols-[96px_minmax(0,1.4fr)_minmax(0,1fr)_minmax(0,1fr)_96px] items-center gap-3 border-b px-4 py-2 text-left text-sm"
      onClick={onClick}
      type="button"
    >
      {children}
    </button>
  )
}

function RunActions({
  canRun,
  onRunId,
  orgSlug,
  run,
  runId,
  slug,
}: RunsViewProps) {
  const queryClient = useQueryClient()
  // The API refuses a cancel (403) when the run's trigger does not let
  // this person cancel it. Hide the button for that run after.
  const [refused, setRefused] = useState<null | string>(null)
  const cancel = useMutation({
    mutationFn: () => cancelWorkflowRun(orgSlug, slug, runId!),
    onError: (error) => {
      if (error instanceof ApiError && error.status === 403) {
        setRefused(runId)
        toast.error(
          `You cannot cancel this run: ${extractApiErrorDetail(error)}`,
        )
        return
      }
      toast.error(`Failed to cancel the run: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: () => {
      toast.success('Cancel requested. The run stops before its next step.')
      void queryClient.invalidateQueries({
        queryKey: queryKeys.workflowRuns(orgSlug, slug),
      })
    },
  })
  if (!runId) return null
  return (
    <>
      {canRun && run && isOpen(run.status) && refused !== run.id && (
        <SmallButton
          danger
          disabled={run.cancel_requested || cancel.isPending}
          onClick={() => cancel.mutate()}
        >
          {run.cancel_requested ? 'Cancelling…' : 'Cancel run'}
        </SmallButton>
      )}
      <SmallButton onClick={() => onRunId(null)}>
        <ArrowLeft className="size-3" />
        All runs
      </SmallButton>
    </>
  )
}

function RunList({ onRunId, orgSlug, slug }: RunsViewProps) {
  const runs = useWorkflowRuns(orgSlug, slug)
  if (runs.isLoading) return <Empty>Loading runs…</Empty>
  if (runs.error) {
    return (
      <Empty>Failed to load runs: {extractApiErrorDetail(runs.error)}</Empty>
    )
  }
  if (!runs.data?.length) {
    return <Empty>No runs yet. Use Run to start one.</Empty>
  }
  return runs.data.map((run) => (
    <Row key={run.id} onClick={() => onRunId(run.id)}>
      <RunStatusBadge status={run.status} />
      <span className="truncate font-mono text-xs">{run.id.slice(0, 8)}</span>
      <span className="text-tertiary truncate">
        <RelativeTime value={run.created_at} /> · {run.origin_id}
      </span>
      {duplicateOf(run) ? (
        <span className="text-tertiary truncate">
          Duplicate of run {duplicateOf(run)?.slice(0, 8)}
        </span>
      ) : (
        <span className="text-danger truncate">{run.error}</span>
      )}
      <Duration
        ms={durationMs(run.started_at ?? run.created_at, run.closed_at)}
      />
    </Row>
  ))
}

function RunSteps({
  onRunId,
  onSelectNode,
  results,
  run,
  types,
}: RunsViewProps) {
  if (!run) return <Empty>Loading the run…</Empty>
  const duplicate = duplicateOf(run)
  return (
    <>
      {duplicate && (
        <div className="bg-secondary text-secondary px-4 py-2 text-xs">
          Skipped: duplicate of{' '}
          <button
            className="text-primary font-mono underline"
            onClick={() => onRunId(duplicate)}
            type="button"
          >
            run {duplicate.slice(0, 8)}
          </button>
          , which has the same dedupe key{' '}
          <span className="font-mono">{run.dedupe_key}</span>.
        </div>
      )}
      {run.error && (
        <div className="bg-danger text-danger px-4 py-2 text-xs">
          The run {STATUS[run.status].label.toLowerCase()}: {run.error}
        </div>
      )}
      {run.steps.length === 0 && !duplicate && (
        <Empty>
          {run.status === 'queued'
            ? 'Waiting for the workflow engine to start this run.'
            : 'This run has no steps.'}
        </Empty>
      )}
      {run.steps.map((step) => (
        <Row key={step.node_id} onClick={() => onSelectNode(step.node_id)}>
          <RunStatusBadge status={step.status} />
          <span className="truncate font-medium">{step.title}</span>
          <span className="text-tertiary truncate">
            {types[step.node_type]?.label ?? step.node_type}
            {step.attempt > 1 && ` · attempt ${step.attempt}`}
          </span>
          <span
            className={cn(
              'truncate',
              step.error ? 'text-danger' : 'text-secondary',
            )}
          >
            {step.error ?? branchLabel(results[step.node_id])}
          </span>
          <Duration ms={results[step.node_id]?.durationMs ?? null} />
        </Row>
      ))}
    </>
  )
}

function runSummary({ run, runId }: RunsViewProps): string {
  if (!runId) return 'Runs of the active version, newest first.'
  if (!run) return 'Loading the run…'
  const label = `Run ${run.id.slice(0, 8)} · v${run.version} · ${STATUS[run.status].label}`
  return run.log_archived_at ? `${label} · from the archive` : label
}

function SmallButton({
  children,
  danger,
  disabled,
  onClick,
}: {
  children: ReactNode
  danger?: boolean
  disabled?: boolean
  onClick: () => void
}) {
  return (
    <button
      className={cn(
        'flex h-7 items-center gap-1 rounded-md border border-tertiary px-2.5 text-xs hover:bg-secondary disabled:opacity-50',
        danger && 'text-danger',
      )}
      disabled={disabled}
      onClick={onClick}
      type="button"
    >
      {children}
    </button>
  )
}

function TestLog({
  onSelectNode,
  testPending,
  testRun,
  types,
}: TestPanelProps) {
  if (!testRun)
    return <Empty>{testPending ? 'Starting…' : 'No test run yet.'}</Empty>
  return testRun.steps.map((step) => (
    <Row key={step.node_id} onClick={() => onSelectNode(step.node_id)}>
      <RunStatusBadge status="succeeded" />
      <span className="truncate font-medium">{step.title}</span>
      <span className="text-tertiary truncate">
        {types[step.type]?.label ?? step.type}
      </span>
      <span className="text-secondary truncate">
        {step.port_name ? `→ ${step.port_name}` : ''}
      </span>
      <span className="text-tertiary text-right font-mono text-xs">sample</span>
    </Row>
  ))
}

function testSummary({ testPending, testRun }: TestPanelProps): string {
  if (testPending) return 'Running the test…'
  if (!testRun) return 'Walks the saved workflow. Nothing is sent or deployed.'
  return `Test run finished · ${testRun.steps.length} steps ran · ${testRun.skipped.length} skipped`
}
