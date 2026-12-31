import { useState } from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { toast } from 'sonner'

import {
  acceptInitiativeProposal,
  getInitiativeProposal,
  rejectInitiativeProposal,
} from '@/api/endpoints'
import { formatMoney } from '@/components/agents/agentDraft'
import { ticketsPath } from '@/components/agents/agentsNav'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { StatusBadge, type StatusKind } from '@/components/ui/status-badge'
import { extractApiErrorDetail } from '@/lib/apiError'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeProposal, ProposalAction } from '@/types'

import { labelOf } from './initiativeData'

export type Outcome = InitiativeProposal['outcome']

export const OUTCOME: Record<Outcome, { kind: StatusKind; label: string }> = {
  applied: { kind: 'success', label: 'Applied' },
  applying: { kind: 'info', label: 'Applying' },
  failed: { kind: 'danger', label: 'Failed' },
  partly_applied: { kind: 'warning', label: 'Partly applied' },
  pending: { kind: 'pending', label: 'Needs you' },
  recommended: { kind: 'info', label: 'Recommendation' },
  refused: { kind: 'danger', label: 'Refused' },
  rejected: { kind: 'neutral', label: 'Rejected' },
}

/** A pending proposal "needs you" only for the person who can decide. */
export const outcomeLabel = (outcome: Outcome, mayDecide: boolean) =>
  outcome === 'pending' && !mayDecide ? 'Waiting' : OUTCOME[outcome].label

/** The title of the first action, with the count of the others. An action
 * with no title gives the summary. */
export function proposalTitle(p: InitiativeProposal): string {
  const title = text(p.actions[0]?.action.title)
  if (!title) return p.summary
  const more = p.actions.length - 1
  return more ? `${title} +${more} more` : title
}

/** The label of the kind of an action. A malformed one can have none. */
export const kindLabel = (action?: Pick<ProposalAction, 'action'>) =>
  text(action?.action.action)
    ? labelOf(text(action?.action.action))
    : 'Unknown action'

/** The ticket of an action: the one that it made, or that it names. */
export const ticketOf = (action?: ProposalAction) =>
  action?.ticket || text(action?.action.ticket)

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

/** The decision of a proposal and its actions. */
export function ProposalBody({
  initiative,
  orgSlug,
  proposal: p,
}: {
  initiative: Pick<Initiative, 'key'>
  orgSlug: string
  proposal: InitiativeProposal
}) {
  return (
    <>
      <Decision proposal={p} />
      {p.may_decide ? (
        <Approval initiative={initiative} orgSlug={orgSlug} proposal={p} />
      ) : (
        <Actions orgSlug={orgSlug} proposal={p} />
      )}
    </>
  )
}

/** Accept or reject a proposal, and read again what that changes. */
export function useDecide(
  orgSlug: string,
  key: string,
  id: string,
  cleared: number[] = [],
) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: (accept: boolean) =>
      accept
        ? acceptInitiativeProposal(orgSlug, key, id, cleared)
        : rejectInitiativeProposal(orgSlug, key, id),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    // A reject changes the log and To do; an accept also makes tickets.
    onSettled: (_, __, accept) =>
      Promise.all(
        [
          queryKeys.initiatives(orgSlug, key, 'proposals'),
          // The PM tab has its own list of the proposals.
          queryKeys.initiatives(orgSlug, key, 'pm-proposals'),
          // To do has the proposals that wait on the user.
          queryKeys.tickets(orgSlug),
          ...(accept
            ? [
                queryKeys.initiatives(orgSlug, key),
                // A change or a close of a ticket.
                queryKeys.ticket(orgSlug),
              ]
            : []),
        ].map((queryKey) => queryClient.invalidateQueries({ queryKey })),
      ),
  })
}

/** One proposal, for a link to one that is not in a loaded list. */
export function useProposal(
  orgSlug: string,
  key: string,
  id: string,
  enabled: boolean,
) {
  return useQuery({
    enabled,
    queryFn: ({ signal }) => getInitiativeProposal(orgSlug, key, id, signal),
    queryKey: queryKeys.initiatives(orgSlug, key, 'proposals', 'one', id),
  })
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
          {kindLabel({ action: sent })}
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
      {reason && <Refusal reason={reason} />}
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
  const decide = useDecide(orgSlug, initiative.key, proposal.id, cleared)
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
        p.automatic && <span>Applied at once</span>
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

/** Why Imbi refused an action, or why it failed. A validation error of
 * the API starts with the name of a field: show it collapsed. */
function Refusal({ reason }: { reason: string }) {
  if (!/^[a-z_]+(\.[\w-]+)*: /.test(reason))
    return <p className="text-danger text-[13px]">{reason}</p>
  return (
    <div className="text-danger text-[13px]">
      <p>The PM sent fields that this action does not accept.</p>
      <details className="text-secondary">
        <summary className="cursor-pointer text-xs">Error from the API</summary>
        <code className="text-xs wrap-anywhere">{reason}</code>
      </details>
    </div>
  )
}

function text(v: unknown): string {
  if (v == null || v === '') return ''
  if (typeof v === 'string') return v
  if (Array.isArray(v)) return v.map(text).join(', ')
  return JSON.stringify(v)
}
