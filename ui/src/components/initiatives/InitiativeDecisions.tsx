import { useState } from 'react'

import { Link } from 'react-router-dom'

import {
  useInfiniteQuery,
  useMutation,
  useQueryClient,
} from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  acceptInitiativeProposal,
  listInitiativeProposals,
  rejectInitiativeProposal,
} from '@/api/endpoints'
import { formatMoney } from '@/components/agents/agentDraft'
import { ticketsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { Checkbox } from '@/components/ui/checkbox'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { extractApiErrorDetail } from '@/lib/apiError'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeProposal, ProposalAction } from '@/types'

import { initiativePath, labelOf } from './initiativeData'

type Status = InitiativeProposal['status']

const STATUSES: readonly Status[] = ['pending', 'applied', 'rejected']

const PROPOSAL_KIND: Record<Status, StatusKind> = {
  applied: 'success',
  pending: 'pending',
  rejected: 'neutral',
}

const ACTION_KIND: Record<ProposalAction['state'], StatusKind> = {
  applied: 'success',
  cleared: 'neutral',
  failed: 'danger',
  pending: 'pending',
  recommended: 'info',
  refused: 'danger',
  rejected: 'neutral',
}

/** The fields of an action that a person reads before a decision (F5). */
const FIELDS = [
  ['title', 'Title'],
  ['assignee', 'Assignee'],
  ['projects', 'Projects'],
  ['prerequisites', 'Prerequisites'],
  ['stage', 'Stage'],
  ['after', 'After'],
  ['level', 'Level'],
  ['other', 'Other initiative'],
  ['first', 'Goes first'],
  ['need', 'Needed'],
  ['effect', 'Effect on target dates'],
  ['reason', 'Reason'],
] as const

/** The decision log of the PM agent, and the approval of each pending
 * proposal (ADR 0040). The filter is `?status=`; `open` is in the path. */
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
  const status = STATUSES.find((s) => s === params.get('status'))
  const {
    data,
    error,
    fetchNextPage,
    hasNextPage,
    isFetchingNextPage,
    isFetchNextPageError,
  } = useInfiniteQuery({
    getNextPageParam: (last: { nextCursor?: string }) => last.nextCursor,
    initialPageParam: undefined as string | undefined,
    queryFn: ({ pageParam, signal }) =>
      listInitiativeProposals(
        orgSlug,
        initiative.key,
        { cursor: pageParam, status },
        signal,
      ),
    queryKey: queryKeys.initiatives(
      orgSlug,
      initiative.key,
      'proposals',
      status ?? 'all',
    ),
  })
  // A failed next page keeps the loaded proposals.
  if (error && !data)
    return <ErrorBanner error={error} title="Failed to load the proposals" />
  const proposals = data?.pages.flatMap((p) => p.proposals) ?? []
  const search = params.toString() ? `?${params}` : ''
  return (
    <div className="flex max-w-4xl flex-col gap-3">
      <SegmentedControl
        ariaLabel="Status"
        className="self-start"
        onValueChange={(v) => patch({ status: v === 'all' ? null : v })}
        value={status ?? 'all'}
      >
        {['all', ...STATUSES].map((f) => (
          <SegmentedControlItem key={f} value={f}>
            {labelOf(f)}
          </SegmentedControlItem>
        ))}
      </SegmentedControl>
      {data && !proposals.length && (
        <p className="text-tertiary text-sm">No proposals.</p>
      )}
      {/* ponytail: an open proposal shows only when it is on a loaded page;
          a GET of one proposal is the upgrade. */}
      {proposals.map((p) => {
        const isOpen = p.id === open
        const to = initiativePath(
          initiative.key,
          'decisions',
          ...(isOpen ? [] : [p.id]),
        )
        return (
          <Card className="flex flex-col gap-3 p-4" key={p.id}>
            <Link
              aria-expanded={isOpen}
              className="flex items-start justify-between gap-3"
              to={to + search}
            >
              <span className="text-primary text-sm font-medium">
                {p.summary}
              </span>
              <StatusBadge status={PROPOSAL_KIND[p.status]}>
                {labelOf(p.status)}
              </StatusBadge>
            </Link>
            <ProposalBody
              initiative={initiative}
              open={isOpen}
              orgSlug={orgSlug}
              proposal={p}
            />
          </Card>
        )
      })}
      {hasNextPage && (
        <div className="flex items-center gap-3">
          <Button
            disabled={isFetchingNextPage}
            onClick={() => void fetchNextPage()}
            size="sm"
            variant="outline"
          >
            {isFetchingNextPage ? 'Loading…' : 'Load more'}
          </Button>
          {isFetchNextPageError && (
            <span className="text-danger text-xs" role="alert">
              {extractApiErrorDetail(error)}
            </span>
          )}
        </div>
      )}
    </div>
  )
}

/** The decision of a proposal and, when `open`, its actions. */
export function ProposalBody({
  initiative,
  open,
  orgSlug,
  proposal: p,
}: {
  initiative: Pick<Initiative, 'key'>
  open: boolean
  orgSlug: string
  proposal: InitiativeProposal
}) {
  return (
    <>
      <Decision proposal={p} />
      {open &&
        (p.may_decide ? (
          <Approval initiative={initiative} orgSlug={orgSlug} proposal={p} />
        ) : (
          <Actions orgSlug={orgSlug} proposal={p} />
        ))}
    </>
  )
}

