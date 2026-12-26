import { useEffect, useRef, useState } from 'react'

import { useNavigate } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { startSwarmRun } from '@/api/endpoints'
import { agentsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogFooter,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { FormField } from '@/components/ui/form-field'
import { Input } from '@/components/ui/input'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { useOrganization } from '@/contexts/OrganizationContext'
import { apiErrorCode, extractApiErrorDetail } from '@/lib/apiError'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative } from '@/types'

import { SELECT } from './parts'
import { capabilities } from './runs'
import { useSwarmVersion } from './swarmQueries'
import { TargetPicker } from './TargetPicker'
import type { RunStart, Swarm } from './types'

type Options = NonNullable<RunStart['options']>
type Target = 'all' | 'projects' | 'repository' | 'type'

/** Start a run of a swarm (design 3). With `initiative`, each ticket of
 * the run is in it, and the target starts as its target (PRD K4). */
export function StartSwarmRunDialog({
  initiative,
  onClose,
  orgSlug,
  runInProgress,
  swarm,
}: {
  initiative?: Pick<Initiative, 'key' | 'target'>
  onClose: () => void
  orgSlug: string
  /** A run of this swarm is open. */
  runInProgress: boolean
  swarm: Swarm
}) {
  const navigate = useNavigate()
  const queryClient = useQueryClient()
  const { selectedOrganization } = useOrganization()
  const limits = selectedOrganization?.swarm
  const maxConcurrency = limits?.max_concurrent_project_runs ?? 5
  const maxCost = limits?.max_cost_per_run ?? null
  // With no active version, only a dry run of the draft can start.
  const draftOnly = swarm.active_version === null
  const version = draftOnly ? swarm.draft_version : swarm.active_version
  const detail = useSwarmVersion(orgSlug, swarm.slug, version)

  const [target, setTarget] = useState<Target>(
    initiative?.target?.project_types ? 'type' : 'projects',
  )
  const [projectIds, setProjectIds] = useState<string[]>(
    initiative?.target?.project_ids ?? [],
  )
  const [projectType, setProjectType] = useState(
    initiative?.target?.project_types?.[0] ?? '',
  )
  const [repository, setRepository] = useState('')
  const [costLimit, setCostLimit] = useState('')
  const [options, setOptions] = useState<Options>({
    concurrency: Math.min(5, maxConcurrency),
    dry_run: draftOnly,
    exit_on_error: false,
    include_archived: false,
    keep_workspace_on_failure: false,
    log_level: 'info',
  })
  const [confirming, setConfirming] = useState(false)
  // Set when the dialog closes or unmounts, so that a pending preflight
  // read does not start the run after the user left the dialog.
  const closed = useRef(false)
  const close = () => {
    closed.current = true
    onClose()
  }
  useEffect(() => {
    // Reset on mount, because React StrictMode mounts twice.
    closed.current = false
    return () => {
      closed.current = true
    }
  }, [])
  const set = (patch: Partial<Options>) =>
    setOptions((o) => ({ ...o, ...patch }))

  // Undefined until the version detail loads; unknown counts as pushing.
  const pushes = detail.data?.pushes_default_branch
  // Show no capability claims until the version detail loads.
  const can = detail.data
    ? capabilities(detail.data.definition, pushes ?? false)
    : null
  const body: RunStart = {
    ...(initiative ? { initiative: initiative.key } : {}),
    options: { ...options, cost_limit: costLimit || null },
    target:
      target === 'projects'
        ? { all_projects: false, project_ids: projectIds }
        : target === 'type'
          ? { all_projects: false, project_type: projectType }
          : target === 'all'
            ? { all_projects: true }
            : { all_projects: false, repository_url: repository.trim() },
    // Send the version the dialog checked, so that the server runs that
    // version or rejects it, and does not use a newer active version.
    ...(version !== null ? { version } : {}),
    // The revision the dialog showed: the API refuses a draft saved later.
    ...(detail.data ? { updated_at: detail.data.updated_at } : {}),
  }
  const ready =
    version !== null &&
    (target === 'all' ||
      (target === 'projects' && projectIds.length > 0) ||
      (target === 'type' && projectType !== '') ||
      (target === 'repository' && /^https?:\/\/\S+$/.test(repository.trim())))
  const label =
    target === 'all'
      ? 'Start for all projects'
      : target === 'type'
        ? 'Start for project type'
        : target === 'repository'
          ? 'Start for repository'
          : projectIds.length > 0
            ? `Start for ${plural(projectIds.length, { one: '# project', other: '# projects' })}`
            : 'Select projects'

  const start = useMutation({
    mutationFn: () => startSwarmRun(orgSlug, swarm.slug, body),
    onError: (error) => {
      if (apiErrorCode(error) === 'draft_changed') {
        toast.error('The draft changed. Review it again.')
        void queryClient.invalidateQueries({
          queryKey: queryKeys.swarms(orgSlug, swarm.slug),
        })
        return
      }
      toast.error(`Failed to start the run: ${extractApiErrorDetail(error)}`)
    },
    onSuccess: (run) => {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.swarms(orgSlug, swarm.slug, 'runs'),
      })
      if (initiative)
        void queryClient.invalidateQueries({
          queryKey: queryKeys.initiatives(orgSlug, initiative.key),
        })
      onClose()
      navigate(agentsPath('swarms', swarm.slug, 'runs', run.id))
    },
  })
  const submit = async () => {
    if (target !== 'all' || options.dry_run) return start.mutate()
    // Read the version again: a cached draft can be stale. Only a fresh
    // read that says the version does not push skips the confirmation.
    const fresh = await detail.refetch()
    if (closed.current) return
    if (fresh.isSuccess && fresh.data.pushes_default_branch === false)
      start.mutate()
    else setConfirming(true)
  }

  return (
    <Dialog onOpenChange={(next) => !next && close()} open>
      <DialogContent className="max-h-[calc(100vh-48px)] overflow-y-auto sm:max-w-xl">
        <form
          onSubmit={(e) => {
            e.preventDefault()
            void submit()
          }}
        >
          <DialogHeader>
            <DialogTitle>Run {swarm.name}</DialogTitle>
            <DialogDescription>
              {draftOnly
                ? version === null
                  ? 'This swarm has no version to run.'
                  : `This swarm has no active version. Only a dry run of draft version ${version} can start.`
                : `The run uses active version ${version}.`}
              {initiative &&
                ` Its tickets are in the initiative ${initiative.key}.`}
            </DialogDescription>
          </DialogHeader>
          <div className="flex flex-col gap-4 p-6">
            <SegmentedControl
              ariaLabel="Target"
              onValueChange={(v) => setTarget(v as Target)}
              value={target}
            >
              <SegmentedControlItem value="projects">
                Projects
              </SegmentedControlItem>
              <SegmentedControlItem value="type">
                Project type
              </SegmentedControlItem>
              <SegmentedControlItem value="all">
                All projects
              </SegmentedControlItem>
              <SegmentedControlItem value="repository">
                Repository
              </SegmentedControlItem>
            </SegmentedControl>
            {(target === 'projects' || target === 'type') && (
              <FormField
                description={
                  target === 'projects'
                    ? 'The filter is not applied.'
                    : undefined
                }
                htmlFor="swarm-run-target"
                label={target === 'projects' ? 'Projects' : 'Project type'}
              >
                <TargetPicker
                  id="swarm-run-target"
                  kind={target}
                  onProjectIds={setProjectIds}
                  onProjectType={setProjectType}
                  orgSlug={orgSlug}
                  projectIds={projectIds}
                  projectType={projectType}
                />
              </FormField>
            )}
            {target === 'repository' && (
              <FormField
                description="The filter is not applied."
                htmlFor="swarm-run-repository"
                label="GitHub repository URL"
              >
                <Input
                  id="swarm-run-repository"
                  onChange={(e) => setRepository(e.target.value)}
                  placeholder="https://github.com/org/repository"
                  value={repository}
                />
              </FormField>
            )}

            <div className="flex flex-col gap-2.5">
              <Check
                checked={options.include_archived ?? false}
                label="Include archived projects"
                onChange={(v) => set({ include_archived: v })}
              />
              <Check
                checked={options.dry_run ?? false}
                disabled={draftOnly}
                label="Dry run"
                note="Nothing is written to GitHub or Imbi. A patch is kept for each project."
                onChange={(v) => set({ dry_run: v })}
              />
              <Check
                checked={options.exit_on_error ?? false}
                label="Stop at the first failure"
                onChange={(v) => set({ exit_on_error: v })}
              />
              <Check
                checked={options.keep_workspace_on_failure ?? false}
                label="Keep the workspace of a failed project"
                onChange={(v) => set({ keep_workspace_on_failure: v })}
              />
            </div>

            <div className="grid grid-cols-3 gap-3 max-sm:grid-cols-1">
              <FormField
                description={`Organization maximum: ${maxConcurrency}`}
                htmlFor="swarm-run-concurrency"
                label="Concurrency"
              >
                <Input
                  id="swarm-run-concurrency"
                  max={maxConcurrency}
                  min={1}
                  onChange={(e) => set({ concurrency: Number(e.target.value) })}
                  type="number"
                  value={options.concurrency}
                />
              </FormField>
              <FormField
                description={
                  maxCost === null
                    ? 'Reaching it pauses the run.'
                    : `Pauses the run. Organization limit: $${maxCost}`
                }
                htmlFor="swarm-run-cost"
                label="Cost limit (USD)"
              >
                <Input
                  id="swarm-run-cost"
                  max={maxCost ?? undefined}
                  min={0}
                  onChange={(e) => setCostLimit(e.target.value)}
                  placeholder={maxCost === null ? 'None' : String(maxCost)}
                  step="0.01"
                  type="number"
                  value={costLimit}
                />
              </FormField>
              <FormField htmlFor="swarm-run-log-level" label="Log level">
                <select
                  className={SELECT}
                  id="swarm-run-log-level"
                  onChange={(e) =>
                    set({ log_level: e.target.value as Options['log_level'] })
                  }
                  value={options.log_level}
                >
                  {['debug', 'info', 'warning', 'error'].map((l) => (
                    <option key={l}>{l}</option>
                  ))}
                </select>
              </FormField>
            </div>

            {version !== null && (can === null || can.length > 0) && (
              <div className="flex flex-col gap-1.5">
                <span className="text-tertiary text-xs">
                  What this run does
                </span>
                {can === null ? (
                  <span className="text-secondary text-sm">
                    {detail.isError
                      ? 'The version could not be checked.'
                      : 'Checking the version...'}
                  </span>
                ) : (
                  <ul className="text-secondary list-disc pl-5 text-sm">
                    {can.map((line) => (
                      <li key={line}>{line}</li>
                    ))}
                  </ul>
                )}
              </div>
            )}
            {runInProgress && (
              <p className="text-secondary text-sm">
                A run of this swarm is in progress. A project never has two
                project runs at one time.
              </p>
            )}
          </div>
          <DialogFooter>
            <Button onClick={close} type="button" variant="ghost">
              Cancel
            </Button>
            <Button
              disabled={!ready || start.isPending || detail.isFetching}
              type="submit"
            >
              {label}
            </Button>
          </DialogFooter>
        </form>
      </DialogContent>
      <ConfirmDialog
        confirmLabel="Start"
        description={
          pushes
            ? 'This swarm pushes to the default branch with no review, in every project that it selects.'
            : 'The version could not be checked. It can push to the default branch with no review, in every project that it selects.'
        }
        onCancel={() => setConfirming(false)}
        onConfirm={() => {
          setConfirming(false)
          start.mutate()
        }}
        open={confirming}
        title="Run on all projects?"
      />
    </Dialog>
  )
}

function Check({
  checked,
  disabled,
  label,
  note,
  onChange,
}: {
  checked: boolean
  disabled?: boolean
  label: string
  note?: string
  onChange: (checked: boolean) => void
}) {
  return (
    <label className="flex items-start gap-2 text-sm">
      <Checkbox
        checked={checked}
        className="mt-0.5"
        disabled={disabled}
        onCheckedChange={(v) => onChange(v === true)}
      />
      <span className="flex flex-col">
        {label}
        {note && <span className="text-tertiary text-xs">{note}</span>}
      </span>
    </label>
  )
}
