import { useLayoutEffect, useRef, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import { X } from 'lucide-react'

import { listInitiativeProposals, runPMAgent } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Textarea } from '@/components/ui/textarea'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { queryKeys } from '@/lib/queryKeys'
import type { Initiative, InitiativeProposal, PMMessage } from '@/types'

import { useInitiativeMutation } from './initiativeData'
import { isWaiting, pollInterval, usePMRuns } from './pmRuns'
import { ProposalBody, proposalTitle, useProposal } from './proposalParts'

type Item =
  | { at: string; message: PMMessage }
  | { at: string; proposal: InitiativeProposal }

/** The conversation with the PM agent of the initiative: the runs that
 * people ask for, its replies and reasoning, its errors, and its
 * proposals (ADR 0040). */
export function InitiativePM({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const runs = usePMRuns(orgSlug, initiative.key)
  // ponytail: the newest page of proposals; the Decisions tab has the rest.
  const proposals = useQuery({
    queryFn: ({ signal }) =>
      listInitiativeProposals(
        orgSlug,
        initiative.key,
        { order: 'newest' },
        signal,
      ),
    queryKey: queryKeys.initiatives(orgSlug, initiative.key, 'pm-proposals'),
    refetchInterval: pollInterval(runs.data),
  })
  const items: Item[] = [
    ...(runs.data ?? []).map((m) => ({
      at: m.created_at,
      message: m,
    })),
    ...(proposals.data?.proposals ?? []).map((p) => ({
      at: p.created_at,
      proposal: p,
    })),
  ].sort((a, b) => Date.parse(a.at) - Date.parse(b.at))
  const error = runs.error ?? proposals.error
  return (
    <div className="flex max-w-4xl flex-col gap-3">
      {error && (
        <ErrorBanner error={error} title="Failed to load the conversation" />
      )}
      {runs.data && !items.length && (
        <p className="text-tertiary text-sm">No messages.</p>
      )}
      <div aria-live="polite" className="flex flex-col gap-3" role="log">
        {items.map((item) =>
          'message' in item ? (
            <Message key={item.message.id} message={item.message} />
          ) : (
            <Card className="flex flex-col gap-3 p-4" key={item.proposal.id}>
              <span className="text-primary text-sm font-medium">
                {item.proposal.summary}
              </span>
              <ProposalBody
                initiative={initiative}
                orgSlug={orgSlug}
                proposal={item.proposal}
              />
            </Card>
          ),
        )}
      </div>
      {isWaiting(runs.data) && (
        <p className="text-tertiary text-sm" role="status">
          Waiting for the PM agent…
        </p>
      )}
      <Composer initiative={initiative} orgSlug={orgSlug} />
    </div>
  )
}

function Composer({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const canRun = useHasPermission('initiative:write', orgSlug)
  const canDirect = useHasPermission('initiative:process', orgSlug)
  const [draft, setDraft] = useState('')
  const edits = useRef(0)
  // The decision that "Discuss with PM" attached to the draft.
  const [params, patch] = useUrlPatch()
  const about = params.get('about')
  const latestAbout = useRef(about)
  useLayoutEffect(() => {
    latestAbout.current = about
  }, [about])
  const attaching = !!about && canDirect
  const proposal = useProposal(orgSlug, initiative.key, about ?? '', attaching)
  const attached = proposal.data
  // shortcut: the decision is text in the message; send its id when a run
  // takes one (the shared conversation).
  const typed = draft.trim()
  const prefix = attached
    ? `About the decision "${proposalTitle(attached).slice(0, 200)}" (${attached.id}):\n`
    : ''
  const message = (prefix + typed).trim()
  // Do not start a run without the decision that it is about.
  const waits = attaching && !attached
  const excess = message.length - 4000
  const run = useInitiativeMutation(orgSlug, () =>
    runPMAgent(orgSlug, initiative.key, message),
  )
  if (!canRun || initiative.status !== 'active') return null
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        // Keep the text that the person typed while the request ran.
        const sent = edits.current
        run.mutate(undefined, {
          onSuccess: () => {
            if (edits.current === sent) setDraft('')
            // Keep a decision that was attached while the request ran.
            if (prefix && latestAbout.current === about) patch({ about: null })
          },
        })
      }}
    >
      {attaching && (
        <div className="border-tertiary text-secondary flex items-center gap-2 self-start rounded-md border px-2 py-1 text-xs">
          <span role="status">
            {attached
              ? `About: ${proposalTitle(attached)}`
              : proposal.error
                ? 'The decision did not load. Remove it to send.'
                : 'Loading the decision…'}
          </span>
          <button
            aria-label="Remove the decision"
            onClick={() => patch({ about: null })}
            type="button"
          >
            <X className="size-3.5" />
          </button>
        </div>
      )}
      {canDirect && (
        <Textarea
          aria-label="Message to the PM agent"
          maxLength={4000 - prefix.length}
          onChange={(e) => {
            edits.current += 1
            setDraft(e.target.value)
          }}
          placeholder="Direction for this run (optional)"
          value={draft}
        />
      )}
      {excess > 0 && (
        <p className="text-danger text-xs" role="alert">
          With the decision, the message is {excess} characters too long.
        </p>
      )}
      <Button
        className="self-end"
        disabled={run.isPending || waits || excess > 0}
        type="submit"
      >
        {message ? 'Send' : 'Run PM agent'}
      </Button>
    </form>
  )
}

function Message({ message: m }: { message: PMMessage }) {
  if (m.kind === 'error')
    return (
      <Card className="border-danger flex flex-col gap-1 p-4">
        <span className="text-danger text-xs">
          Error <RelativeTime value={m.created_at} />
        </span>
        <p className="text-primary text-sm wrap-break-word whitespace-pre-wrap">
          {m.body}
        </p>
      </Card>
    )
  return (
    <Card className="flex flex-col gap-1 p-4">
      <span className="text-tertiary text-xs">
        {m.kind === 'pm' ? 'PM agent' : m.author}{' '}
        <RelativeTime value={m.created_at} />
      </span>
      <p className="text-primary text-sm wrap-break-word whitespace-pre-wrap">
        {m.body || 'Ran the PM agent.'}
      </p>
      {m.reasoning && (
        <details className="text-secondary text-sm">
          <summary className="cursor-pointer text-xs">Reasoning</summary>
          <p className="mt-1 wrap-break-word whitespace-pre-wrap">
            {m.reasoning}
          </p>
        </details>
      )}
    </Card>
  )
}
