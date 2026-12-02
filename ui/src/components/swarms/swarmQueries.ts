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

const live = (run: SwarmRun | undefined) =>
  run && isRunOpen(run.state) ? LIVE_MS : false

export function useSwarm(orgSlug: string, slug: string) {
  return useQuery({
    queryFn: ({ signal }) => getSwarm(orgSlug, slug, signal),
    queryKey: queryKeys.swarms(orgSlug, slug),
  })
}

/** One run, its selection rows, and its project runs, live while open. */
export function useSwarmRun(orgSlug: string, slug: string, runId: string) {
  const key = queryKeys.swarms(orgSlug, slug, 'runs', runId)
  const run = useQuery({
    queryFn: ({ signal }) => getSwarmRun(orgSlug, slug, runId, signal),
    queryKey: key,
    refetchInterval: (query) => live(query.state.data),
  })
  const interval = live(run.data)
  const selections = useQuery({
    enabled: !!run.data,
    queryFn: ({ signal }) =>
      listSwarmRunSelections(orgSlug, slug, runId, signal),
    queryKey: [...key, 'selections'],
    refetchInterval: interval,
  })
  const projectRuns = useQuery({
    enabled: !!run.data,
    queryFn: ({ signal }) => listSwarmProjectRuns(orgSlug, slug, runId, signal),
    queryKey: [...key, 'project-runs'],
    refetchInterval: interval,
  })
  return { projectRuns, run, selections }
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
