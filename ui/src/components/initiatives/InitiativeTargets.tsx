import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useIsMutating, useQuery, useQueryClient } from '@tanstack/react-query'

import { ApiError } from '@/api/client'
import { getInitiativeCoverage, patchInitiative } from '@/api/endpoints'
import { ProjectPicker } from '@/components/agents/ProjectPicker'
import { isRunOpen } from '@/components/swarms/runs'
import { StartSwarmRunDialog } from '@/components/swarms/StartSwarmRunDialog'
import { useSwarmRuns, useSwarms } from '@/components/swarms/swarmQueries'
import type { Swarm } from '@/components/swarms/types'
import { AdminTable } from '@/components/ui/admin-table'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { ErrorBanner } from '@/components/ui/error-banner'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import {
  Select,
  SelectContent,
  SelectItem,
  SelectTrigger,
  SelectValue,
} from '@/components/ui/select'
import { StatCard } from '@/components/ui/stat-card'
import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useProjectTypes } from '@/hooks/useOrgResources'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeCoverage } from '@/types'

import { useInitiativeMutation } from './initiativeData'

type Kind = 'none' | 'projects' | 'type'
type State = InitiativeCoverage['projects'][number]['state']

const STATES: Record<State, [string, StatusKind]> = {
  closed: ['Closed, not done', 'neutral'],
  done: ['Done', 'success'],
  none: ['No ticket', 'pending'],
  open: ['Open', 'running'],
}

/** The target of an initiative, the covered projects that are done, and
 * a swarm run over the target (PRD K1 to K4). `?state=` filters the
 * projects. */