function ActionBody({
  action: { action: sent, changes, reason, state, ticket: made },
  orgSlug,
}: {
  action: ProposalAction
  orgSlug: string
}) {
  // A pending change names its ticket only in what the PM agent sent.
  const ticket = made || text(sent.ticket)
  const kind = text(sent.action)
  const spec = [
    text(sent.document),
    sent.version ? `v${text(sent.version)}` : '',
    text(sent.part),
  ]
    .filter(Boolean)
    .join(' · ')
  return (
    <div className="flex min-w-0 flex-1 flex-col gap-1 text-sm">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-primary font-medium">
          {/* A malformed action is refused, and can have no kind. */}
          {kind ? labelOf(kind) : 'Unknown action'}
        </span>
        <StatusBadge status={ACTION_KIND[state]}>
          {state === 'recommended' ? 'Recommendation' : labelOf(state)}
        </StatusBadge>
        {ticket && (
          <Link
            className="text-action font-mono text-xs hover:underline"
            to={ticketsPath(orgSlug, ticket)}
          >
            {ticket}
          </Link>
        )}
      </div>
      <dl className="grid grid-cols-[8rem_minmax(0,1fr)] gap-x-3 gap-y-0.5 text-[13px]">
        {FIELDS.filter(([f]) => text(sent[f])).map(([f, label]) => (
          <Field key={f} label={label} value={text(sent[f])} />
        ))}
        {spec && <Field label="Basis" value={spec} />}
        {Object.entries(changes ?? {}).map(([f, c]) => {
          const { from, to } = (c ?? {}) as { from?: unknown; to?: unknown }
          return (
            <Field
              key={f}
              label={labelOf(f)}
              value={`${text(from) || '—'} → ${text(to) || '—'}`}
            />
          )
        })}
      </dl>
      {text(sent.description) && (
        <p className="text-secondary text-[13px] whitespace-pre-wrap">
          {text(sent.description)}
        </p>
      )}
      {reason && <p className="text-danger text-[13px]">{reason}</p>}
    </div>
  )
}

function Actions({
  cleared,
  onClear,
  orgSlug,
  proposal,
}: {
  cleared?: number[]
  onClear?: (at: number, on: boolean) => void
  orgSlug: string
  proposal: InitiativeProposal
}) {
  return (
    <ol className="divide-tertiary border-tertiary flex flex-col divide-y border-t">
      {proposal.actions.map((a, at) => (
        <li className="flex gap-3 py-3" key={at}>
          {onClear && a.state === 'pending' && (
            <Checkbox
              aria-label={`Clear action ${at + 1}`}
              checked={cleared?.includes(at)}
              className="mt-0.5"
              onCheckedChange={(v) => onClear(at, v === true)}
            />
          )}
          <ActionBody action={a} orgSlug={orgSlug} />
        </li>
      ))}
    </ol>
  )
}

/** Each pending action with a box to clear it, and Accept and Reject. */
function Approval({
  initiative,
  orgSlug,
  proposal,
}: {
  initiative: Pick<Initiative, 'key'>
  orgSlug: string
  proposal: InitiativeProposal
}) {
  const [cleared, setCleared] = useState<number[]>([])
  const queryClient = useQueryClient()
  const decide = useMutation({
    mutationFn: (accept: boolean) =>
      accept
        ? acceptInitiativeProposal(
            orgSlug,
            initiative.key,
            proposal.id,
            cleared,
          )
        : rejectInitiativeProposal(orgSlug, initiative.key, proposal.id),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    // A reject changes the log and To do; an accept also makes tickets.
    onSettled: (_, __, accept) =>
      Promise.all(
        [
          queryKeys.initiatives(orgSlug, initiative.key, 'proposals'),
          // The PM tab has its own list of the proposals.
          queryKeys.initiatives(orgSlug, initiative.key, 'pm-proposals'),
          // To do has the proposals that wait on the user.
          queryKeys.tickets(orgSlug),
          ...(accept
            ? [
                queryKeys.initiatives(orgSlug, initiative.key),
                // A change or a close of a ticket.
                queryKeys.ticket(orgSlug),
              ]
            : []),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  })
  return (
    <>
      <Actions
        cleared={cleared}
        onClear={(at, on) =>
          setCleared(on ? [...cleared, at] : cleared.filter((i) => i !== at))
        }
        orgSlug={orgSlug}
        proposal={proposal}
      />
      <div className="flex justify-end gap-2">
        <Button
          disabled={decide.isPending}
          onClick={() => decide.mutate(false)}
          size="sm"
          variant="outline"
        >
          Reject
        </Button>
        <Button
          disabled={decide.isPending}
          onClick={() => decide.mutate(true)}
          size="sm"
        >
          {cleared.length ? 'Accept the others' : 'Accept'}
        </Button>
      </div>
    </>
  )
}

/** Who decided the proposal, and when. */
function Decision({ proposal: p }: { proposal: InitiativeProposal }) {
  return (
    <div className="text-tertiary flex flex-wrap gap-x-3 text-xs">
      <span>
        Proposed <RelativeTime value={p.created_at} />
      </span>
      <span>
        {plural(p.actions.length, { one: '# action', other: '# actions' })}
      </span>
      {p.cost_usd != null && <span>{formatMoney(p.cost_usd)}</span>}
      {p.status === 'pending' ? (
        <span>Waits for a decision</span>
      ) : p.decided_by ? (
        <span>
          {labelOf(p.status)} by {p.decided_by}{' '}
          {p.decided_at && <RelativeTime value={p.decided_at} />}
        </span>
      ) : (
        <span>Applied at once</span>
      )}
    </div>
  )
}

function Field({ label, value }: { label: string; value: string }) {
  return (
    <>
      <dt className="text-tertiary">{label}</dt>
      <dd className="text-primary min-w-0 wrap-break-word">{value}</dd>
    </>
  )
}

function text(v: unknown): string {
  if (v == null || v === '') return ''
  if (typeof v === 'string') return v
  if (Array.isArray(v)) return v.map(text).join(', ')
  return JSON.stringify(v)
}
