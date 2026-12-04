import { useEffect, useRef } from 'react'

import { queryOptions, useQuery } from '@tanstack/react-query'

import {
  countWorkflowOrgRuns,
  getProjectsSlim,
  getWorkflow,
  getWorkflowRun,
  getWorkflowVersion,
  listAgents,
  listEnvironments,
  listIntegrations,
  listProjectTypes,
  listSwarms,
  listTeams,
  listWebhooks,
  listWorkflowOrgRuns,
  listWorkflowRuns,
  listWorkflows,
  listWorkflowStepChoices,
  listWorkflowStepTypes,
} from '@/api/endpoints'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useAIModels } from '@/hooks/useOrgResources'
import { queryKeys } from '@/lib/queryKeys'

import { isOpen } from './runs'
import { type FieldSource, hasTemplate } from './schemaFields'

/** How often an open run refreshes. Live views read Postgres (ADR 0021). */
const LIVE_MS = 2000
/** How often the runs of every workflow refresh while one is open. */
const LIST_MS = 15_000

export function useActiveVersion(orgSlug: string, slug: string) {
  const workflows = useWorkflowList(orgSlug)
  const summary = workflows.data?.find((workflow) => workflow.slug === slug)
  const version = useWorkflowVersion(
    orgSlug,
    slug || undefined,
    summary?.status === 'active' ? summary.active_version : null,
  )
  return { summary, version, workflows }
}

/** How many runs of the org (or of the `workflow` slug) the last `days`
 * days have, with no limit (#769), or how many match `search`. With
 * `poll`, refreshes while one is open and not stuck. */
export function useOrgRunCounts(
  orgSlug: string | undefined,
  days: number,
  workflow?: string,
  poll = true,
  search?: string,
) {
  const canRead = useHasPermission('workflow:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) =>
      countWorkflowOrgRuns(orgSlug!, days, workflow, signal, search),
    queryKey: [
      ...queryKeys.workflowOrgRuns(orgSlug ?? '', days, workflow),
      'counts',
      ...(search ? [search] : []),
    ],
    refetchInterval: (query) =>
      poll && query.state.data?.some((c) => isOpen(c.status) && !c.stuck)
        ? LIST_MS
        : false,
  })
}

/** The runs of the org (or of the `workflow` slug) in the last `days`
 * days, and their counts (of the runs that match `search`), on one poll
 * (#1336): the list refreshes while a run is open and not stuck, and
 * the counts refresh when the list changes. */
export function useOrgRuns(
  orgSlug: string | undefined,
  days: number,
  workflow?: string,
  search?: string,
) {
  const canRead = useHasPermission('workflow:read', orgSlug)
  const runs = useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) =>
      listWorkflowOrgRuns(orgSlug!, days, workflow, signal),
    queryKey: queryKeys.workflowOrgRuns(orgSlug ?? '', days, workflow),
    // A stuck run is open but does not change.
    refetchInterval: (query) =>
      query.state.data?.some((r) => isOpen(r.status) && !r.stuck)
        ? LIST_MS
        : false,
  })
  // The counts poll only when the list does not: an open run can be
  // older than the list limit, or close between the two first reads.
  const listPolls = !!runs.data?.some((r) => isOpen(r.status) && !r.stuck)
  const counts = useOrgRunCounts(orgSlug, days, workflow, !listPolls, search)
  // Structural sharing keeps the reference of a list that did not
  // change. A refetch cancels a pending counts read, which can start
  // before a run fails, also after the last open run closes. A new key
  // (another filter) reads its own counts. The first list of a key also
  // reads the counts again: the first counts read can start before it.
  const key = `${orgSlug}/${days}/${workflow ?? ''}`
  const seen = useRef({ data: runs.data, key })
  const refetchCounts = counts.refetch
  useEffect(() => {
    const last = seen.current
    if (runs.data && last.key === key && runs.data !== last.data) {
      void refetchCounts()
    }
    seen.current = { data: runs.data, key }
  }, [key, refetchCounts, runs.data])
  return { counts, runs }
}

