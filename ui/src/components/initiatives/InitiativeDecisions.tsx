import { type KeyboardEvent, useState } from 'react'

import { Link, useNavigate } from 'react-router-dom'

import {
  keepPreviousData,
  useInfiniteQuery,
  useQuery,
} from '@tanstack/react-query'
import { flushSync } from 'react-dom'

import {
  countInitiativeProposals,
  listInitiativeProposals,
} from '@/api/endpoints'
import { ticketsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import {
  Table,
  TableBody,
  TableCell,
  TableHead,
  TableHeader,
  TableRow,
} from '@/components/ui/table'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeProposal, ProposalFilters } from '@/types'

import { DecisionFilters } from './DecisionFilters'
import { DecisionPanel } from './DecisionPanel'
import { initiativePath } from './initiativeData'
import {
  kindLabel,
  type Outcome,
  OUTCOME,
  outcomeLabel,
  proposalTitle,
  ticketOf,
  useProposal,
} from './proposalParts'

const PAGE = 50

/** The tabs that always show; the others only when they count one. */
const MAIN: readonly Outcome[] = ['pending', 'applied', 'refused', 'rejected']

/** The decision log of the PM agent, and the approval of each pending
 * proposal (ADR 0040). The filters are in the query of the URL; the open
 * proposal is in the path. */
export function InitiativeDecisions({
  initiative,
  open,
  orgSlug,
}: {
  initiative: Initiative
  /** The id of the open proposal. */
  open?: string
  orgSlug: string
}) {
  const [params, patch] = useUrlPatch()
  const navigate = useNavigate()
  const search = params.toString() ? `?${params}` : ''
  const filters = filtersOf(params)
  const key = (...rest: string[]) =>
    queryKeys.initiatives(orgSlug, initiative.key, 'proposals', ...rest)
  const filterKey = JSON.stringify(filters)
  // The page of the table starts again when the filters change.
  const [paged, setPaged] = useState({ filterKey, page: 0 })
  const list = useInfiniteQuery({
    getNextPageParam: (last: { nextCursor?: string }) => last.nextCursor,
    initialPageParam: undefined as string | undefined,
    placeholderData: keepPreviousData,
    queryFn: ({ pageParam, signal }) =>
      listInitiativeProposals(
        orgSlug,
        initiative.key,
        { ...filters, cursor: pageParam, limit: PAGE },
        signal,
      ),
    queryKey: key('list', filterKey),
  })
  const counts = useQuery({
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) =>
      countInitiativeProposals(orgSlug, initiative.key, filters, signal),
    queryKey: key('counts', filterKey),
  })
  const loaded = list.data?.pages.flatMap((p) => p.proposals) ?? []
  // A refetch after a decision can remove the last page.
  const filled = list.data?.pages.filter((p) => p.proposals.length).length ?? 0
  const page =
    paged.filterKey === filterKey
      ? Math.max(0, Math.min(paged.page, filled - 1))
      : 0
  const rows = list.data?.pages[page]?.proposals ?? []
  const inList = loaded.find((p) => p.id === open)
  // A deep link, or a decision that left the filter.
  const one = useProposal(
    orgSlug,
    initiative.key,
    open ?? '',
    !!open && !!list.data && !inList,
  )
  const shown = inList ?? (open ? one.data : undefined)
  const pathOf = (id?: string) =>
    initiativePath(initiative.key, 'decisions', ...(id ? [id] : [])) + search
  const select = (id?: string) => navigate(pathOf(id), { replace: true })

  const outcomes = counts.data?.outcomes ?? {}
  const total = Object.values(outcomes).reduce((a, b) => a + b, 0)
  const active = filters.outcome?.[0]
  const hits = active ? (outcomes[active] ?? 0) : total
  const last = page * PAGE + rows.length

  const older = async () => {
    if (!list.data?.pages[page + 1]) {
      const next = await list.fetchNextPage()
      if (!next.data?.pages[page + 1]) return
    }
    setPaged({ filterKey, page: page + 1 })
  }

  const move = (e: KeyboardEvent<HTMLElement>) => {
    if (e.key !== 'ArrowDown' && e.key !== 'ArrowUp') return
    // A field or a menu keeps its arrows.
    if ((e.target as HTMLElement).closest('input, textarea, [role=menu]'))
      return
    e.preventDefault()
    const at = loaded.findIndex((p) => p.id === open)
    const to = at + (e.key === 'ArrowDown' ? 1 : -1)
    const next = loaded[at < 0 ? page * PAGE : to]
    // The rows of the old filter must not set the page of the new one.
    if (!next || list.isPlaceholderData) return
    const table = e.currentTarget
    flushSync(() =>
      setPaged({ filterKey, page: Math.floor(loaded.indexOf(next) / PAGE) }),
    )
    // Enter must open the selected proposal, also after a change of page.
    table.querySelector<HTMLElement>(`[data-id="${next.id}"] a`)?.focus()
    select(next.id)
  }

  if (list.error && !list.data)
    return (
      <ErrorBanner error={list.error} title="Failed to load the proposals" />
    )
  const filtered = [...params.keys()].length > 0
  return (
    <div className="flex flex-col gap-4">
      <DecisionFilters counts={counts.data} onPatch={patch} params={params} />
      {(list.error || counts.error || one.error) && (
        <ErrorBanner
          error={list.error ?? counts.error ?? one.error}
          title="Failed to load the proposals"
        />
      )}
      <div className="flex flex-wrap items-center gap-3">
        <SegmentedControl
          ariaLabel="Outcome"
          onValueChange={(v) =>
            patch({ outcome: v === 'all' ? null : v, status: null })
          }
          value={active ?? 'all'}
        >
          <SegmentedControlItem value="all">All {total}</SegmentedControlItem>
          {(Object.keys(OUTCOME) as Outcome[])
            .filter((o) => MAIN.includes(o) || outcomes[o] || o === active)
            .map((o) => (
              <SegmentedControlItem key={o} value={o}>
                {outcomeLabel(o, counts.data?.may_decide ?? false)}{' '}
                {outcomes[o] ?? 0}
              </SegmentedControlItem>
            ))}
        </SegmentedControl>
        {filtered && (
          <Button
            onClick={() =>
              patch(
                Object.fromEntries([...params.keys()].map((k) => [k, null])),
              )
            }
            size="sm"
            variant="ghost"
          >
            Clear filters
          </Button>
        )}
        <div className="text-secondary ml-auto flex items-center gap-2 text-sm tabular-nums">
          <span aria-live="polite">
            {rows.length
              ? `${page * PAGE + 1} to ${last} of ${hits}`
              : '0 decisions'}
          </span>
          <Button
            disabled={!page}
            onClick={() => setPaged({ filterKey, page: page - 1 })}
            size="sm"
            variant="outline"
          >
            Newer
          </Button>
          <Button
            disabled={
              list.isFetchingNextPage ||
              list.isPlaceholderData ||
              (!list.data?.pages[page + 1] && !list.hasNextPage)
            }
            onClick={() => void older()}
            size="sm"
            variant="outline"
          >
            Older
          </Button>
        </div>
      </div>
      <div className="flex flex-wrap items-stretch gap-4">
        {/* The arrows move in the table only; the panel keeps its own. */}
        <div
          className="border-tertiary h-[35rem] min-w-0 flex-[999_1_35rem] overflow-auto rounded-lg border"
          onKeyDown={move}
        >
          <Table className="min-w-[48rem] table-fixed">
            <TableHeader>
              <TableRow>
                <TableHead className="w-[13%]">Outcome</TableHead>
                <TableHead className="w-[37%]">Decision</TableHead>
                <TableHead className="w-[17%]">Action</TableHead>
                <TableHead className="w-[12%]">Ticket</TableHead>
                <TableHead className="w-[11%]">By</TableHead>
                <TableHead className="w-[10%]">Proposed</TableHead>
              </TableRow>
            </TableHeader>
            <TableBody>
              {rows.map((p) => (
                <Row
                  key={p.id}
                  onSelect={() => select(p.id)}
                  orgSlug={orgSlug}
                  proposal={p}
                  selected={p.id === open}
                  to={pathOf(p.id)}
                />
              ))}
            </TableBody>
          </Table>
          {list.data && !rows.length && (
            <p className="text-tertiary p-8 text-center text-sm">
              {filtered ? 'No decisions match these filters.' : 'No proposals.'}
            </p>
          )}
        </div>
        {shown && (
          <DecisionPanel
            initiative={initiative}
            onClose={() => select()}
            orgSlug={orgSlug}
            proposal={shown}
          />
        )}
      </div>
    </div>
  )
}