export function InitiativeTargets({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const [params, patch] = useUrlPatch()
  const state = params.get('state') as null | State
  const { data, error, isLoading } = useQuery({
    enabled: !!initiative.target,
    // Not kept after a target change: see the query key.
    gcTime: 0,
    queryFn: ({ signal }) =>
      getInitiativeCoverage(orgSlug, initiative.key, signal),
    // Per target: a run must not start with the projects of an old one.
    queryKey: queryKeys.initiatives(
      orgSlug,
      initiative.key,
      'coverage',
      JSON.stringify(initiative.target),
    ),
  })
  const projects = data?.projects ?? []
  const count = (s: State) => projects.filter((p) => p.state === s).length
  return (
    <div className="flex flex-col gap-6">
      <TargetCard initiative={initiative} orgSlug={orgSlug} />
      {error && <ErrorBanner error={error} title="Failed to load coverage" />}
      {initiative.target && (
        <>
          <div className="grid gap-4 sm:grid-cols-3">
            <StatCard
              label={
                initiative.target.repeat
                  ? `Done in cycle ${data?.cycle ?? 1}`
                  : 'Done'
              }
              loading={isLoading}
              value={`${data?.done ?? 0} of ${data?.total ?? 0}`}
            />
            <StatCard
              label="Open"
              loading={isLoading}
              value={String(count('open'))}
            />
            <StatCard
              label="No ticket"
              loading={isLoading}
              value={String(count('none'))}
            />
          </div>
          <div className="flex flex-wrap items-center justify-between gap-3">
            <SegmentedControl
              ariaLabel="State"
              onValueChange={(v) => patch({ state: v === 'all' ? null : v })}
              value={state ?? 'all'}
            >
              <SegmentedControlItem value="all">All</SegmentedControlItem>
              {(Object.keys(STATES) as State[]).map((s) => (
                <SegmentedControlItem key={s} value={s}>
                  {STATES[s][0]}
                </SegmentedControlItem>
              ))}
            </SegmentedControl>
            {data && (
              <RunSwarm
                initiative={swarmTarget(initiative, data)}
                orgSlug={orgSlug}
              />
            )}
          </div>
          <AdminTable
            columns={[
              {
                header: 'Project',
                key: 'project',
                render: (p) => (
                  <Link className="text-info" to={projectPath(p)}>
                    {p.name}
                  </Link>
                ),
              },
              {
                header: 'State',
                key: 'state',
                render: (p) => (
                  <StatusBadge status={STATES[p.state][1]}>
                    {STATES[p.state][0]}
                  </StatusBadge>
                ),
              },
            ]}
            emptyMessage={
              state
                ? 'No projects match this state.'
                : 'The target covers no project.'
            }
            getRowKey={(p) => p.id}
            loading={isLoading}
            rows={state ? projects.filter((p) => p.state === state) : projects}
          />
        </>
      )}
    </div>
  )
}

function ProjectTypeList({
  disabled,
  onChange,
  orgSlug,
  value,
}: {
  disabled: boolean
  onChange: (slugs: string[]) => void
  orgSlug: string
  value: string[]
}) {
  const { data: types = [] } = useProjectTypes(orgSlug)
  return (
    <fieldset className="flex max-h-60 max-w-sm flex-col gap-2 overflow-y-auto">
      <legend className="sr-only">Project types</legend>
      {types.map((t) => (
        <label
          className="text-primary flex items-center gap-2 text-sm"
          key={t.slug}
        >
          <Checkbox
            checked={value.includes(t.slug)}
            disabled={disabled}
            onCheckedChange={(checked) =>
              onChange(
                checked === true
                  ? [...value, t.slug]
                  : value.filter((slug) => slug !== t.slug),
              )
            }
          />
          {t.name}
        </label>
      ))}
    </fieldset>
  )
}

/** The start dialog, with the open runs of the swarm. */
function RunDialog({
  initiative,
  onClose,
  orgSlug,
  swarm,
}: {
  initiative: Initiative
  onClose: () => void
  orgSlug: string
  swarm: Swarm
}) {
  const runs = useSwarmRuns(orgSlug, swarm.slug)
  return (
    <StartSwarmRunDialog
      initiative={initiative}
      onClose={onClose}
      orgSlug={orgSlug}
      runInProgress={!!runs.data?.some((r) => isRunOpen(r.state))}
      swarm={swarm}
    />
  )
}

/** Pick a swarm with an active version, then start a run of it over the
 * target. Each ticket of the run is in the initiative. */
function RunSwarm({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canRun = useHasPermission('swarm:run', orgSlug)
  const { data: swarms = [], error } = useSwarms(orgSlug)
  const [slug, setSlug] = useState('')
  const [open, setOpen] = useState(false)
  // During a save the coverage can be that of the other target.
  const saving =
    useIsMutating({ mutationKey: queryKeys.initiatives(orgSlug) }) > 0
  if (!canRun || initiative.status !== 'active') return null
  if (error instanceof ApiError && error.status === 403)
    return (
      <span className="text-tertiary text-sm">
        A swarm run needs swarm:read.
      </span>
    )
  const runnable = swarms.filter((s) => s.active_version !== null)
  const swarm = runnable.find((s) => s.slug === slug)
  return (
    <div className="flex items-center gap-2">
      <Select disabled={saving} onValueChange={setSlug} value={slug}>
        <SelectTrigger aria-label="Swarm" className="h-9 w-56">
          <SelectValue placeholder="Select a swarm" />
        </SelectTrigger>
        <SelectContent>
          {runnable.map((s) => (
            <SelectItem key={s.slug} value={s.slug}>
              {s.name}
            </SelectItem>
          ))}
        </SelectContent>
      </Select>
      <Button
        disabled={!swarm || saving}
        onClick={() => setOpen(true)}
        size="sm"
      >
        Run a swarm
      </Button>
      {open && swarm && (
        <RunDialog
          initiative={initiative}
          onClose={() => setOpen(false)}
          orgSlug={orgSlug}
          swarm={swarm}
        />
      )}
    </div>
  )
}

/** A swarm run takes one project type. With more, it starts with the
 * covered projects. */
function swarmTarget(
  initiative: Initiative,
  coverage: InitiativeCoverage,
): Initiative {
  if ((initiative.target?.project_types?.length ?? 0) < 2) return initiative
  return {
    ...initiative,
    target: {
      project_ids: coverage.projects.map((p) => p.id),
      repeat: false,
    },
  }
}

/** Set the projects that the initiative covers: project types or a list
 * of projects. */
function TargetCard({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canWrite = useHasPermission('initiative:write', orgSlug)
  const saved = initiative.target
  const savedKey = JSON.stringify(saved ?? null)
  const draftOf = () =>
    [
      saved?.project_types ? 'type' : saved?.project_ids ? 'projects' : 'none',
      saved?.project_types ?? [],
      saved?.project_ids ?? [],
      saved?.repeat ?? false,
    ] as const
  const [kind, setKind] = useState<Kind>(draftOf()[0])
  const [projectTypes, setProjectTypes] = useState<string[]>(draftOf()[1])
  const [projectIds, setProjectIds] = useState<string[]>(draftOf()[2])
  const [repeat, setRepeat] = useState<boolean>(draftOf()[3])
  // The saved target that the draft started from, and if a person edited it.
  const [base, setBase] = useState(savedKey)
  const [dirty, setDirty] = useState(false)
  if (savedKey !== base && !dirty) {
    const [k, t, ids, r] = draftOf()
    setBase(savedKey)
    setKind(k)
    setProjectTypes(t)
    setProjectIds(ids)
    setRepeat(r)
  }
  const edit =
    <T,>(set: (value: T) => void) =>
    (value: T) => {
      set(value)
      setDirty(true)
    }
  const queryClient = useQueryClient()
  const save = useInitiativeMutation(orgSlug, async () => {
    const next = await patchInitiative(orgSlug, initiative.key, [
      {
        op: 'replace',
        path: '/target',
        value:
          kind === 'none'
            ? null
            : {
                ...(kind === 'type'
                  ? { project_types: projectTypes }
                  : { project_ids: projectIds }),
                ...(repeat && { repeat }),
              },
      },
    ])
    // The refetch can fail: the old target must not stay for a run.
    queryClient.setQueryData(
      queryKeys.initiatives(orgSlug, initiative.key),
      next,
    )
  })
  const ready =
    kind === 'none' ||
    (kind === 'type' && projectTypes.length > 0) ||
    (kind === 'projects' && projectIds.length > 0)
  const disabled = !canWrite || save.isPending
  return (
    <Card className="flex flex-col gap-4 p-5">
      <div>
        <h2 className="text-primary text-sm font-medium">Target</h2>
        <p className="text-tertiary text-[12.5px]">
          The projects that the initiative covers. Archived projects are not
          covered.
        </p>
      </div>
      <SegmentedControl
        ariaLabel="Target"
        onValueChange={(v) => edit(setKind)(v as Kind)}
        value={kind}
      >
        <SegmentedControlItem disabled={disabled} value="none">
          No target
        </SegmentedControlItem>
        <SegmentedControlItem disabled={disabled} value="type">
          Project types
        </SegmentedControlItem>
        <SegmentedControlItem disabled={disabled} value="projects">
          Projects
        </SegmentedControlItem>
      </SegmentedControl>
      {kind === 'projects' && (
        <div className="max-w-sm">
          <ProjectPicker
            disabled={disabled}
            id="initiative-target"
            isOpen
            onChange={edit(setProjectIds)}
            orgSlug={orgSlug}
            value={projectIds}
          />
        </div>
      )}
      {kind === 'type' && (
        <ProjectTypeList
          disabled={disabled}
          onChange={edit(setProjectTypes)}
          orgSlug={orgSlug}
          value={projectTypes}
        />
      )}
      {kind !== 'none' && initiative.kind === 'stream' && (
        <label className="text-primary flex items-center gap-2 text-sm">
          <Checkbox
            checked={repeat}
            disabled={disabled}
            onCheckedChange={(checked) => edit(setRepeat)(checked === true)}
          />
          Repeat: start a new cycle when each project is done
        </label>
      )}
      {dirty && savedKey !== base && (
        <p className="text-amber-text text-[12.5px]">
          The saved target changed. Save to replace it with your changes.
        </p>
      )}
      {canWrite && (
        <Button
          className="self-end"
          disabled={!ready || save.isPending}
          onClick={() =>
            save.mutate(undefined, { onSuccess: () => setDirty(false) })
          }
          type="button"
        >
          {save.isPending ? 'Saving…' : 'Save target'}
        </Button>
      )}
    </Card>
  )
}