/** Options for a live-data select, loaded only when a field needs them.
 * `plugin` limits integrations to those of a plugin with workflow steps. */
export function useSourceOptions(
  orgSlug: string,
  source: FieldSource,
  plugin?: string,
) {
  const models = useAIModels(orgSlug, {
    enabled: source === 'model',
    // Model decisions take decision models only (ADR 0021).
    select: (rows) =>
      rows
        .filter((m) => m.enabled && m.model_type === 'decision')
        .map((m) => ({ label: m.name, value: m.id })),
  })
  const teams = useQuery({
    enabled: source === 'team',
    queryFn: ({ signal }) => listTeams(orgSlug, signal),
    queryKey: queryKeys.teams(orgSlug),
    select: (rows) => rows.map((t) => ({ label: t.name, value: t.slug })),
  })
  const projects = useQuery({
    enabled: source === 'project',
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: ['projects', orgSlug, 'slim'],
    select: (rows) => rows.map((p) => ({ label: p.name, value: p.id })),
  })
  const environments = useQuery({
    enabled: source === 'environment',
    queryFn: ({ signal }) => listEnvironments(orgSlug, signal),
    queryKey: queryKeys.environments(orgSlug),
    select: (rows) => rows.map((e) => ({ label: e.name, value: e.slug })),
  })
  const webhooks = useQuery({
    enabled: source === 'webhook',
    queryFn: ({ signal }) => listWebhooks(orgSlug, signal),
    queryKey: ['webhooks', orgSlug],
    select: (rows) => rows.map((w) => ({ label: w.name, value: w.id })),
  })
  const agents = useQuery({
    enabled: source === 'agent',
    queryFn: ({ signal }) => listAgents(orgSlug, signal),
    queryKey: queryKeys.agents(orgSlug),
    select: (rows) => rows.map((a) => ({ label: a.name, value: a.id })),
  })
  const integrations = useQuery({
    enabled: source === 'integration',
    queryFn: ({ signal }) => listIntegrations(orgSlug, signal),
    queryKey: queryKeys.integrations(orgSlug),
    select: (rows) =>
      rows
        .filter(
          (i) =>
            i.plugin === plugin &&
            i.status !== 'inactive' &&
            i.capabilities?.['workflow-steps']?.enabled,
        )
        .map((i) => ({ label: i.name, value: i.slug })),
  })
  const workflows = useQuery({
    enabled: source === 'workflow',
    queryFn: ({ signal }) => listWorkflows(orgSlug, signal),
    queryKey: queryKeys.workflows(orgSlug),
    select: (rows) =>
      rows
        .filter(
          (workflow) =>
            workflow.status === 'active' &&
            workflow.active_version !== null &&
            workflow.active_trigger_types.includes('manual'),
        )
        .map((workflow) => ({ label: workflow.name, value: workflow.slug })),
  })
  const projectTypes = useQuery({
    enabled: source === 'project_type',
    queryFn: ({ signal }) => listProjectTypes(orgSlug, signal),
    queryKey: queryKeys.projectTypes(orgSlug),
    select: (rows) => rows.map((t) => ({ label: t.name, value: t.slug })),
  })
  const swarms = useQuery({
    enabled: source === 'swarm',
    queryFn: ({ signal }) => listSwarms(orgSlug, signal),
    queryKey: queryKeys.swarms(orgSlug),
    select: (rows) =>
      rows
        .filter((swarm) => swarm.active_version !== null)
        .map((swarm) => ({ label: swarm.name, value: swarm.slug })),
  })
  const query = {
    agent: agents,
    environment: environments,
    integration: integrations,
    model: models,
    project: projects,
    project_type: projectTypes,
    swarm: swarms,
    team: teams,
    webhook: webhooks,
    workflow: workflows,
  }[source]
  return { loading: query.isLoading, options: query.data ?? [] }
}

/**
 * The choices of a plugin step field (ADR 0032). `params` holds the
 * values of the fields that the choices depend on. No lookup while the
 * integration is unset or a value is a template: the plugin cannot read
 * them before the run.
 */
