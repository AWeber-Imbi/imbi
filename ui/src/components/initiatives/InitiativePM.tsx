import {
  memo,
  useCallback,
  useEffect,
  useLayoutEffect,
  useRef,
  useState,
} from 'react'

import { Link } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Bot, Search, X } from 'lucide-react'
import { toast } from 'sonner'

import { postInitiativeMessage, runPMAgent } from '@/api/endpoints'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { Input } from '@/components/ui/input'
import { Marker, MarkerContent } from '@/components/ui/marker'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import { Textarea } from '@/components/ui/textarea'
import { useHasPermission } from '@/hooks/useHasPermission'
import { usePresence } from '@/hooks/useRealtime'
import { useUrlPatch } from '@/hooks/useUrlPatch'
import { useUrlSearchQuery } from '@/hooks/useUrlSearchQuery'
import { useUserDisplayNames } from '@/hooks/useUserDisplayNames'
import { extractApiErrorDetail } from '@/lib/apiError'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { cn } from '@/lib/utils'
import { useAuthStore } from '@/stores/authStore'
import type { Initiative, InitiativeProposal } from '@/types'

import { initiativePath, useInitiativeMutation } from './initiativeData'
import { type ThreadItem, useMessages, useThread } from './pmRuns'
import {
  kindLabel,
  OUTCOME,
  outcomeLabel,
  proposalTitle,
  ticketOf,
  useDecide,
  useProposal,
} from './proposalParts'

/** How long after the last key a person shows as typing. */
const TYPING_MS = 4_000

type Name = (email: string) => string

/** The conversation of the initiative that all its readers see: people,
 * the runs they ask of the PM agent, its replies, its errors, and the
 * proposals that wait or that a person asked for or decided (ADR 0040). */
export function InitiativePM({
  initiative,
  orgSlug,
}: {
  initiative: Initiative
  orgSlug: string
}) {
  const { displayNames } = useUserDisplayNames()
  const name: Name = useCallback(
    (email) => displayNames.get(email) ?? email,
    [displayNames],
  )
  const [typing, setTyping] = useState(false)
  const others = usePresence(
    `initiative:${orgSlug}:${initiative.key.toUpperCase()}`,
    { typing },
  )
  const { debouncedQuery, inputQuery, setInputQuery } = useUrlSearchQuery()
  const search = inputQuery.trim()
  const [searching, setSearching] = useState(!!search)
  const writers = others.filter((m) => m.state.typing).map((m) => name(m.user))
  return (
    <div className="flex h-[calc(100vh-17rem)] min-h-96 max-w-4xl flex-col gap-3">
      <div className="text-secondary flex items-center gap-3 text-sm">
        {others.length > 0 && (
          <span>
            Here with you: {others.map((m) => name(m.user)).join(', ')}
          </span>
        )}
        {!searching ? (
          <Button
            className="ml-auto"
            onClick={() => setSearching(true)}
            size="sm"
            type="button"
            variant="outline"
          >
            <Search className="size-4" />
            Search messages
          </Button>
        ) : (
          <div className="ml-auto flex items-center gap-2">
            <Input
              aria-label="Search messages"
              autoFocus
              className="w-64"
              maxLength={200}
              onChange={(e) => setInputQuery(e.target.value)}
              value={inputQuery}
            />
            <Button
              aria-label="Close the search"
              onClick={() => {
                setSearching(false)
                setInputQuery('')
              }}
              size="sm"
              type="button"
              variant="ghost"
            >
              <X className="size-4" />
            </Button>
          </div>
        )}
      </div>
      {search ? (
        <Matches
          initiative={initiative}
          name={name}
          orgSlug={orgSlug}
          q={debouncedQuery.trim()}
        />
      ) : (
        <Thread initiative={initiative} name={name} orgSlug={orgSlug} />
      )}
      <p
        aria-live="polite"
        className="text-tertiary min-h-5 text-right text-xs"
      >
        {writers.length > 0 &&
          plural(writers.length, {
            one: `${writers.join(', ')} is typing`,
            other: `${writers.join(', ')} are typing`,
          })}
      </p>
      <Composer
        initiative={initiative}
        onTyping={setTyping}
        orgSlug={orgSlug}
      />
    </div>
  )
}