/** The filters of the URL, as the API takes them. */
function filtersOf(params: URLSearchParams): ProposalFilters {
  // `?status=` is the filter of an old link.
  const status = params.get('status')
  const outcome =
    params.get('outcome') ??
    (status === 'pending' || status === 'rejected' ? status : null)
  // `applied` is more than one outcome, so the API takes it as a status.
  const applied = !outcome && status === 'applied'
  const actions = params.getAll('action')
  return {
    action: actions.length ? (actions as ProposalFilters['action']) : undefined,
    decided_by: params.get('by') ?? undefined,
    outcome: outcome && outcome in OUTCOME ? [outcome as Outcome] : undefined,
    q: params.get('q') ?? undefined,
    since: params.get('from') ?? undefined,
    status: applied ? 'applied' : undefined,
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
    until: params.get('to') ?? undefined,
  }
}

function Row({
  onSelect,
  orgSlug,
  proposal: p,
  selected,
  to,
}: {
  onSelect: () => void
  orgSlug: string
  proposal: InitiativeProposal
  selected: boolean
  to: string
}) {
  const action = p.actions[0]
  const ticket = ticketOf(action)
  return (
    <TableRow
      aria-selected={selected}
      className="cursor-pointer"
      data-id={p.id}
      data-state={selected ? 'selected' : undefined}
      onClick={onSelect}
    >
      <TableCell className="px-3 py-2">
        <StatusBadge status={OUTCOME[p.outcome].kind}>
          {outcomeLabel(p.outcome, p.may_decide)}
        </StatusBadge>
      </TableCell>
      <TableCell className="truncate px-3 py-2 font-medium">
        <Link
          onClick={(e) => e.stopPropagation()}
          replace
          title={proposalTitle(p)}
          to={to}
        >
          {proposalTitle(p)}
        </Link>
      </TableCell>
      <TableCell className="text-secondary truncate px-3 py-2">
        {kindLabel(action)}
      </TableCell>
      <TableCell className="truncate px-3 py-2">
        {ticket && (
          <Link
            className="text-action font-mono text-xs hover:underline"
            onClick={(e) => e.stopPropagation()}
            to={ticketsPath(orgSlug, ticket)}
          >
            {ticket}
          </Link>
        )}
      </TableCell>
      <TableCell className="text-secondary truncate px-3 py-2">
        {p.decided_by ?? (p.automatic ? 'Auto' : '')}
      </TableCell>
      <TableCell className="text-secondary px-3 py-2">
        <RelativeTime value={p.created_at} />
      </TableCell>
    </TableRow>
  )
}
