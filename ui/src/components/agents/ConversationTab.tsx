import {
  type ReactNode,
  useCallback,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { useLocation, useNavigate } from 'react-router-dom'

import {
  ArrowDown,
  Bot,
  Brain,
  ChartGantt,
  ChevronRight,
  FilePen,
  FileText,
  FoldHorizontal,
  GitFork,
  List,
  ListCollapse,
  ListTodo,
  ListTree,
  MessageSquare,
  Plug,
  Search,
  SquareTerminal,
  TriangleAlert,
  UnfoldHorizontal,
} from 'lucide-react'

import { Button } from '@/components/ui/button'
import { Marker, MarkerContent, MarkerIcon } from '@/components/ui/marker'
import { Message, MessageContent, MessageHeader } from '@/components/ui/message'
import {
  Trace,
  TraceCollapsible,
  TraceCollapsibleContent,
  TraceCollapsibleTrigger,
  TraceDescription,
  TraceIcon,
  TraceLine,
  TraceTitle,
} from '@/components/ui/trace'
import { UserIdentity } from '@/components/ui/user-identity'
import { markdownText } from '@/lib/markdown-text'
import { plural } from '@/lib/plural'
import { cn } from '@/lib/utils'
import type { Ticket, TicketEvent } from '@/types'

import { ActivityEmpty, NoMatches } from './ActivityEmpty'
import {
  conversationMarkdown,
  resolution,
  taskAsk,
  turnFooter,
} from './conversationMarkdown'
import {
  canCollapseTurn,
  type ConversationMode,
  type ConversationWidth,
  groupErrors,
  groupOpenByDefault,
  groupSummary,
  turnOpenByDefault,
  turnTitle,
  useConversationMode,
  useConversationWidth,
  useFoldState,
} from './conversationMode'
import {
  entryKey,
  hashSeqOf,
  type ProcessGroup,
  revealSeqOf,
  type Turn,
  turnForSeq,
  turns,
} from './conversationTurns'
import { FindStub } from './FindStub'
import {
  isSubagent,
  spanOf,
  type SubagentRun,
  subagentRun,
  type SubagentUsage,
  subagentUsage,
  sumUsage,
  totalTokens,
  workSlots,
} from './subagentRuns'
import { Prose, Todos, ToolReadable } from './taskEntryViews'
import {
  agentVersions,
  formatCost,
  formatElapsed,
  formatTokens,
  isFailed,
  type TaskRequestView,
  TRIGGERS,
} from './taskEvents'
import {
  matches,
  ToolbarSearch,
  useSearchHighlight,
  useTaskSearch,
} from './taskSearch'
import { RequestCard } from './TaskTabs'
import { noteOf, systemText, useActorName } from './taskText'
import { isDenied, isError, timeline, type TimelineEntry } from './taskTimeline'
import {
  TaskCopyMenu,
  TaskToolbar,
  ToolbarChoice,
  type ToolbarOption,
} from './TaskToolbar'
import {
  type Family,
  familyOf,
  isRecord,
  label,
  toolLabel,
  toolSummary,
} from './toolCalls'
import { readableText } from './toolText'
import { scrollToFound, useVirtualRows } from './virtualRows'

interface Ctx {
  agentVersion: (e: TicketEvent) => null | number
  isOpen: (id: string, byDefault: boolean) => boolean
  isWhole: (id: string) => boolean
  mode: ConversationMode
  /** The name of a person or agent, by email or id. */
  nameOf: (id: null | string | undefined) => string
  onInspect?: (seq: number) => void
  orgSlug: string
  requests: TaskRequestView[]
  setOpen: (id: string, open: boolean) => void
  showWhole: (id: string) => void
  subagents: ReadonlyMap<string, SubagentUsage>
  task: Ticket
}

const FAMILY_ICON: Record<Family, ReactNode> = {
  agent: <Bot />,
  edit: <FilePen />,
  mcp: <Plug />,
  read: <FileText />,
  search: <Search />,
  shell: <SquareTerminal />,
}

const ASK_PREVIEW = 600

const FLASH_MS = 1600

const TURN_GAP = 24

/** How close to the end still counts as at the end, in pixels. */
const END_SLACK = 8

type RevealTarget = NonNullable<ReturnType<typeof turnForSeq>>

/** While a search holds every row open, a fold click is not kept. */
function ignoreFold() {}

const MODES: ToolbarOption<ConversationMode>[] = [
  {
    hint: 'Compact: replies, with the work folded',
    icon: ListCollapse,
    label: 'Compact',
    value: 'compact',
  },
  {
    hint: 'Standard: replies and work summaries',
    icon: List,
    label: 'Standard',
    value: 'standard',
  },
  {
    hint: 'Verbose: every work group open',
    icon: ListTree,
    label: 'Verbose',
    value: 'verbose',
  },
]

const WIDTHS: ToolbarOption<ConversationWidth>[] = [
  {
    hint: 'Narrow: a readable column',
    icon: FoldHorizontal,
    label: 'Narrow',
    value: 'narrow',
  },
  {
    hint: 'Wide: the full pane',
    icon: UnfoldHorizontal,
    label: 'Wide',
    value: 'wide',
  },
]

/**
 * The task as a transcript: one turn per exchange, its work folded under
 * a "Worked for" line, and the agent's replies always in view.
 */
export function ConversationTab({
  events,
  footer,
  onInspect,
  orgSlug,
  requests,
  task,
}: {
  events: Parameters<typeof timeline>[0]
  footer?: ReactNode
  /** Opens the trajectory on the record that holds this event. */
  onInspect?: (seq: number) => void
  orgSlug: string
  requests: TaskRequestView[]
  task: Ticket
}) {
  const [mode, setMode] = useConversationMode()
  const [width, setWidth] = useConversationWidth()
  const [isOpen, setOpen] = useFoldState()
  const list = useMemo(
    () =>
      turns(timeline(events), {
        failed: isFailed(task),
        live: task.status === 'running',
      }),
    [events, task],
  )
  const [query, setQuery] = useTaskSearch()
  const root = useRef<HTMLDivElement>(null)
  useSearchHighlight(root, query)
  const searching = query.trim() !== ''
  const shown = useMemo(
    () => (searching ? list.filter((t) => matches(turnText(t), query)) : list),
    [list, query, searching],
  )
  const askMatches =
    searching && matches((task.description || task.title || '').trim(), query)
  const showAsk = !searching || askMatches || shown.length > 0
  const follow = useRef(true)
  const [whole, setWhole] = useState<ReadonlySet<string>>(() => new Set())
  const subagents = useMemo(() => subagentUsage(events), [events])
  const agentVersion = useMemo(
    () => agentVersions(events, task),
    [events, task],
  )
  const nameOf = useActorName(orgSlug)
  const ctx: Ctx = useMemo(
    () => ({
      agentVersion,
      isOpen: searching ? () => true : isOpen,
      isWhole: (id: string) => whole.has(id),
      mode: searching ? 'verbose' : mode,
      nameOf,
      onInspect,
      orgSlug,
      requests,
      setOpen: searching
        ? ignoreFold
        : (id: string, open: boolean) => {
            follow.current = false
            setOpen(id, open)
          },
      showWhole: (id: string) => {
        follow.current = false
        setWhole((prev) => new Set(prev).add(id))
      },
      subagents,
      task,
    }),
    [
      agentVersion,
      isOpen,
      mode,
      nameOf,
      onInspect,
      orgSlug,
      requests,
      searching,
      setOpen,
      subagents,
      task,
      whole,
    ],
  )
  const [flash, setFlash] = useState<null | { id: string }>(null)
  const [revealed, setRevealed] = useState<null | { id: string }>(null)
  useEffect(() => {
    if (!flash) return
    const done = window.setTimeout(() => setFlash(null), FLASH_MS)
    return () => window.clearTimeout(done)
  }, [flash])
  const reveal = (target: RevealTarget) => {
    if (searching && !shown.includes(target.turn)) setQuery('')
    if (canCollapseTurn(target.turn)) setOpen(target.turn.id, true)
    if (target.group) setOpen(target.group, true)
    for (const key of target.calls) setOpen(key, true)
    setFlash({ id: target.turn.id })
    setRevealed({ id: target.turn.id })
  }

  const ask = showAsk && !!taskAsk(task, list[0])
  const [askAll, setAskAll] = useState(false)
  const rows = useMemo(
    () => [...(ask ? ['ask'] : []), ...shown.map((turn) => turn.id)],
    [ask, shown],
  )
  const asking = useMemo(() => {
    const open = new Set(
      requests.flatMap((r) => (r.status === 'open' ? [r.id] : [])),
    )
    if (!open.size) return []
    const offset = ask ? 1 : 0
    return shown.flatMap((turn, i) =>
      holdsRequest(turn, open) ? [i + offset] : [],
    )
  }, [ask, requests, shown])
  const scroller = useRef<HTMLDivElement>(null)
  const pinned = useRef(true)
  const seen = useRef(events.length)
  const lastTop = useRef(0)
  const dock = useRef<HTMLDivElement>(null)
  const docked = footer !== undefined
  useLayoutEffect(() => {
    const el = dock.current
    const host = root.current
    if (!docked || !el || !host || typeof ResizeObserver === 'undefined') {
      return
    }
    const fit = () => {
      host.style.setProperty('--dock-h', `${el.offsetHeight}px`)
      const box = scroller.current
      if (box && pinned.current && follow.current) {
        box.scrollTop = box.scrollHeight
      }
    }
    fit()
    const observer = new ResizeObserver(fit)
    observer.observe(el)
    return () => {
      observer.disconnect()
      host.style.removeProperty('--dock-h')
    }
  }, [docked])
  const [atEnd, setAtEnd] = useState(true)
  const [focusKey, setFocusKey] = useState<null | string>(null)
  const focusRow = focusKey === null ? -1 : rows.indexOf(focusKey)
  const flashRow = flash ? rows.indexOf(flash.id) : -1
  const virtualizer = useVirtualRows({
    count: rows.length,
    estimateSize: (i) => (rows[i] === 'ask' ? 120 : 240),
    gap: TURN_GAP,
    getItemKey: useCallback((i: number) => rows[i], [rows]),
    keep: [flashRow, focusRow, ...asking],
    overscan: 4,
    paddingEnd: 20,
    paddingStart: 20,
    scroller,
  })
  const total = virtualizer.getTotalSize()
  const findTexts = useMemo(
    () =>
      new Map<string, string>([
        [
          'ask',
          ask
            ? markdownText(
                askShown(taskAsk(task, list[0]) ?? '', askAll, askMatches),
              )
            : '',
        ],
        ...shown.map((turn): [string, string] => [
          turn.id,
          turnFindText(turn, ctx, query),
        ]),
      ]),
    [ask, askAll, askMatches, ctx, list, query, shown, task],
  )
  const onFound = useCallback(
    (index: number) => {
      pinned.current = false
      scrollToFound(virtualizer, index, 'start')
    },
    [virtualizer],
  )
  const drawn = new Set(virtualizer.getVirtualItems().map((item) => item.index))
  const unrendered = rows.flatMap((_, i) => (drawn.has(i) ? [] : [i]))

  useLayoutEffect(() => {
    const el = scroller.current
    if (seen.current !== events.length) follow.current = true
    seen.current = events.length
    if (!el) return
    if (pinned.current && follow.current) el.scrollTop = el.scrollHeight
    setAtEnd(atBottom(el))
  }, [events.length, rows.length, total])

  const scrolled = useRef<typeof revealed>(null)
  useEffect(() => {
    if (!revealed || scrolled.current === revealed) return
    const index = rows.indexOf(revealed.id)
    if (index < 0) return
    scrolled.current = revealed
    pinned.current = false
    virtualizer.scrollToIndex(index, { align: 'start' })
  }, [revealed, rows, virtualizer])

  const toLatest = () => {
    const el = scroller.current
    if (!el) return
    pinned.current = true
    follow.current = true
    el.scrollTop = el.scrollHeight
  }

  return (
    <>
      <RevealTurn list={list} onReveal={reveal} />
      <div className="relative flex min-h-0 flex-1 flex-col" ref={root}>
        <TaskToolbar label="Conversation">
          <ToolbarChoice
            label="Detail"
            onChange={setMode}
            options={MODES}
            value={mode}
          />
          <ToolbarChoice
            label="Width"
            onChange={setWidth}
            options={WIDTHS}
            value={width}
          />
          <div className="ml-auto flex min-w-40 flex-1 items-center justify-end gap-2">
            <ToolbarSearch
              label="Search conversation"
              onChange={setQuery}
              value={query}
            />
            <TaskCopyMenu events={events} task={task} />
          </div>
        </TaskToolbar>
        {!showAsk ? (
          <NoMatches onClear={() => setQuery('')} query={query} />
        ) : (
          <div className="relative flex min-h-0 flex-1 flex-col overflow-hidden">
            <div
              aria-label="Conversation"
              className="scroll-fade scroll-fade-b-[0px] supports-[animation-timeline:scroll()]:scroll-fade-b-[20rem] size-full min-h-0 min-w-0 scrollbar-thin scrollbar-gutter-stable overflow-y-auto overscroll-contain contain-content"
              onFocus={(e) => {
                const index = (e.target as HTMLElement).closest<HTMLElement>(
                  '[data-index]',
                )?.dataset.index
                if (index !== undefined) setFocusKey(rows[Number(index)])
              }}
              onScroll={(e) => {
                const el = e.currentTarget
                const end = atBottom(el)
                if (end) pinned.current = true
                else if (el.scrollTop < lastTop.current) pinned.current = false
                lastTop.current = el.scrollTop
                setAtEnd(end)
              }}
              ref={scroller}
              role="region"
            >
              <div
                className={cn(
                  'flex min-h-full w-full flex-col px-10 pb-(--dock-h)',
                  width === 'narrow' && 'mx-auto max-w-3xl',
                )}
              >
                <div className="relative w-full" style={{ height: total }}>
                  {virtualizer.getVirtualItems().map((item) => {
                    const id = rows[item.index]
                    const turn = shown.find((t) => t.id === id)
                    return (
                      <div
                        className="absolute inset-x-0 top-0 flow-root"
                        data-index={item.index}
                        key={item.key}
                        ref={virtualizer.measureElement}
                        style={{ transform: `translateY(${item.start}px)` }}
                      >
                        {turn ? (
                          <TurnView
                            ctx={ctx}
                            flash={flash?.id === turn.id}
                            turn={turn}
                          />
                        ) : (
                          <TaskAsk
                            all={askAll}
                            ctx={ctx}
                            first={list[0]}
                            onAll={(all) => {
                              follow.current = false
                              setAskAll(all)
                            }}
                            reveal={askMatches}
                          />
                        )}
                      </div>
                    )
                  })}
                  {unrendered.map((i) => (
                    <FindStub
                      index={i}
                      key={rows[i]}
                      onFound={onFound}
                      style={{
                        insetInline: 0,
                        position: 'absolute',
                        top: virtualizer.measurementsCache[i]?.start ?? 0,
                      }}
                      text={findTexts.get(rows[i]) ?? ''}
                    />
                  ))}
                </div>
                {shown.length === 0 && !searching && (
                  <ActivityEmpty
                    icon={<MessageSquare />}
                    title="No activity yet"
                  >
                    No conversation yet.
                  </ActivityEmpty>
                )}
              </div>
            </div>
            <Button
              className="border-border bg-background text-foreground hover:bg-muted absolute bottom-[calc(var(--dock-h)+1rem)] left-1/2 -translate-x-1/2 transition-[translate,scale,opacity] duration-200 data-[active=false]:pointer-events-none data-[active=false]:translate-y-full data-[active=false]:scale-95 data-[active=false]:opacity-0 data-[active=true]:translate-y-0 data-[active=true]:scale-100 data-[active=true]:opacity-100"
              data-active={!atEnd}
              onClick={toLatest}
              size="icon-sm"
              tabIndex={atEnd ? -1 : undefined}
              variant="secondary"
            >
              <ArrowDown />
              <span className="sr-only">Scroll to end</span>
            </Button>
          </div>
        )}
        {docked && (
          <div
            className="pointer-events-none absolute inset-x-0 bottom-0 z-20"
            ref={dock}
          >
            {footer}
          </div>
        )}
      </div>
    </>
  )
}

/** The part of the ask its message shows: a preview, unless shown in full. */
function askShown(body: string, all: boolean, reveal: boolean): string {
  return body.length > ASK_PREVIEW && !reveal && !all
    ? `${body.slice(0, ASK_PREVIEW)}…`
    : body
}

/** The pane is scrolled to within END_SLACK of its end. */
function atBottom(el: HTMLElement): boolean {
  return el.scrollHeight - el.clientHeight - el.scrollTop <= END_SLACK
}

function CallRow({ ctx, entry }: { ctx: Ctx; entry: TimelineEntry }) {
  const e = entry.event
  const p = e?.payload ?? {}
  const tool = e ? String(p.tool ?? 'tool') : 'Task'
  const family = familyOf(tool)
  const argsText = typeof p.arguments === 'string' ? p.arguments : null
  const args = isRecord(p.arguments) ? p.arguments : {}
  const ms = typeof p.duration_ms === 'number' ? p.duration_ms : null
  const running = ctx.task.status === 'running'
  const summary = callSummary(entry, ctx)
  const status = isError(entry)
    ? 'error'
    : !e && running
      ? 'running'
      : undefined
  const key = entryKey(entry)
  const steps = entry.children.filter(
    (child) => child.event?.type !== 'usage.reported',
  ).length
  const agent =
    typeof args.subagent_type === 'string' && args.subagent_type
      ? `${args.subagent_type} subagent`
      : 'Subagent'
  return (
    <TraceCollapsible
      onOpenChange={(open) => ctx.setOpen(key, open)}
      open={ctx.isOpen(key, false)}
    >
      <TraceCollapsibleTrigger>
        <TraceLine status={status}>
          <TraceIcon>{FAMILY_ICON[family]}</TraceIcon>
          <TraceTitle>
            <span className="font-medium">{toolLabel(tool)}</span>{' '}
            <span className="font-mono text-xs">{summary}</span>
          </TraceTitle>
          {isDenied(p) && <TraceDescription>denied by policy</TraceDescription>}
          {ms != null && (
            <TraceDescription>
              {ms < 1000 ? `${ms}ms` : formatElapsed(ms)}
            </TraceDescription>
          )}
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent className="flex flex-col gap-2">
        {e && (
          <ToolReadable
            args={args}
            argsText={argsText}
            error={p.is_error === true}
            family={family}
            isWhole={(part) => ctx.isWhole(`${key}:${part}`)}
            onWhole={(part) => ctx.showWhole(`${key}:${part}`)}
            result={p.result == null ? '' : label(p.result)}
          />
        )}
        {e && ctx.onInspect && (
          <OpenInTrajectory
            label={`Open ${toolLabel(tool)} in the trajectory`}
            onOpen={() => ctx.onInspect?.(e.seq)}
          />
        )}
        {entry.children.length > 0 && (
          <div className="border-accent/40 flex flex-col gap-2 border-l-2 pl-3">
            <Marker className="text-accent text-xs">
              <MarkerIcon>
                <Bot />
              </MarkerIcon>
              <MarkerContent>
                {`${agent} · ${plural(steps, { one: '# step', other: '# steps' })}`}
              </MarkerContent>
            </Marker>
            <Trace>
              {entry.children.map((child) => (
                <WorkRow ctx={ctx} entry={child} key={entryKey(child)} />
              ))}
            </Trace>
          </div>
        )}
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

/** What a call's row shows after the tool's name. */
function callSummary(entry: TimelineEntry, ctx: Ctx): string {
  const e = entry.event
  if (!e)
    return ctx.task.status === 'running'
      ? 'Running…'
      : ctx.task.status === 'closed'
        ? 'Did not finish'
        : 'Not finished yet'
  const { arguments: args, tool } = e.payload
  return typeof args === 'string'
    ? args.slice(0, 200)
    : toolSummary(String(tool ?? 'tool'), isRecord(args) ? args : {})
}

function GroupView({
  ctx,
  group,
  turn,
}: {
  ctx: Ctx
  group: ProcessGroup
  turn: Turn
}) {
  const failed = groupErrors(group) > 0
  return (
    <Trace>
      <TraceCollapsible
        onOpenChange={(open) => ctx.setOpen(group.id, open)}
        open={ctx.isOpen(group.id, groupOpenByDefault(group, turn, ctx.mode))}
      >
        <TraceCollapsibleTrigger>
          <TraceLine status={failed ? 'error' : undefined}>
            <TraceTitle>{groupSummary(group)}</TraceTitle>
          </TraceLine>
        </TraceCollapsibleTrigger>
        <TraceCollapsibleContent>
          <Trace>
            {workSlots(
              group.entries,
              ctx.subagents,
              ctx.task.status === 'running',
            ).map((slot) =>
              slot.kind === 'parallel' ? (
                <ParallelRuns
                  ctx={ctx}
                  key={entryKey(slot.runs[0].entry)}
                  runs={slot.runs}
                />
              ) : (
                <WorkRow
                  ctx={ctx}
                  entry={slot.entry}
                  key={entryKey(slot.entry)}
                />
              ),
            )}
          </Trace>
        </TraceCollapsibleContent>
      </TraceCollapsible>
    </Trace>
  )
}

function holdsRequest(turn: Turn, open: Set<string>): boolean {
  const holds = (entry: TimelineEntry): boolean =>
    (entry.event?.type === 'request.opened' &&
      open.has(String(entry.event.payload.request_id))) ||
    entry.children.some(holds)
  return turn.items.some((item) =>
    (item.kind === 'group' ? item.entries : [item.entry]).some(holds),
  )
}

/**
 * A change to the ticket: who made it when a person did, what changed,
 * and the note left with a hand-off.
 */
function NoteRow({ ctx, entry }: { ctx: Ctx; entry: TimelineEntry }) {
  const e = entry.event
  if (!e) return null
  const person = e.actor_kind === 'human' ? e.actor_id : null
  const note = noteOf(e)
  return (
    <Trace className="gap-1">
      <TraceLine>
        {person && (
          <UserIdentity
            actor={person}
            displayName={ctx.nameOf(person)}
            email={person.includes('@') ? person : null}
            size="small"
          />
        )}
        <TraceTitle>{systemText(e, ctx.nameOf)}</TraceTitle>
      </TraceLine>
      {note && (
        <p className="text-muted-foreground text-sm wrap-break-word whitespace-pre-wrap">
          {note}
        </p>
      )}
    </Trace>
  )
}

/** A note row as text: the person, what changed, and the note. */
function noteText(e: TicketEvent, nameOf: Ctx['nameOf']): string[] {
  const person = e.actor_kind === 'human' ? nameOf(e.actor_id) : null
  const line = systemText(e, nameOf)
  const note = noteOf(e)
  return [person ? `${person} ${line}` : line, ...(note ? [note] : [])]
}

function OpenInTrajectory({
  label,
  onOpen,
}: {
  label: string
  onOpen: () => void
}) {
  return (
    <Button
      aria-label={label}
      className="text-muted-foreground hover:text-foreground -ml-1 h-6 w-fit gap-1 px-1 text-xs font-normal [&_svg]:size-3.5"
      onClick={onOpen}
      size="sm"
      variant="ghost"
    >
      <ChartGantt />
      Open in trajectory
    </Button>
  )
}

function ParallelRuns({ ctx, runs }: { ctx: Ctx; runs: SubagentRun[] }) {
  const { wall, work } = spanOf(runs)
  const usage = sumUsage(runs)
  const errors = runs.reduce((n, r) => n + r.errors, 0)
  const tokens = totalTokens(usage)
  const ordered = [...runs].sort((a, b) => a.start - b.start || a.end - b.end)
  const parts = [
    `${formatElapsed(work)} of work`,
    tokens ? `${formatTokens(tokens)} tokens` : null,
    usage.cost ? formatCost(usage.cost) : null,
    errors ? `${errors} failed` : null,
  ].filter(Boolean)
  return (
    <div className="flex w-full min-w-0 flex-col">
      <TraceLine status={errors ? 'error' : undefined}>
        <TraceIcon>
          <GitFork />
        </TraceIcon>
        <TraceTitle>
          <span className="font-medium">
            Ran {runs.length} subagents in parallel
          </span>
        </TraceTitle>
        <TraceDescription>{parts.join(' · ')}</TraceDescription>
        <TraceDescription>{formatElapsed(wall)}</TraceDescription>
      </TraceLine>
      <div className="mt-2 ml-[calc(--spacing(2)-1px)] min-w-0 border-l pl-4">
        <Trace>
          {ordered.map((run) => (
            <SubagentCard ctx={ctx} key={entryKey(run.entry)} run={run} />
          ))}
        </Trace>
      </div>
    </div>
  )
}

function PersonMessage({ ctx, entry }: { ctx: Ctx; entry: TimelineEntry }) {
  const actorName = useActorName(ctx.orgSlug)
  const e = entry.event
  if (!e) return null
  const body =
    typeof e.payload.body === 'string' && e.payload.body
      ? e.payload.body
      : systemText(e)
  const { answer, constraints } = resolution(e)
  return (
    <Message align="end">
      <MessageContent>
        <MessageHeader>{actorName(e.actor_id)}</MessageHeader>
        <div className="bg-secondary max-w-[85%] self-end rounded-xl px-3.5 py-2.5">
          <Prose>{body}</Prose>
          {answer && <Prose>{answer}</Prose>}
          {constraints.length > 0 && (
            <ul className="text-secondary mt-1 list-disc pl-5 text-sm">
              {constraints.map((c, i) => (
                <li key={i}>{c}</li>
              ))}
            </ul>
          )}
        </div>
      </MessageContent>
    </Message>
  )
}

/** The start and the close are said by the footer and the outcome. */
function quiet(e: null | TicketEvent | undefined): boolean {
  if (e?.type !== 'state.changed') return false
  const { from, to } = e.payload
  return to === 'closed' || (from === 'queued' && to === 'running')
}

function RequestItem({ ctx, entry }: { ctx: Ctx; entry: TimelineEntry }) {
  const e = entry.event
  const request = ctx.requests.find((r) => r.id === e?.payload.request_id)
  if (request?.status === 'open')
    return (
      <RequestCard orgSlug={ctx.orgSlug} request={request} task={ctx.task} />
    )
  return (
    <Trace>
      <TraceLine>
        <TraceTitle>{e ? systemText(e) : ''}</TraceTitle>
      </TraceLine>
    </Trace>
  )
}

/**
 * Shows the turn another view asked for through the router state, or an
 * `#e<seq>` permalink asked for: the turn that holds that event opens,
 * scrolls into view, and flashes. The state and the permalink are
 * cleared, so a reload or Back does not show it again.
 */
function RevealTurn({
  list,
  onReveal,
}: {
  list: Turn[]
  onReveal: (target: RevealTarget) => void
}) {
  const location = useLocation()
  const navigate = useNavigate()
  const seq = revealSeqOf(location.state) ?? hashSeqOf(location.hash)
  const handled = useRef<null | string>(null)

  useEffect(() => {
    if (seq === null || handled.current === location.key) return
    const found = turnForSeq(list, seq)
    if (!found) return
    handled.current = location.key
    onReveal(found)
    const { hash, pathname, search } = location
    navigate(
      { hash: hashSeqOf(hash) === null ? hash : '', pathname, search },
      { replace: true, state: null },
    )
  }, [list, location, navigate, onReveal, seq])

  return null
}

function searchText(entry: TimelineEntry): string {
  return [
    ...values(entry.event?.payload ?? {}),
    ...entry.children.map(searchText),
  ].join(' ')
}

function SubagentCard({ ctx, run }: { ctx: Ctx; run: SubagentRun }) {
  const { entry } = run
  const e = entry.event
  const key = entryKey(entry)
  const tokens = totalTokens(run.usage)
  const failed = run.errors > 0 || isError(entry)
  const stats = [
    plural(run.steps, { one: '# tool', other: '# tools' }),
    tokens ? `${formatTokens(tokens)} tokens` : null,
    run.usage.cost ? formatCost(run.usage.cost) : null,
    run.errors ? `${run.errors} failed` : null,
  ].filter(Boolean)
  const u = run.usage
  const hint = u.requests
    ? `${plural(u.requests, { one: '# model request', other: '# model requests' })}: ${formatTokens(u.input)} in, ${formatTokens(u.output)} out, ${formatTokens(u.cacheRead)} cache read, ${formatTokens(u.cacheWrite)} cache write`
    : undefined
  const promptWhole = ctx.isWhole(`${key}:prompt`)
  const resultWhole = ctx.isWhole(`${key}:result`)
  const longResult = run.result.length > 900
  const shown = entry.children.filter(
    (child) => child.event?.type !== 'usage.reported',
  )
  return (
    <TraceCollapsible
      onOpenChange={(open) => ctx.setOpen(key, open)}
      open={ctx.isOpen(key, false)}
    >
      <TraceCollapsibleTrigger>
        <TraceLine
          status={failed ? 'error' : run.running ? 'running' : undefined}
        >
          <TraceIcon>
            <Bot />
          </TraceIcon>
          <TraceTitle>
            <span className="font-medium">{run.description || 'Subagent'}</span>{' '}
            {run.kind && <span className="font-mono text-xs">{run.kind}</span>}
          </TraceTitle>
          <TraceDescription title={hint}>{stats.join(' · ')}</TraceDescription>
          <TraceDescription>
            {e ? formatElapsed(run.end - run.start) : callSummary(entry, ctx)}
          </TraceDescription>
        </TraceLine>
      </TraceCollapsibleTrigger>
      <TraceCollapsibleContent className="flex flex-col gap-3">
        {run.prompt && (
          <SubagentSection label="Asked">
            {promptWhole ? (
              <Prose>{run.prompt}</Prose>
            ) : (
              <button
                className="hover:text-foreground line-clamp-3 cursor-pointer text-left text-sm whitespace-pre-wrap"
                onClick={() => ctx.showWhole(`${key}:prompt`)}
                type="button"
              >
                {run.prompt}
              </button>
            )}
          </SubagentSection>
        )}
        {shown.length > 0 && (
          <SubagentSection label={`Steps · ${shown.length}`}>
            <Trace>
              {shown.map((child) => (
                <WorkRow ctx={ctx} entry={child} key={entryKey(child)} />
              ))}
            </Trace>
          </SubagentSection>
        )}
        {run.result && (
          <SubagentSection label="Answered">
            <div
              className={cn(
                longResult &&
                  !resultWhole &&
                  'max-h-64 overflow-hidden mask-b-from-60%',
              )}
            >
              <Prose>{run.result}</Prose>
            </div>
            {longResult && !resultWhole && (
              <button
                className="text-muted-foreground hover:text-foreground w-fit cursor-pointer text-xs underline-offset-2 hover:underline"
                onClick={() => ctx.showWhole(`${key}:result`)}
                type="button"
              >
                Show the whole answer
              </button>
            )}
          </SubagentSection>
        )}
        {e && ctx.onInspect && (
          <OpenInTrajectory
            label="Open the subagent in the trajectory"
            onOpen={() => ctx.onInspect?.(e.seq)}
          />
        )}
      </TraceCollapsibleContent>
    </TraceCollapsible>
  )
}

function SubagentSection({
  children,
  label: text,
}: {
  children: ReactNode
  label: string
}) {
  return (
    <section className="flex min-w-0 flex-col gap-1.5">
      <h4 className="text-muted-foreground/70 text-xs">{text}</h4>
      {children}
    </section>
  )
}

/** `(11k in 7 subagents)`: the subagents' share of the turn's tokens. */
function subagentShare(turn: Turn, ctx: Ctx): null | string {
  const live = ctx.task.status === 'running'
  const runs = turn.items.flatMap((item) =>
    item.kind === 'group'
      ? item.entries
          .filter(isSubagent)
          .map((entry) => subagentRun(entry, ctx.subagents, live))
      : [],
  )
  if (!runs.length) return null
  const u = sumUsage(runs)
  const n = plural(runs.length, { one: 'a subagent', other: '# subagents' })
  return `(${formatTokens(u.input + u.output)} in ${n})`
}

/** What started the task, as the first message, unless a person already said it. */
function TaskAsk({
  all,
  ctx,
  first,
  onAll,
  reveal,
}: {
  all: boolean
  ctx: Ctx
  first?: Turn
  onAll: (all: boolean) => void
  reveal: boolean
}) {
  const actorName = useActorName(ctx.orgSlug)
  const { task } = ctx
  const body = taskAsk(task, first)
  if (!body) return null
  const source = TRIGGERS[task.origin.kind].label
  const long = body.length > ASK_PREVIEW && !reveal
  return (
    <Message align="end" className="mb-4">
      <MessageContent>
        <MessageHeader>
          {task.origin.user
            ? `${source} · ${actorName(task.origin.user)}`
            : source}
        </MessageHeader>
        <div className="bg-secondary flex max-w-[85%] flex-col items-start gap-1 self-end rounded-xl px-3.5 py-2.5">
          <div className="max-w-full">
            <Prose>{askShown(body, all, reveal)}</Prose>
          </div>
          {long && (
            <Button onClick={() => onAll(!all)} size="sm" variant="link">
              {all ? 'Show less' : 'Show all'}
            </Button>
          )}
        </div>
      </MessageContent>
    </Message>
  )
}

function turnEntries(turn: Turn): TimelineEntry[] {
  return [
    ...turn.opening,
    ...turn.items.flatMap((item) =>
      item.kind === 'group' ? item.entries : [item.entry],
    ),
  ]
}

/**
 * The turn as Markdown plus what its open tool calls show, as far as the
 * turn and its work groups are open, for the browser's find.
 */
function turnFindText(turn: Turn, ctx: Ctx, query: string): string {
  const shown = (entry: TimelineEntry): string[] => {
    const e = entry.event
    const key = entryKey(entry)
    if (e && e.type !== 'tool.called') return workText(entry, ctx)
    const tool = e ? String(e.payload.tool ?? 'tool') : 'Task'
    const title = `${toolLabel(tool)} ${callSummary(entry, ctx)}`
    if (!ctx.isOpen(key, false)) return [title]
    const p = e?.payload ?? {}
    return [
      title,
      ...(e
        ? readableText({
            args: isRecord(p.arguments) ? p.arguments : {},
            argsText: typeof p.arguments === 'string' ? p.arguments : null,
            error: p.is_error === true,
            family: familyOf(tool),
            isWhole: (part) => ctx.isWhole(`${key}:${part}`),
            query,
            result: p.result == null ? '' : label(p.result),
          })
        : []),
      ...entry.children.flatMap(shown),
    ]
  }
  const open =
    !canCollapseTurn(turn) ||
    ctx.isOpen(turn.id, turnOpenByDefault(turn, ctx.mode))
  const calls = open
    ? turn.items.flatMap((item) =>
        item.kind === 'group'
          ? [
              groupSummary(item),
              ...(ctx.isOpen(item.id, groupOpenByDefault(item, turn, ctx.mode))
                ? item.entries.flatMap(shown)
                : []),
            ]
          : [],
      )
    : []
  return [...turnShownText(turn, ctx.nameOf), ...calls]
    .filter(Boolean)
    .join('\n')
}

function TurnHeader({
  ctx,
  open,
  turn,
}: {
  ctx: Ctx
  open: boolean
  turn: Turn
}) {
  const status =
    turn.status === 'running'
      ? 'running'
      : turn.status === 'failed'
        ? 'error'
        : undefined
  const line = (
    <TraceLine status={status}>
      <TraceTitle>{turnTitle(turn)}</TraceTitle>
    </TraceLine>
  )
  return (
    <Trace>
      {canCollapseTurn(turn) ? (
        <button
          aria-expanded={open}
          className="group/trace-collapsible-trigger text-muted-foreground hover:text-foreground focus-visible:ring-ring/50 has-[[data-status=error]]:text-destructive flex w-fit max-w-full min-w-0 cursor-pointer items-center gap-1 rounded-md text-left transition-colors outline-none focus-visible:ring-3"
          onClick={() => ctx.setOpen(turn.id, !open)}
          type="button"
        >
          {line}
          <TraceIcon className="transition-transform group-aria-expanded/trace-collapsible-trigger:rotate-90">
            <ChevronRight />
          </TraceIcon>
        </button>
      ) : (
        <div>{line}</div>
      )}
    </Trace>
  )
}

/** A turn as Markdown, without the task and turn headings. */
function turnMarkdown(turn: Turn): string {
  return conversationMarkdown({ title: 'x' }, [turn]).replace(
    /^# x\s+## Turn 1\s+/,
    '',
  )
}

/** What a turn shows outside its work groups, as plain text. */
function turnShownText(turn: Turn, nameOf: Ctx['nameOf']): string[] {
  const said = (entry: TimelineEntry): string[] => {
    const e = entry.event
    if (!e) return []
    if (e.type === 'request.opened') return [systemText(e)]
    const body =
      typeof e.payload.body === 'string' && e.payload.body
        ? e.payload.body
        : systemText(e)
    const { answer, constraints } = resolution(e)
    return [
      markdownText(body),
      ...(answer ? [markdownText(answer)] : []),
      ...constraints,
    ]
  }
  const header =
    turn.items.some((item) => item.kind === 'group') || turn.status !== 'done'
  return [
    ...turn.opening.flatMap(said),
    ...(header ? [turnTitle(turn)] : []),
    ...turn.items.flatMap((item): string[] => {
      if (item.kind === 'group') return []
      const e = item.entry.event
      if (!e) return []
      if (item.kind === 'reply')
        return [markdownText(String(e.payload.body ?? ''))]
      if (item.kind === 'note') return quiet(e) ? [] : noteText(e, nameOf)
      return said(item.entry)
    }),
    turnFooter(turn) ?? '',
  ]
}

/** The turn as Markdown plus every value its events hold, for search. */
function turnText(turn: Turn): string {
  return [turnMarkdown(turn), ...turnEntries(turn).map(searchText)].join(' ')
}

function TurnView({
  ctx,
  flash,
  turn,
}: {
  ctx: Ctx
  flash: boolean
  turn: Turn
}) {
  const open =
    !canCollapseTurn(turn) ||
    ctx.isOpen(turn.id, turnOpenByDefault(turn, ctx.mode))
  const actorName = useActorName(ctx.orgSlug)
  const hasWork = turn.items.some((i) => i.kind === 'group')
  const share = subagentShare(turn, ctx)
  const base = turnFooter(turn)
  const footer = base && share ? `${base} ${share}` : base
  const firstReply = turn.items.find((i) => i.kind === 'reply')?.id
  return (
    <div
      className={cn(
        '-mx-3 -my-1.5 min-w-0 rounded-2xl px-3 py-1.5 transition-[background-color,box-shadow] duration-700 motion-reduce:transition-none',
        flash && 'bg-action/8 inset-ring-2 inset-ring-action/40 duration-200',
      )}
      data-flash={flash || undefined}
    >
      <div className="flex flex-col gap-4">
        {turn.opening.map((entry) => (
          <PersonMessage ctx={ctx} entry={entry} key={entry.id} />
        ))}
        {(hasWork || turn.status !== 'done') && (
          <TurnHeader ctx={ctx} open={open} turn={turn} />
        )}
        {turn.items.map((item) => {
          switch (item.kind) {
            case 'group':
              return open ? (
                <GroupView ctx={ctx} group={item} key={item.id} turn={turn} />
              ) : null
            case 'input':
              return item.entry.event?.type === 'request.opened' ? (
                <RequestItem ctx={ctx} entry={item.entry} key={item.id} />
              ) : (
                <PersonMessage ctx={ctx} entry={item.entry} key={item.id} />
              )
            case 'note':
              return quiet(item.entry.event) ? null : (
                <NoteRow ctx={ctx} entry={item.entry} key={item.id} />
              )
            case 'reply': {
              const e = item.entry.event
              const version = e ? ctx.agentVersion(e) : null
              return (
                <Message key={item.id}>
                  <MessageContent>
                    {item.id === firstReply && e && (
                      <MessageHeader className="px-0">
                        {actorName(e.actor_id)}
                        {version !== null && ` v${version}`}
                      </MessageHeader>
                    )}
                    <Prose>{String(e?.payload.body ?? '')}</Prose>
                  </MessageContent>
                </Message>
              )
            }
          }
        })}
        {footer && (
          <Marker className="text-xs">
            <MarkerContent>{footer}</MarkerContent>
          </Marker>
        )}
      </div>
    </div>
  )
}

function values(value: unknown): string[] {
  if (typeof value === 'string') return [value]
  if (typeof value === 'number') return [String(value)]
  if (Array.isArray(value)) return value.flatMap(values)
  if (value && typeof value === 'object')
    return Object.values(value).flatMap(values)
  return []
}

/** One step inside a process group: a call, a thought, a plan, a note. */
function WorkRow({ ctx, entry }: { ctx: Ctx; entry: TimelineEntry }) {
  const e = entry.event
  if (isSubagent(entry))
    return (
      <SubagentCard
        ctx={ctx}
        run={subagentRun(entry, ctx.subagents, ctx.task.status === 'running')}
      />
    )
  if (!e || e.type === 'tool.called') return <CallRow ctx={ctx} entry={entry} />
  if (e.type === 'usage.reported') return null
  const body = String(e.payload.body ?? '')
  const thought = e.payload.kind === 'thinking'
  if (e.type === 'turn' && e.payload.kind === 'warning')
    return (
      <TraceLine className="items-start" status="error">
        <TraceIcon className="mt-0.5">
          <TriangleAlert />
        </TraceIcon>
        <TraceTitle className="wrap-break-word text-clip whitespace-pre-wrap">
          {body}
        </TraceTitle>
      </TraceLine>
    )
  if (e.type === 'turn' || e.type === 'todos.updated')
    return (
      <TraceCollapsible
        onOpenChange={(open) => ctx.setOpen(entry.id, open)}
        open={ctx.isOpen(entry.id, false)}
      >
        <TraceCollapsibleTrigger>
          <TraceLine>
            <TraceIcon>
              {e.type !== 'turn' ? (
                <ListTodo />
              ) : thought ? (
                <Brain />
              ) : (
                <MessageSquare />
              )}
            </TraceIcon>
            <TraceTitle>
              {e.type !== 'turn'
                ? 'Updated the plan'
                : thought
                  ? `Thought: ${body.split('\n')[0]}`
                  : body.split('\n')[0]}
            </TraceTitle>
          </TraceLine>
        </TraceCollapsibleTrigger>
        <TraceCollapsibleContent>
          {e.type === 'turn' ? <Prose>{body}</Prose> : <Todos event={e} />}
        </TraceCollapsibleContent>
      </TraceCollapsible>
    )
  return (
    <TraceLine>
      <TraceTitle>{systemText(e)}</TraceTitle>
    </TraceLine>
  )
}

/** What a step other than a call shows in an open work group. */
function workText(entry: TimelineEntry, ctx: Ctx): string[] {
  const e = entry.event
  if (!e || e.type === 'usage.reported') return []
  const open = ctx.isOpen(entry.id, false)
  if (e.type === 'todos.updated') {
    const todos = (e.payload.todos ?? []) as { title?: string }[]
    return [
      'Updated the plan',
      ...(open ? todos.map((t) => t.title ?? '') : []),
    ]
  }
  if (e.type !== 'turn') return [systemText(e)]
  const body = String(e.payload.body ?? '')
  if (e.payload.kind === 'warning') return [body]
  const first = body.split('\n')[0]
  return [
    e.payload.kind === 'thinking' ? `Thought: ${first}` : first,
    ...(open ? [markdownText(body)] : []),
  ]
}