function Composer({
  initiative,
  onTyping,
  orgSlug,
}: {
  initiative: Initiative
  onTyping: (typing: boolean) => void
  orgSlug: string
}) {
  const write = useHasPermission('initiative:write', orgSlug)
  const direct = useHasPermission('initiative:process', orgSlug)
  const canRun = write && initiative.status === 'active'
  const canAsk = canRun && direct
  const [choice, setChoice] = useState<'pm' | 'team'>('pm')
  const toPm = canAsk && choice === 'pm'
  const runOnly = canRun && !canAsk
  const [draft, setDraft] = useState('')
  const edits = useRef(0)
  const stopTyping = useRef(0)
  useEffect(() => () => window.clearTimeout(stopTyping.current), [])
  // The decision that "Discuss with PM" attached to the draft.
  const [params, patch] = useUrlPatch()
  const about = params.get('about')
  const latestAbout = useRef(about)
  useLayoutEffect(() => {
    latestAbout.current = about
  }, [about])
  const attaching = !!about && toPm
  const proposal = useProposal(orgSlug, initiative.key, about ?? '', attaching)
  const attached = proposal.data
  // shortcut: the decision is text in the message; send its id when a run
  // takes one.
  const prefix =
    attaching && attached
      ? `About the decision "${proposalTitle(attached).slice(0, 200)}" (${attached.id}):\n`
      : ''
  const message = (prefix + draft.trim()).trim()
  // Do not start a run without the decision that it is about.
  const waits = attaching && !attached
  const excess = message.length - 4000
  const run = useInitiativeMutation(orgSlug, (text: string) =>
    runPMAgent(orgSlug, initiative.key, text),
  )
  const queryClient = useQueryClient()
  const post = useMutation({
    mutationFn: (text: string) =>
      postInitiativeMessage(orgSlug, initiative.key, text),
    onError: (error) => toast.error(extractApiErrorDetail(error)),
    onSettled: () =>
      queryClient.invalidateQueries({
        queryKey: queryKeys.initiatives(orgSlug, initiative.key, 'pm-runs'),
      }),
  })
  const busy = run.isPending || post.isPending
  const blocked = busy || (toPm ? waits || excess > 0 : !message)
  const send = () => {
    if (blocked) return
    // Keep the text that the person typed while the request ran.
    const sent = edits.current
    window.clearTimeout(stopTyping.current)
    onTyping(false)
    ;(toPm ? run : post).mutate(message, {
      onSuccess: () => {
        if (edits.current === sent) setDraft('')
        // Keep a decision that was attached while the request ran.
        if (prefix && latestAbout.current === about) patch({ about: null })
      },
    })
  }
  return (
    <form
      className="flex flex-col gap-2"
      onSubmit={(e) => {
        e.preventDefault()
        send()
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
      <Textarea
        aria-label="Message"
        maxLength={4000 - prefix.length}
        onChange={(e) => {
          edits.current += 1
          setDraft(e.target.value)
          window.clearTimeout(stopTyping.current)
          onTyping(!!e.target.value)
          stopTyping.current = window.setTimeout(
            () => onTyping(false),
            TYPING_MS,
          )
        }}
        onKeyDown={(e) => {
          if (e.key !== 'Enter' || e.shiftKey || e.nativeEvent.isComposing)
            return
          e.preventDefault()
          // Enter with no text does not start a run.
          if (draft.trim()) send()
        }}
        placeholder={
          toPm
            ? 'Ask for status, or tell the PM what to do'
            : 'Write to the people here. The PM will not answer.'
        }
        value={draft}
      />
      {excess > 0 && (
        <p className="text-danger text-xs" role="alert">
          The message is {excess} characters too long.
        </p>
      )}
      <div className="flex items-center gap-2">
        <SegmentedControl
          ariaLabel="Who should answer"
          onValueChange={(to) => setChoice(to as 'pm' | 'team')}
          value={toPm ? 'pm' : 'team'}
        >
          {canAsk && (
            <SegmentedControlItem value="pm">Ask the PM</SegmentedControlItem>
          )}
          <SegmentedControlItem value="team">People only</SegmentedControlItem>
        </SegmentedControl>
        {runOnly && (
          <Button
            className="ml-auto"
            disabled={busy}
            onClick={() => run.mutate('')}
            type="button"
            variant="outline"
          >
            Run PM agent
          </Button>
        )}
        <Button
          className={runOnly ? undefined : 'ml-auto'}
          disabled={blocked}
          type="submit"
        >
          {toPm && !message ? 'Run PM agent' : 'Send'}
        </Button>
      </div>
    </form>
  )
}

/** A proposal in one line. View has each action, and clears some. */
function DecisionRow({
  initiative,
  orgSlug,
  proposal: p,
}: {
  initiative: Initiative
  orgSlug: string
  proposal: InitiativeProposal
}) {
  const decide = useDecide(orgSlug, initiative.key, p.id)
  return (
    <div className="border-tertiary bg-primary flex flex-wrap items-center gap-3 rounded-lg border px-3 py-2">
      <StatusBadge status={OUTCOME[p.outcome].kind}>
        {outcomeLabel(p.outcome, p.may_decide)}
      </StatusBadge>
      <span className="min-w-48 flex-1 text-sm">
        <span className="text-primary block font-medium">
          {proposalTitle(p)}
        </span>
        {/* The title is text of the model: name what Accept applies. */}
        <span className="text-secondary block text-xs">
          {p.actions
            .map((a) => [kindLabel(a), ticketOf(a)].filter(Boolean).join(' '))
            .join(' · ')}
        </span>
      </span>
      {p.may_decide && (
        <>
          <Button
            disabled={decide.isPending}
            onClick={() => decide.mutate(true)}
            size="sm"
            type="button"
          >
            {plural(p.actions.length, { one: 'Accept', other: 'Accept all' })}
          </Button>
          <Button
            disabled={decide.isPending}
            onClick={() => decide.mutate(false)}
            size="sm"
            type="button"
            variant="outline"
          >
            Reject
          </Button>
        </>
      )}
      <Link
        className="text-action text-sm hover:underline"
        to={initiativePath(initiative.key, 'decisions', p.id)}
      >
        View
      </Link>
    </div>
  )
}

function Entry({
  initiative,
  item: { at, message: m, proposal },
  name,
  orgSlug,
}: {
  initiative: Initiative
  item: ThreadItem
  name: Name
  orgSlug: string
}) {
  const pm = !m || m.kind === 'pm'
  const error = m?.kind === 'error'
  const body = m ? m.body || 'Ran the PM agent.' : (proposal?.summary ?? '')
  return (
    <article className="flex flex-col gap-1.5">
      <div className="flex items-baseline gap-2 text-sm">
        <strong
          className={cn(
            'flex items-center gap-1.5 font-semibold',
            error ? 'text-danger' : 'text-primary',
          )}
        >
          {(pm || error) && <Bot className="size-4 self-center" />}
          {error ? 'PM error' : pm ? 'PM' : name(m.author)}
        </strong>
        <span className="text-tertiary text-xs">
          <RelativeTime value={at} />
          {m?.kind === 'team' && ', to people only'}
        </span>
      </div>
      {pm ? (
        <div className="document-markdown text-primary text-sm">
          <RichMarkdown deferImages>{body}</RichMarkdown>
        </div>
      ) : (
        <p
          className={cn(
            'text-sm wrap-break-word whitespace-pre-wrap',
            error ? 'text-danger' : 'text-primary',
          )}
        >
          {body}
        </p>
      )}
      {proposal && (
        <DecisionRow
          initiative={initiative}
          orgSlug={orgSlug}
          proposal={proposal}
        />
      )}
      {m?.reasoning && (
        <details className="text-secondary text-sm">
          <summary className="cursor-pointer text-xs">Why</summary>
          <p className="mt-1 wrap-break-word whitespace-pre-wrap">
            {m.reasoning}
          </p>
        </details>
      )}
    </article>
  )
}

/** The messages that have the searched text. */
function Matches({
  initiative,
  name,
  orgSlug,
  q,
}: {
  initiative: Initiative
  name: Name
  orgSlug: string
  q: string
}) {
  const found = useMessages(orgSlug, initiative.key, q)
  // Each page is oldest first: the oldest page goes first.
  const messages = [...(found.data?.pages ?? [])]
    .reverse()
    .flatMap((p) => p.messages)
  return (
    <div
      aria-label="Search results"
      className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto pr-2"
      role="region"
    >
      {found.error && (
        <ErrorBanner error={found.error} title="Failed to search" />
      )}
      {found.hasNextPage && (
        <Button
          className="self-center"
          disabled={found.isFetchingNextPage}
          onClick={() => void found.fetchNextPage()}
          size="sm"
          type="button"
          variant="ghost"
        >
          Load older matches
        </Button>
      )}
      {found.data && !messages.length && (
        <p className="text-tertiary text-sm">No matching messages.</p>
      )}
      {messages.map((message) => (
        <Entry
          initiative={initiative}
          item={{ at: message.created_at, id: message.id, message }}
          key={message.id}
          name={name}
          orgSlug={orgSlug}
        />
      ))}
    </div>
  )
}

const Thread = memo(function Thread({
  initiative,
  name,
  orgSlug,
}: {
  initiative: Initiative
  name: Name
  orgSlug: string
}) {
  const thread = useThread(orgSlug, initiative.key)
  const me = useAuthStore((s) => s.getUsername())
  const { items } = thread
  const seen = useSeen(orgSlug, initiative.key, items[items.length - 1]?.at)
  const unseen = seen
    ? items.find(
        (i) => Date.parse(i.at) > Date.parse(seen) && i.message?.author !== me,
      )?.id
    : undefined
  const box = useRef<HTMLDivElement>(null)
  // Where the reader is, as the distance from the end.
  const place = useRef({ atEnd: true, first: '', fromEnd: 0 })
  useLayoutEffect(() => {
    const el = box.current
    if (!el) return
    const first = items[0]?.id ?? ''
    const { atEnd, fromEnd } = place.current
    if (atEnd) el.scrollTop = el.scrollHeight
    // Older items came in above: do not move what the person reads.
    else if (first !== place.current.first)
      el.scrollTop = el.scrollHeight - fromEnd
    // A message below changes the distance, with no scroll event.
    if (!atEnd) place.current.fromEnd = el.scrollHeight - el.scrollTop
    place.current.first = first
  })
  return (
    <div
      aria-label="Conversation"
      className="flex min-h-0 flex-1 flex-col gap-4 overflow-auto pr-2"
      onScroll={(e) => {
        const el = e.currentTarget
        const fromEnd = el.scrollHeight - el.scrollTop
        place.current.fromEnd = fromEnd
        place.current.atEnd = fromEnd - el.clientHeight < 40
        if (el.scrollTop < 80 && thread.hasOlder && !thread.isLoadingOlder)
          thread.loadOlder()
      }}
      ref={box}
      role="log"
      tabIndex={0}
    >
      {thread.error && (
        <ErrorBanner
          error={thread.error}
          title="Failed to load the conversation"
        />
      )}
      {thread.hasOlder && (
        <Button
          className="self-center"
          disabled={thread.isLoadingOlder}
          onClick={thread.loadOlder}
          size="sm"
          type="button"
          variant="ghost"
        >
          Load older messages
        </Button>
      )}
      {thread.isLoaded && !items.length && (
        <p className="text-tertiary text-sm">No messages.</p>
      )}
      {items.map((item) => (
        <div className="flex flex-col gap-4" key={item.id}>
          {item.id === unseen && (
            <Marker variant="separator">
              <MarkerContent>New since you were last here</MarkerContent>
            </Marker>
          )}
          <Entry
            initiative={initiative}
            item={item}
            name={name}
            orgSlug={orgSlug}
          />
        </div>
      ))}
      {thread.waiting && (
        <p className="text-tertiary text-sm" role="status">
          PM: Working on it…
        </p>
      )}
    </div>
  )
})

/** The time of the newest item that this browser showed before now.
 * shortcut: for each browser; store it in the API when people use two. */
function useSeen(orgSlug: string, key: string, newest?: string) {
  const store = `imbi:pm-seen:${orgSlug}:${key}`
  const [seen] = useState(() => storage.getItem(store))
  useEffect(() => {
    if (newest) storage.setItem(store, newest)
  }, [store, newest])
  return seen
}
