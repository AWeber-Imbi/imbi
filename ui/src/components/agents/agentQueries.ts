import { useMemo } from 'react'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  type AgentUsageParams,
  getAgentToolCatalog,
  getAgentUsage,
  listAgents,
  listEnvironments,
  patchAgent,
  resolvePrompt,
} from '@/api/endpoints'
import { useHasPermission } from '@/hooks/useHasPermission'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'
import type { Agent, PromptVersion } from '@/types'

/** The agents of an org. Disabled when the user may not read agents. */
export function useAgentList(orgSlug: string | undefined) {
  const canRead = useHasPermission('agent:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => listAgents(orgSlug!, signal),
    queryKey: queryKeys.agents(orgSlug ?? ''),
  })
}

/**
 * The agents of an org keyed by id and by slug: ticket rows record an
 * agent by id, and changes an agent makes record it by slug.
 */
export function useAgentLookup(orgSlug: string | undefined) {
  const { data: agents, isLoading } = useAgentList(orgSlug)
  const agentMap = useMemo(
    () =>
      new Map(
        (agents ?? []).flatMap((a) => [
          [a.id, a],
          [a.slug, a],
        ]),
      ),
    [agents],
  )
  return { agentMap, isLoading }
}

/**
 * The tools that an agent can use. The server keeps the catalog for five
 * minutes; `refresh` lists it again and replaces the cached data.
 */
export function useAgentToolCatalog(orgSlug: string) {
  const queryClient = useQueryClient()
  const queryKey = queryKeys.agentToolCatalog(orgSlug)
  const query = useQuery({
    queryFn: ({ signal }) => getAgentToolCatalog(orgSlug, false, signal),
    queryKey,
    staleTime: 60_000,
  })
  const refresh = useMutation({
    mutationFn: () => getAgentToolCatalog(orgSlug, true),
    onSuccess: (catalog) => queryClient.setQueryData(queryKey, catalog),
  })
  return { query, refresh }
}

/**
 * Token use and cost of the agents of an org. Disabled when the user
 * may not read tickets.
 */
export function useAgentUsage(
  orgSlug: string | undefined,
  params: AgentUsageParams = {},
) {
  const canRead = useHasPermission('ticket:read', orgSlug)
  return useQuery({
    enabled: !!orgSlug && canRead,
    queryFn: ({ signal }) => getAgentUsage(orgSlug!, params, signal),
    queryKey: queryKeys.agentUsage(orgSlug ?? '', params),
  })
}

/** The environments of an org, in their sort order. */
export function useOrgEnvironments(orgSlug: string) {
  return useQuery({
    queryFn: ({ signal }) => listEnvironments(orgSlug, signal),
    queryKey: queryKeys.environments(orgSlug),
    select: (environments) =>
      [...environments].sort(
        (a, b) =>
          (a.sort_order ?? 0) - (b.sort_order ?? 0) ||
          a.name.localeCompare(b.name),
      ),
  })
}

/**
 * The prompt version that `ref` resolves to. The data is null when the
 * prompt or its label does not exist (a 404); other errors stay errors.
 */
export function usePromptResolution(
  ref: null | string | undefined,
  orgSlug: string,
) {
  return useQuery<null | PromptVersion>({
    enabled: !!ref,
    queryFn: async ({ signal }) => {
      try {
        const resolution = await resolvePrompt(orgSlug, ref!, signal)
        return resolution.version
      } catch (error) {
        if (error instanceof ApiError && error.status === 404) return null
        throw error
      }
    },
    queryKey: queryKeys.promptResolution(ref ?? '', orgSlug),
  })
}

/** PATCH `enabled` with an optimistic list update; roll back on error. */
export function useToggleAgentEnabled(orgSlug: string) {
  const queryClient = useQueryClient()
  const key = queryKeys.agents(orgSlug)
  return useMutation({
    mutationFn: ({ enabled, slug }: { enabled: boolean; slug: string }) =>
      patchAgent(orgSlug, slug, [
        { op: 'replace', path: '/enabled', value: enabled },
      ]),
    onError: (error, _vars, previous) => {
      if (previous) queryClient.setQueryData(key, previous)
      toast.error(
        `Failed to change the agent status: ${extractApiErrorDetail(error)}`,
      )
    },
    onMutate: async ({ enabled, slug }) => {
      await queryClient.cancelQueries({ queryKey: key })
      const previous = queryClient.getQueryData<Agent[]>(key)
      queryClient.setQueryData<Agent[]>(key, (rows) =>
        rows?.map((a) => (a.slug === slug ? { ...a, enabled } : a)),
      )
      return previous
    },
    onSettled: () => queryClient.invalidateQueries({ queryKey: key }),
  })
}
