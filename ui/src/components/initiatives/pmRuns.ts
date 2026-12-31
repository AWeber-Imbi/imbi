import { useInfiniteQuery } from '@tanstack/react-query'

import { listInitiativeProposals, listPMRuns } from '@/api/endpoints'
import { queryKeys } from '@/lib/queryKeys'
import type { InitiativeProposal, PMMessage } from '@/types'

/** A message with the proposal of the same claim, or a proposal alone. */
export type ThreadItem =
  | {
      at: string
      id: string
      message: PMMessage
      proposal?: InitiativeProposal
    }
  | {
      at: string
      id: string
      message?: undefined
      proposal: InitiativeProposal
    }

/** The messages that have `q` in their text, newest page first. */
export function useMessages(orgSlug: string, key: string, q = '') {
  return useInfiniteQuery({
    getNextPageParam: (last: Awaited<ReturnType<typeof listPMRuns>>) =>
      last.nextCursor,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      listPMRuns(
        orgSlug,
        key,
        { cursor: pageParam, q: q || undefined },
        signal,
      ),
    queryKey: queryKeys.initiatives(orgSlug, key, 'pm-runs', q),
  })
}

/** The messages and the proposals of the conversation, oldest first.
 * Each has its own pages, so an item shows only when both are loaded
 * back to its time. */
export function useThread(orgSlug: string, key: string) {
  const messages = useMessages(orgSlug, key)
  const proposals = useInfiniteQuery({
    getNextPageParam: (
      last: Awaited<ReturnType<typeof listInitiativeProposals>>,
    ) => last.nextCursor,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      listInitiativeProposals(
        orgSlug,
        key,
        { cursor: pageParam, order: 'newest', thread: true },
        signal,
      ),
    queryKey: queryKeys.initiatives(orgSlug, key, 'pm-proposals'),
  })
  const sent = messages.data?.pages.flatMap((p) => p.messages) ?? []
  const made = proposals.data?.pages.flatMap((p) => p.proposals) ?? []
  const oldest = (times: string[]) => Math.min(...times.map(Date.parse))
  const since = Math.max(
    messages.hasNextPage ? oldest(sent.map((m) => m.created_at)) : -Infinity,
    proposals.hasNextPage ? oldest(made.map((p) => p.created_at)) : -Infinity,
  )
  const byClaim = new Map(made.map((p) => [p.claim, p]))
  const joined = new Set<string>()
  const items: ThreadItem[] = sent.map((message) => {
    const proposal =
      message.kind === 'pm' && message.claim
        ? byClaim.get(message.claim)
        : undefined
    if (proposal) joined.add(proposal.id)
    return { at: message.created_at, id: message.id, message, proposal }
  })
  for (const proposal of made)
    if (!joined.has(proposal.id))
      items.push({ at: proposal.created_at, id: proposal.id, proposal })
  return {
    error: messages.error ?? proposals.error,
    hasOlder: messages.hasNextPage || proposals.hasNextPage,
    isLoaded: !!messages.data && !!proposals.data,
    isLoadingOlder: messages.isFetchingNextPage || proposals.isFetchingNextPage,
    items: items
      // A reply is older than its proposal: keep both if one is in range.
      .filter(
        (item) =>
          Date.parse(item.at) >= since ||
          (!!item.proposal && Date.parse(item.proposal.created_at) >= since),
      )
      .sort((a, b) => Date.parse(a.at) - Date.parse(b.at)),
    loadOlder: () => {
      if (messages.hasNextPage) void messages.fetchNextPage()
      if (proposals.hasNextPage) void proposals.fetchNextPage()
    },
    /** A run that a person asked for has no answer yet. */
    waiting: sent.some((m) => m.waiting),
  }
}
