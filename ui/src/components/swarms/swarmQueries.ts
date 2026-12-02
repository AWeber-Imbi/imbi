import { useEffect, useRef } from 'react'

import { useQuery } from '@tanstack/react-query'

import {
  getSwarm,
  getSwarmRun,
  getSwarmVersion,
  listSwarmProjectRuns,
  listSwarmRuns,
  listSwarmRunSelections,
  listSwarms,
  listSwarmVersions,
} from '@/api/endpoints'
import { queryKeys } from '@/lib/queryKeys'

import { isRunOpen } from './runs'
import type { SwarmRun } from './types'

/** How often an open run refreshes. */
const LIVE_MS = 3000

/** How often the project runs of an open run refresh. */
const PROJECT_RUNS_MS = 10_000

/** The project runs of a run. They refresh less often than the run. */
export function useProjectRuns(
  orgSlug: string,
  slug: string,
  run: SwarmRun | undefined,
) {
  const open = !!run && isRunOpen(run.state)
  const query = useQuery({
    enabled: !!run,
    queryFn: ({ signal }) =>
      listSwarmProjectRuns(orgSlug, slug, run!.id, signal),
    queryKey: [
      ...queryKeys.swarms(orgSlug, slug, 'runs', run?.id ?? ''),
      'project-runs',
    ],
    refetchInterval: open ? PROJECT_RUNS_MS : false,
  })
  useRefetchWhenClosed(open, query.refetch)
  return query
}

/** The selection rows of a run. They change only while it selects. */
export function useRunSelections(
  orgSlug: string,
  slug: string,
  run: SwarmRun | undefined,
) {
  const open = run?.state === 'selecting' && !run.selection_done_at
  const query = useQuery({
    enabled: !!run,
    queryFn: ({ signal }) =>
      listSwarmRunSelections(orgSlug, slug, run!.id, signal),
    queryKey: [
      ...queryKeys.swarms(orgSlug, slug, 'runs', run?.id ?? ''),
      'selections',
    ],
    refetchInterval: open ? LIVE_MS : false,
  })
  useRefetchWhenClosed(open, query.refetch)
  return query
}

export function useSwarm(orgSlug: string, slug: string) {
  return useQuery({
    queryFn: ({ signal }) => getSwarm(orgSlug, slug, signal),
    queryKey: queryKeys.swarms(orgSlug, slug),
  })
}

/** One run, live while it is open. */
export function useSwarmRun(orgSlug: string, slug: string, runId: string) {
  return useQuery({
    queryFn: ({ signal }) => getSwarmRun(orgSlug, slug, runId, signal),
    queryKey: queryKeys.swarms(orgSlug, slug, 'runs', runId),
    refetchInterval: (query) =>
      query.state.data && isRunOpen(query.state.data.state) ? LIVE_MS : false,
  })
}

/** The runs of a swarm, newest first. Refreshes while one is open. */
export function useSwarmRuns(orgSlug: string, slug: string) {
  return useQuery({
    queryFn: ({ signal }) => listSwarmRuns(orgSlug, slug, signal),
    queryKey: queryKeys.swarms(orgSlug, slug, 'runs'),
    refetchInterval: (query) =>
      query.state.data?.some((r) => isRunOpen(r.state)) ? LIVE_MS : false,
  })
}

export function useSwarms(orgSlug: string) {
  return useQuery({
    queryFn: ({ signal }) => listSwarms(orgSlug, signal),
    queryKey: queryKeys.swarms(orgSlug),
  })
}

/** One version with its definition. Disabled for `null`. */
export function useSwarmVersion(
  orgSlug: string,
  slug: string,
  version: null | number,
) {
  return useQuery({
    enabled: version !== null,
    queryFn: ({ signal }) => getSwarmVersion(orgSlug, slug, version!, signal),
    queryKey: queryKeys.swarms(orgSlug, slug, 'versions', version ?? 0),
    // A numbered version does not change; the draft changes on save.
    staleTime: 60_000,
  })
}

export function useSwarmVersions(orgSlug: string, slug: string) {
  return useQuery({
    queryFn: ({ signal }) => listSwarmVersions(orgSlug, slug, signal),
    queryKey: queryKeys.swarms(orgSlug, slug, 'versions'),
  })
}

/** Fetch one last time when a polled phase closes, so the rows are final. */
function useRefetchWhenClosed(open: boolean, refetch: () => unknown) {
  const wasOpen = useRef(open)
  useEffect(() => {
    if (wasOpen.current && !open) void refetch()
    wasOpen.current = open
  }, [open, refetch])
}