export function useStepChoices(
  orgSlug: string,
  integration: unknown,
  step: string,
  field: string,
  params: Record<string, unknown>,
) {
  const ready =
    typeof integration === 'string' &&
    integration !== '' &&
    !hasTemplate(integration) &&
    Object.values(params)
      .flat()
      .every((v) => typeof v !== 'string' || !hasTemplate(v))
  return useQuery({
    enabled: ready,
    queryFn: ({ signal }) =>
      listWorkflowStepChoices(
        orgSlug,
        integration as string,
        step,
        { field, params },
        signal,
      ),
    queryKey: queryKeys.workflowStepChoices(
      orgSlug,
      integration,
      step,
      field,
      params,
    ),
    retry: false,
    select: (rows) => rows.map((c) => ({ label: c.label, value: c.value })),
    staleTime: 60_000,
  })
}

export function useStepTypes(orgSlug: string | undefined) {
  const canRead = useHasPermission('workflow:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listWorkflowStepTypes(orgSlug!, signal),
    queryKey: queryKeys.workflowStepTypes(orgSlug ?? ''),
    // Every step picker (palette, quick-add) lists steps A to Z.
    select: (types) =>
      [...types].sort((a, b) => a.label.localeCompare(b.label)),
    staleTime: 5 * 60_000,
  })
}

export function useWorkflow(orgSlug: string | undefined, slug: string) {
  const canRead = useHasPermission('workflow:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead && slug !== 'new',
    queryFn: ({ signal }) => getWorkflow(orgSlug!, slug, signal),
    queryKey: queryKeys.workflow(orgSlug ?? '', slug),
  })
}

/** The workflows of an org. Disabled when the user may not read them. */
export function useWorkflowList(orgSlug: string | undefined) {
  const canRead = useHasPermission('workflow:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listWorkflows(orgSlug!, signal),
    queryKey: queryKeys.workflows(orgSlug ?? ''),
  })
}

/** One run with its steps. Refreshes while the run is open. */
export function useWorkflowRun(
  orgSlug: string,
  slug: string,
  runId: null | string,
) {
  return useQuery({
    enabled: !!runId,
    queryFn: ({ signal }) => getWorkflowRun(orgSlug, slug, runId!, signal),
    queryKey: queryKeys.workflowRun(orgSlug, slug, runId ?? ''),
    refetchInterval: (query) =>
      query.state.data && isOpen(query.state.data.status) ? LIVE_MS : false,
    // A run changes under the cache: read it again whenever it shows.
    staleTime: 0,
  })
}

/** The runs of a workflow, newest first. Refreshes while one is open. */
export function useWorkflowRuns(
  orgSlug: string,
  slug: string | undefined,
  enabled: boolean,
) {
  return useQuery({
    enabled: enabled && !!slug,
    queryFn: ({ signal }) => listWorkflowRuns(orgSlug, slug!, signal),
    queryKey: queryKeys.workflowRuns(orgSlug, slug ?? ''),
    refetchInterval: (query) =>
      query.state.data?.some((r) => isOpen(r.status)) ? LIVE_MS : false,
    staleTime: 0,
  })
}

/** One saved version. Disabled for ``null``. */
export function useWorkflowVersion(
  orgSlug: string,
  slug: string | undefined,
  version: null | number,
) {
  return useQuery({
    ...workflowVersionQuery(orgSlug, slug ?? '', version ?? 0),
    enabled: !!slug && version !== null,
  })
}

/** The query of one saved version, shared by the hook and `fetchQuery`. */
export function workflowVersionQuery(
  orgSlug: string,
  slug: string,
  version: number,
) {
  return queryOptions({
    queryFn: ({ signal }) => getWorkflowVersion(orgSlug, slug, version, signal),
    queryKey: [...queryKeys.workflow(orgSlug, slug), 'versions', version],
    // A version never changes.
    staleTime: Infinity,
  })
}
