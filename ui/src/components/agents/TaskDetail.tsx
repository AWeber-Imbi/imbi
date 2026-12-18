import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { Link, useLocation, useNavigate } from 'react-router-dom'

import {
  keepPreviousData,
  useMutation,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import {
  Ban,
  Box,
  Check,
  Circle,
  Pause,
  Play,
  RotateCcw,
  Trash2,
  UserRoundPen,
  Workflow,
} from 'lucide-react'

import { ApiError } from '@/api/client'
import {
  controlTicket,
  deleteTicket,
  getTicketSchema,
  type ProjectSchemaSection,
  type ProjectSchemaSectionProperty,
  rankTicket,
  reassignTicket,
  retryTicket,
  setTicketPriority,
  updateTicket,
} from '@/api/endpoints'
import { GateActions } from '@/components/initiatives/GateActions'
import {
  isGate,
  useProcessStage,
} from '@/components/initiatives/initiativeData'
import { StageLine } from '@/components/initiatives/StageLine'
import { TicketInitiativeField } from '@/components/initiatives/TicketInitiativeField'
import { BlueprintFields } from '@/components/ProjectAttributesSection'
import { Button } from '@/components/ui/button'
import { Card } from '@/components/ui/card'
import { ConfirmDialog } from '@/components/ui/confirm-dialog'
import { DatePicker } from '@/components/ui/date-picker'
import { isFieldEditable } from '@/components/ui/inline-edit/field-policy'
import { ItemGroup } from '@/components/ui/item'
import { ListRow } from '@/components/ui/list'
import {
  Popover,
  PopoverContent,
  PopoverTrigger,
} from '@/components/ui/popover'
import { RichMarkdown } from '@/components/ui/rich-markdown'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { Tabs, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Textarea } from '@/components/ui/textarea'
import { IconTooltip } from '@/components/ui/tooltip'
import { UserIdentity } from '@/components/ui/user-identity'
import { useAssistantPageContext } from '@/hooks/useAssistantChat'
import { useHasPermission } from '@/hooks/useHasPermission'
import { formatFieldKey, isMarkdownField } from '@/lib/project-field-formatting'
import { queryKeys } from '@/lib/queryKeys'
import { cn } from '@/lib/utils'
import type { Ticket, TicketDetail, TicketEvent, TicketUpdate } from '@/types'

import {
  type ActivityView,
  ActivityViewSwitch,
  isActivityView,
} from './activityView'
import { AgentActivityIcon } from './AgentActivityIcon'
import { formatMoney } from './agentDraft'
import { useAgentList } from './agentQueries'
import { agentReport } from './agentReport'
import { agentsPath, useTicketHref } from './agentsNav'
import { ConversationTab } from './ConversationTab'
import type { RevealState } from './conversationTurns'
import { HandOffControl, TakeButton } from './HandOffControl'
import { PersonStatusControls } from './PersonStatusControls'
import { PriorityBadge, priorityLabel, PriorityPicker } from './priority'
import { ProgressNote } from './ProgressNote'
import { StatisticsTab } from './StatisticsTab'
import {
  checksFrom,
  formatElapsed,
  isFailed,
  phaseTimeline,
  requestsFrom,
  statusKind,
  statusLabel,
  TRIGGERS,
} from './taskEvents'
import {
  errorMessage,
  useTaskReply,
  useTicket,
  useTicketAttachments,
  useTicketEvents,
  useTicketLinks,
  useTicketMutation,
  useTicketRelations,
} from './taskQueries'
import { TicketLinksTab } from './TaskRelations'
import { TaskSearchProvider } from './taskSearch'
import { ChecksTab, Composer, InputRequiredTab } from './TaskTabs'
import { ToolbarLead } from './TaskToolbar'
import { TaskActivityCard, TaskUsageCard } from './TaskUsageCards'
import { TicketAttachmentsTab } from './TicketAttachments'
import {
  DueDate,
  LabelInput,
  LabelLink,
  PersonPicker,
  roleErrors,
  roleRows,
  RolesEditor,
  rolesOf,
  TeamPicker,
  TICKET_TYPES,
  TypePicker,
  usePeople,
} from './ticketAttributes'
import { TicketReopen } from './TicketReopen'
import { TicketSlackChannel } from './TicketSlackChannel'
import {
  EditButton,
  TicketCustomFieldEditor,
  TicketDescriptionEditor,
  TicketTitle,
  useCanEditText,
} from './TicketText'
import { buildTrajectory } from './trajectoryModel'
import { TrajectoryTab } from './TrajectoryTab'
import { useNow } from './useNow'
import { useStoredState } from './useStoredState'

/** A tab, or one view of the Activity tab: what the URL names. */
type RouteKey = ActivityView | TabKey

type TabKey =
  | 'activity'
  | 'attachments'
  | 'checks'
  | 'input'
  | 'links'
  | 'overview'

const TAB_KEYS: readonly TabKey[] = [
  'activity',
  'attachments',
  'checks',
  'input',
  'links',
  'overview',
]

/** The tabs that are gone, and where they went. */
const LEGACY_ROUTES = new Map<string, RouteKey>([
  ['actions', 'conversation'],
  ['log', 'trajectory'],
  ['projects', 'links'],
  ['related', 'links'],
])

/** No custom field has a save in flight. */
const NO_PENDING: ReadonlySet<string> = new Set()

/** The task in the inbox: its header, phase timeline, and tabs. */
export function TaskDetail({
  orgSlug,
  shortId,
  tab,
}: {
  orgSlug: string
  shortId: string
  tab?: string
}) {
  const navigate = useNavigate()
  const ticketHref = useTicketHref()
  const { hash, search } = useLocation()
  const task = useTicket(orgSlug, shortId)
  useAssistantPageContext(
    task.data
      ? { id: task.data.short_id, name: task.data.title, type: 'Ticket' }
      : null,
  )
  const live = !!task.data && task.data.status !== 'closed'
  const events = useTicketEvents(
    orgSlug,
    shortId,
    live,
    task.data?.status === 'closed',
  )
  const relations = useTicketRelations(orgSlug, shortId)
  const links = useTicketLinks(orgSlug, shortId)
  const attachments = useTicketAttachments(orgSlug, shortId)
  const now = useNow(live)
  const [lastTab, setLastTab] = useStoredState<RouteKey>(
    'imbi.task.tab',
    'overview',
    parseRoute,
  )
  const [lastView, setLastView] = useStoredState<ActivityView>(
    'imbi.task.view',
    'conversation',
    (raw) => (isActivityView(raw) ? raw : undefined),
  )
  const [draft, setDraft] = useState('')
  const pointer = useRef<null | string>(null)
  const reply = useTaskReply(orgSlug, shortId)
  useEffect(() => {
    const shown = parseRoute(tab)
    if (shown) setLastTab(shown)
    if (isActivityView(shown)) setLastView(shown)
  }, [setLastTab, setLastView, tab])
  const trajectoryCount = useMemo(
    () => buildTrajectory(events.data ?? [], false).records.length,
    [events.data],
  )
  useEffect(() => {
    const linked = /^#e\d+$/.test(hash)
    // Keep the search, so the inbox filters stay.
    if (tab === undefined) {
      navigate(
        linked
          ? `${ticketHref(orgSlug, shortId, 'trajectory')}${search}${hash}`
          : `${ticketHref(orgSlug, shortId, lastTab)}${search}`,
        { replace: true },
      )
      return
    }
    const old =
      tab === 'log' ||
      (linked &&
        (tab === 'activity' || tab === 'conversation' || tab === 'actions'))
    if (!old) return
    navigate(
      `${ticketHref(orgSlug, shortId, 'trajectory')}${search}${linked ? hash : ''}`,
      { replace: true },
    )
  }, [hash, lastTab, navigate, orgSlug, search, shortId, tab])

  if (task.isLoading) return <DetailSkeleton />
  if (!task.data) {
    return (
      <p className="text-secondary p-6 text-sm" role="alert">
        {task.error instanceof ApiError && task.error.status === 404
          ? `No task ${shortId} in this organization.`
          : `Could not load ${shortId}: ${task.error?.message ?? ''}`}
      </p>
    )
  }

  const t = task.data
  const log = events.data ?? []
  const end = t.closed_at ? Date.parse(t.closed_at) : now
  const requests = requestsFrom(log, now)
  const open = requests.filter((r) => r.status === 'open').length
  const failing = checksFrom(log).filter(
    (e) => e.payload.verdict === 'fail',
  ).length
  const r = relations.data
  const linked =
    t.projects.length +
    (links.data?.length ?? 0) +
    (r
      ? r.requires.length +
        r.required_by.length +
        r.children.length +
        (r.parent ? 1 : 0)
      : 0)
  const tabs: { count?: number | string; key: TabKey; label: string }[] = [
    { key: 'overview', label: 'Overview' },
    {
      count: events.isPending ? undefined : open,
      key: 'input',
      label: 'Input required',
    },
    {
      count: events.isPending ? undefined : trajectoryCount,
      key: 'activity',
      label: 'Activity',
    },
    {
      count: failing ? `${failing} failing` : undefined,
      key: 'checks',
      label: 'Signals and checks',
    },
    {
      count: linked || undefined,
      key: 'links',
      label: 'Links',
    },
    {
      count: attachments.data?.length || undefined,
      key: 'attachments',
      label: 'Attachments',
    },
  ]
  const route: RouteKey =
    parseRoute(tab) ?? (tab === undefined ? lastTab : 'overview')
  const view: ActivityView | null = isActivityView(route)
    ? route
    : route === 'activity'
      ? lastView
      : null
  const current: TabKey = view ? 'activity' : (route as TabKey)
  const go = (key: RouteKey) => navigate(ticketHref(orgSlug, shortId, key))
  const showInConversation = (seq: number) =>
    navigate(ticketHref(orgSlug, shortId, 'conversation'), {
      state: { revealSeq: seq } satisfies RevealState,
    })
  const inspectInTrajectory = (seq: number) => {
    if (tab !== 'conversation')
      navigate(`${ticketHref(orgSlug, shortId, 'conversation')}${search}`, {
        replace: true,
      })
    navigate(`${ticketHref(orgSlug, shortId, 'trajectory')}#e${seq}`)
  }

  return (
    <div className="flex min-h-0 flex-1 flex-col">
      <TaskHeader end={end} events={log} orgSlug={orgSlug} task={t} />
      <Tabs
        activationMode="manual"
        onValueChange={(key) =>
          go(key === 'activity' ? lastView : (key as RouteKey))
        }
        value={current}
      >
        <TabsList className="border-tertiary h-auto shrink-0 gap-1 border-b px-4">
          {tabs.map((x) => (
            <TabsTrigger
              className={cn(
                'px-3 py-2.5 font-normal text-secondary hover:text-primary aria-selected:border-action aria-selected:font-medium aria-selected:text-primary',
                x.key === 'input' &&
                  open > 0 &&
                  'text-amber-text aria-selected:text-amber-text',
              )}
              key={x.key}
              value={x.key}
            >
              {x.label}
              {x.count !== undefined && (
                <span className="text-tertiary ml-2 font-mono text-xs tabular-nums">
                  {x.count}
                </span>
              )}
            </TabsTrigger>
          ))}
        </TabsList>
      </Tabs>
      {events.error && (
        <p className="text-danger shrink-0 px-6 pt-4 text-sm" role="alert">
          Could not load the task log: {events.error.message}
        </p>
      )}
      <TaskSearchProvider key={t.id}>
        <ToolbarLead.Provider
          value={view && <ActivityViewSwitch onChange={go} value={view} />}
        >
          {events.isPending &&
          (view || current === 'input' || current === 'checks') ? (
            // The log reads every page before it shows, which can take
            // seconds for a long task. Until then these tabs would say
            // that the task has no activity, input, or checks.
            <LogSkeleton />
          ) : view === 'conversation' ? (
            <ConversationTab
              events={log}
              footer={
                <Composer
                  body={draft}
                  closed={t.status === 'closed'}
                  onBodyChange={setDraft}
                  orgSlug={orgSlug}
                  pointer={pointer}
                  reply={reply}
                />
              }
              onInspect={inspectInTrajectory}
              orgSlug={orgSlug}
              requests={requests}
              task={t}
            />
          ) : view === 'trajectory' ? (
            <TrajectoryTab
              events={log}
              onShowInConversation={showInConversation}
              orgSlug={orgSlug}
              task={t}
            />
          ) : view === 'statistics' ? (
            <StatisticsTab
              events={log}
              onShowInConversation={showInConversation}
              onShowInTrajectory={(seq) =>
                navigate(
                  `${ticketHref(orgSlug, shortId, 'trajectory')}#e${seq}`,
                )
              }
              task={t}
            />
          ) : (
            <div className="min-h-0 flex-1 overflow-y-auto">
              {current === 'overview' && (
                <OverviewTab
                  end={end}
                  events={log}
                  orgSlug={orgSlug}
                  task={t}
                />
              )}
              {current === 'input' && (
                <InputRequiredTab
                  orgSlug={orgSlug}
                  requests={requests}
                  task={t}
                />
              )}
              {current === 'checks' && <ChecksTab events={log} />}
              {current === 'links' && (
                <TicketLinksTab orgSlug={orgSlug} task={t} />
              )}
              {current === 'attachments' && (
                <TicketAttachmentsTab orgSlug={orgSlug} task={t} />
              )}
            </div>
          )}
        </ToolbarLead.Provider>
      </TaskSearchProvider>
    </div>
  )
}

/** The header, the tabs, and the log rows, shown while the ticket loads. */
function DetailSkeleton() {
  return (
    <div
      aria-busy
      aria-label="Loading the ticket"
      className="flex min-h-0 flex-1 flex-col"
      role="status"
    >
      <div className="border-tertiary flex shrink-0 flex-col gap-3 border-b px-6 pt-5 pb-4">
        <div className="flex items-center gap-3">
          <Sk line w={64} />
          <Sk h={20} w="50%" />
          <Sk className="ml-auto" h={22} r={9999} w={64} />
        </div>
        <div className="flex gap-5">
          <Sk line w={120} />
          <Sk line w={96} />
          <Sk line w={80} />
        </div>
      </div>
      <div className="border-tertiary flex shrink-0 gap-6 border-b px-7 py-3.5">
        {[64, 96, 56, 112].map((w) => (
          <Sk key={w} line w={w} />
        ))}
      </div>
      <LogSkeleton />
    </div>
  )
}

function Fact({ children, icon }: { children: ReactNode; icon?: ReactNode }) {
  return (
    <span className="text-secondary flex items-center gap-1.5 text-sm">
      {icon}
      {children}
    </span>
  )
}

function isRouteKey(value: unknown): value is RouteKey {
  return TAB_KEYS.includes(value as TabKey) || isActivityView(value)
}

/** Rows shaped like log entries, shown while the task log loads. */
function LogSkeleton() {
  return (
    <div
      aria-busy
      aria-label="Loading the task log"
      className="flex flex-col gap-4 p-6"
      role="status"
    >
      {['70%', '55%', '80%', '45%', '65%'].map((w, i) => (
        <div className="flex items-center gap-3" key={i}>
          <Sk circle h={14} w={14} />
          <Sk line w={w} />
        </div>
      ))}
    </div>
  )
}

function OverviewTab({
  end,
  events,
  orgSlug,
  task,
}: {
  end: number
  events: TicketEvent[]
  orgSlug: string
  task: Ticket
}) {
  const [raw, setRaw] = useState(false)
  const [editing, setEditing] = useState(false)
  const canEditText = useCanEditText(orgSlug, task)
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const priority = useTicketMutation(
    orgSlug,
    task.short_id,
    (to: Ticket['priority']) => setTicketPriority(orgSlug, task.short_id, to),
  )
  const update = useTicketMutation(
    orgSlug,
    task.short_id,
    (body: TicketUpdate) => updateTicket(orgSlug, task.short_id, body),
  )
  const editable = canManage && task.status !== 'closed'
  const report = useMemo(() => agentReport(events), [events])
  const todos = [...events].reverse().find((e) => e.type === 'todos.updated')
    ?.payload.todos as undefined | { done?: boolean; title?: string }[]
  const rows: { name: string; value: ReactNode }[] = [
    {
      name: 'Owner',
      value: <UserIdentity email={task.owner} size="small" />,
    },
    {
      name: 'Priority',
      value:
        canManage && task.status !== 'closed' ? (
          <>
            <PriorityPicker
              className="h-8 *:h-full *:py-0"
              disabled={priority.isPending}
              onChange={(to) => priority.mutate(to)}
              value={task.priority}
            />
            {priority.error && (
              <span className="text-danger block text-xs" role="alert">
                {errorMessage(priority.error)}
              </span>
            )}
          </>
        ) : (
          priorityLabel(task.priority)
        ),
    },
    {
      name: 'Type',
      value: editable ? (
        <TypePicker
          className="h-8 *:h-full *:py-0"
          disabled={update.isPending}
          onChange={(type) => update.mutate({ type })}
          value={task.type}
        />
      ) : (
        TICKET_TYPES.find((t) => t.value === task.type)?.label
      ),
    },
    {
      name: 'Due',
      value: editable ? (
        <DatePicker
          aria-label="Due date"
          className="font-sans"
          disabled={update.isPending}
          disablePast
          onChange={(due) => update.mutate({ due_date: due || null })}
          value={task.due_date ?? ''}
        />
      ) : task.due_date ? (
        <DueDate due={task.due_date} />
      ) : (
        '—'
      ),
    },
    {
      name: 'Team',
      value: editable ? (
        <TeamPicker
          className="h-8 w-full max-w-60 font-sans"
          disabled={update.isPending}
          onChange={(slug) => update.mutate({ team: slug || null })}
          orgSlug={orgSlug}
          value={task.team?.slug ?? ''}
        />
      ) : (
        (task.team?.name ?? '—')
      ),
    },
    {
      name: 'Initiative',
      value: (
        <TicketInitiativeField
          editable={editable}
          orgSlug={orgSlug}
          task={task}
        />
      ),
    },
    { name: 'Started', value: new Date(task.created_at).toLocaleString() },
  ]
  if (task.status === 'closed') {
    rows.push({
      name: 'Outcome',
      value: `${statusLabel(task)}${task.outcome_reason ? ` · ${task.outcome_reason}` : ''}`,
    })
  }
  rows.push(
    {
      name: 'Prompt version',
      value: task.prompt_version == null ? '—' : `v${task.prompt_version}`,
    },
    {
      name: 'Cost / budget',
      value: (
        <>
          {formatMoney(task.cost_total, 6)}
          <span className="text-tertiary">
            {task.budget == null
              ? ' · no budget'
              : ` of ${formatMoney(task.budget, 6)}`}
          </span>
        </>
      ),
    },
    {
      name: 'Tokens in / out',
      value: `${task.tokens_in.toLocaleString()} / ${task.tokens_out.toLocaleString()}`,
    },
    {
      name: 'Cache read / write',
      value: `${task.cache_read_tokens.toLocaleString()} / ${task.cache_write_tokens.toLocaleString()}`,
    },
    {
      name: 'Duration',
      value: formatElapsed(end - Date.parse(task.created_at)),
    },
  )
  return (
    <div className="flex flex-col gap-4 px-6 py-5">
      <Card className="p-5">
        <h3 className="text-overline text-tertiary mb-4 uppercase">Details</h3>
        <dl className="grid grid-cols-[repeat(auto-fill,minmax(13rem,1fr))] gap-x-8 gap-y-5">
          {rows.map((row) => (
            <div className="flex min-w-0 flex-col gap-1" key={row.name}>
              <dt className="text-overline text-tertiary uppercase">
                {row.name}
              </dt>
              <dd className="font-mono text-sm wrap-break-word tabular-nums">
                {row.value}
              </dd>
            </div>
          ))}
        </dl>
        {update.error && (
          <p className="text-danger mt-3 text-xs" role="alert">
            {errorMessage(update.error)}
          </p>
        )}
      </Card>
      <TicketCustomFields editable={editable} orgSlug={orgSlug} task={task} />
      <TicketPeopleAndLabels
        editable={editable}
        onUpdate={(body, onSuccess) => update.mutate(body, { onSuccess })}
        orgSlug={orgSlug}
        pending={update.isPending}
        task={task}
      />
      <Card className="overflow-hidden p-0">
        <div className="border-tertiary flex items-center justify-between border-b px-5 py-3">
          <h3 className="text-overline text-tertiary uppercase">Description</h3>
          <div className="flex items-center gap-1.5">
            {canEditText && !editing && (
              <EditButton label="Edit description" onClick={setEditing} />
            )}
            <Button
              onClick={() => setRaw((r) => !r)}
              size="sm"
              type="button"
              variant="outline"
            >
              {raw ? 'View rendered' : 'View raw'}
            </Button>
          </div>
        </div>
        <div className="p-5">
          {editing ? (
            <TicketDescriptionEditor
              onClose={() => setEditing(false)}
              orgSlug={orgSlug}
              task={task}
            />
          ) : raw ? (
            <pre className="text-primary font-mono text-sm wrap-break-word whitespace-pre-wrap">
              {task.description}
            </pre>
          ) : (
            <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
              <RichMarkdown>{task.description}</RichMarkdown>
            </div>
          )}
        </div>
      </Card>
      <TicketMarkdownFields editable={editable} orgSlug={orgSlug} task={task} />
      {todos && todos.length > 0 && (
        <Card className="p-5">
          <h3 className="text-overline text-tertiary mb-3 uppercase">Todos</h3>
          <ItemGroup className="gap-1" role="list">
            {todos.map((todo, i) => (
              <ListRow className="flex items-center gap-2 text-sm" key={i}>
                {todo.done ? (
                  <Check className="text-success size-3.5 shrink-0" />
                ) : (
                  <Circle className="text-tertiary size-3.5 shrink-0" />
                )}
                <span
                  className={`min-w-0 wrap-break-word whitespace-normal ${todo.done ? 'text-secondary' : ''}`}
                >
                  {todo.title}
                </span>
              </ListRow>
            ))}
          </ItemGroup>
        </Card>
      )}
      {report && (
        <Card className="overflow-hidden p-0">
          <div className="border-tertiary flex items-center justify-between border-b px-5 py-3">
            <h3 className="text-overline text-tertiary uppercase">
              Agent report
            </h3>
            <time className="text-tertiary text-xs" dateTime={report.at}>
              {new Date(report.at).toLocaleString()}
            </time>
          </div>
          <div className="document-markdown max-w-3xl p-5 text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
            <RichMarkdown deferImages>{report.body}</RichMarkdown>
          </div>
        </Card>
      )}
    </div>
  )
}

/** The statuses of a ticket in the backlog (the Queued group). */
const BACKLOG = new Set<Ticket['status']>(['held', 'open', 'queued'])

/**
 * Pause or resume, cancel, and reassign. Hidden without
 * `ticket:manage`.
 */
export function TaskControls({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const [owner, setOwner] = useState('')
  const [open, setOpen] = useState(false)
  const [confirmCancel, setConfirmCancel] = useState(false)
  const {
    isError: peopleError,
    isLoading: peopleLoading,
    people,
  } = usePeople(orgSlug)
  const paused = task.control === 'pause'
  const control = useTicketMutation(orgSlug, task.short_id, () =>
    controlTicket(orgSlug, task.short_id, paused ? 'resume' : 'pause'),
  )
  const cancel = useTicketMutation(orgSlug, task.short_id, () =>
    controlTicket(orgSlug, task.short_id, 'cancel'),
  )
  const reassign = useTicketMutation(orgSlug, task.short_id, (to: string) =>
    reassignTicket(orgSlug, task.short_id, to),
  )
  if (!canManage || task.status === 'closed') return null
  const cancelling = task.control === 'cancel'
  const pending = control.isPending || cancel.isPending
  // Show the error of the most recent failed action.
  const error = [control, cancel, reassign]
    .filter((m) => m.error)
    .sort((a, b) => b.submittedAt - a.submittedAt)[0]?.error
  return (
    <div className="flex shrink-0 items-center gap-1">
      <IconTooltip label={paused ? 'Resume' : 'Pause'}>
        <Button
          aria-label={paused ? 'Resume ticket' : 'Pause ticket'}
          disabled={pending || cancelling}
          onClick={() => control.mutate(undefined)}
          size="sm"
          variant="outline"
        >
          {paused ? <Play className="size-4" /> : <Pause className="size-4" />}
        </Button>
      </IconTooltip>
      <IconTooltip label={cancelling ? 'Cancelling' : 'Cancel'}>
        <Button
          aria-label="Cancel ticket"
          disabled={pending || cancelling}
          onClick={() => setConfirmCancel(true)}
          size="sm"
          variant="outline"
        >
          <Ban className="size-4" />
        </Button>
      </IconTooltip>
      <ConfirmDialog
        confirmLabel="Cancel ticket"
        description="Imbi closes the ticket as cancelled_by_human. A runner that holds it stops first. You cannot resume a cancelled ticket."
        onCancel={() => setConfirmCancel(false)}
        onConfirm={() => {
          setConfirmCancel(false)
          cancel.mutate(undefined)
        }}
        open={confirmCancel}
        title={`Cancel ${task.short_id}?`}
      />
      <TicketSlackChannel orgSlug={orgSlug} task={task} />
      <Popover onOpenChange={setOpen} open={open}>
        <IconTooltip label="Reassign">
          <PopoverTrigger asChild>
            <Button aria-label="Reassign ticket" size="sm" variant="outline">
              <UserRoundPen className="size-4" />
            </Button>
          </PopoverTrigger>
        </IconTooltip>
        <PopoverContent align="end" className="flex flex-col gap-3">
          <div className="text-sm">
            Owner:{' '}
            <UserIdentity
              email={task.owner}
              linkToProfile={false}
              size="small"
            />
          </div>
          <form
            className="flex gap-2"
            onSubmit={(e) => {
              e.preventDefault()
              reassign.mutate(owner, {
                onSuccess: () => {
                  setOpen(false)
                  setOwner('')
                },
              })
            }}
          >
            <PersonPicker
              ariaLabel="New owner"
              loadError={peopleError}
              loading={peopleLoading}
              onChange={setOwner}
              people={people}
              value={owner}
            />
            <Button
              disabled={reassign.isPending || !owner}
              size="sm"
              type="submit"
            >
              Reassign
            </Button>
          </form>
          {reassign.error && (
            <p className="text-danger text-xs" role="alert">
              {errorMessage(reassign.error)}
            </p>
          )}
        </PopoverContent>
      </Popover>
      {error && !open && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(error)}
        </span>
      )}
    </div>
  )
}

/** The route that a URL or the stored value names; an old name opens its
 * new tab. */
function parseRoute(raw: unknown): RouteKey | undefined {
  const name = LEGACY_ROUTES.get(raw as string) ?? raw
  return isRouteKey(name) ? name : undefined
}

/** Delete a closed task. Hidden without `ticket:delete`. */
function TaskDelete({ orgSlug, task }: { orgSlug: string; task: Ticket }) {
  const canDelete = useHasPermission('ticket:delete', orgSlug)
  const navigate = useNavigate()
  const ticketHref = useTicketHref()
  const [confirm, setConfirm] = useState(false)
  const queryClient = useQueryClient()
  // Navigate before the refresh, so the deleted task is not read again.
  const remove = useMutation({
    mutationFn: () => deleteTicket(orgSlug, task.short_id),
    onSuccess: () => {
      navigate(ticketHref())
      queryClient.removeQueries({
        queryKey: queryKeys.ticket(orgSlug, task.short_id),
      })
      for (const queryKey of [
        queryKeys.tickets(orgSlug),
        queryKeys.ticketsWaiting(orgSlug),
      ])
        void queryClient.invalidateQueries({ queryKey })
    },
  })
  if (!canDelete || task.status !== 'closed') return null
  return (
    <div className="flex shrink-0 items-center gap-1">
      <IconTooltip label="Delete">
        <Button
          aria-label="Delete ticket"
          disabled={remove.isPending}
          onClick={() => setConfirm(true)}
          size="sm"
          variant="outline"
        >
          <Trash2 className="size-4" />
        </Button>
      </IconTooltip>
      <ConfirmDialog
        confirmLabel="Delete ticket"
        description="Imbi removes the ticket, its events, its relations, and its attachments. The secret audit and the usage records stay. You cannot undo this."
        onCancel={() => setConfirm(false)}
        onConfirm={() => {
          setConfirm(false)
          remove.mutate()
        }}
        open={confirm}
        title={`Delete ${task.short_id}?`}
      />
      {remove.error && (
        <span className="text-danger text-xs" role="alert">
          {errorMessage(remove.error)}
        </span>
      )}
    </div>
  )
}

/**
 * `cost_total` and the token totals sit at title rank (F7), next to the
 * total age; the timeline gives the time in each phase.
 */
function TaskHeader({
  end,
  events,
  orgSlug,
  task,
}: {
  end: number
  events: TicketEvent[]
  orgSlug: string
  task: TicketDetail
}) {
  const { data: agents } = useAgentList(orgSlug)
  const agent = agents?.find((a) => a.id === task.agent_id)
  const trigger = TRIGGERS[task.origin.kind]
  const TriggerIcon = trigger.icon
  const run = task.workflow_run
  const phases = phaseTimeline(events, end)
  const process = useProcessStage(
    orgSlug,
    task.status === 'closed' ? null : task.initiative?.key,
    task.custom_fields.stage,
  )
  // While the process loads, as at a gate: the server can refuse the rest.
  const atGate = process === null || (!!process && isGate(process.stage))
  return (
    <div className="border-tertiary flex shrink-0 flex-col gap-3 border-b px-6 pt-5 pb-4">
      <div className="flex items-start gap-3">
        <span className="text-tertiary pt-0.5 font-mono text-sm">
          {task.short_id}
        </span>
        <TicketTitle orgSlug={orgSlug} task={task} />
        <PriorityBadge priority={task.priority} />
        <AgentActivityIcon
          activity={task.agent_activity}
          className="mt-1 size-4"
        />
        <StatusBadge status={statusKind(task)}>{statusLabel(task)}</StatusBadge>
        {atGate && (
          <GateActions
            assignee={task.assignee}
            initiative={task.initiative?.key}
            orgSlug={orgSlug}
            shortId={task.short_id}
            skipped={task.skipped_gates}
            stage={task.custom_fields.stage}
          />
        )}
        {task.assignee_kind === 'person' ? (
          <PersonStatusControls
            cancelOnly={atGate}
            orgSlug={orgSlug}
            task={task}
          />
        ) : (
          <>
            <TaskControls orgSlug={orgSlug} task={task} />
            <TaskRetry orgSlug={orgSlug} task={task} />
          </>
        )}
        {!atGate && <TakeButton orgSlug={orgSlug} task={task} />}
        <HandOffControl orgSlug={orgSlug} task={task} />
        <TicketReopen orgSlug={orgSlug} task={task} />
        <TaskDelete orgSlug={orgSlug} task={task} />
      </div>
      <StageLine orgSlug={orgSlug} task={task} />
      <ProgressNote orgSlug={orgSlug} task={task} />
      <div className="flex flex-wrap items-center gap-x-5 gap-y-1">
        <Fact>
          {task.assignee ? (
            <UserIdentity
              email={task.assignee}
              linkToProfile={false}
              size="small"
            />
          ) : agent ? (
            <Link
              className="text-primary font-medium hover:underline"
              to={agentsPath('manage', agent.slug)}
            >
              {agent.name}
            </Link>
          ) : task.agent_id ? (
            <span className="font-mono text-xs">{task.agent_id}</span>
          ) : (
            <span className="text-tertiary">Unassigned</span>
          )}
          {task.agent_version && (
            <span className="text-tertiary font-mono text-xs">
              v{task.agent_version}
            </span>
          )}
        </Fact>
        {task.projects.length > 0 && (
          <Fact icon={<Box className="size-3.5" />}>
            {task.projects.map((p, i) => (
              <span key={p.project_id}>
                {i > 0 && ', '}
                <Link
                  className="font-mono text-xs hover:underline"
                  to={`/projects/${encodeURIComponent(p.project_id)}`}
                >
                  {p.project_slug}
                </Link>
              </span>
            ))}
          </Fact>
        )}
        <Fact icon={<TriggerIcon className="size-3.5" />}>
          {trigger.label}
          {task.origin.user && ` · ${task.origin.user}`}
        </Fact>
        {run && (
          <Fact icon={<Workflow className="size-3.5" />}>
            <Link
              aria-label={`Workflow run of ${run.workflow_name}`}
              className="text-primary hover:underline"
              to={agentsPath('workflows', run.workflow_slug, 'runs', run.id)}
            >
              {run.workflow_name}
            </Link>
          </Fact>
        )}
        <TaskActivityCard
          elapsedMs={end - Date.parse(task.created_at)}
          events={events}
          task={task}
        />
        <TaskUsageCard events={events} task={task} />
      </div>
      {phases.length > 0 && (
        <ItemGroup
          aria-label="Phases"
          className="flex-row flex-wrap gap-x-6 gap-y-2"
          role="list"
        >
          {phases.map((p, i) => {
            const current = i === phases.length - 1 && task.status !== 'closed'
            return (
              <ListRow className="flex items-center gap-2" key={`${p.at}-${i}`}>
                {current ? (
                  <Circle className="text-action size-3.5" />
                ) : (
                  <Check className="text-action size-3.5" />
                )}
                <span
                  className={cn(
                    'text-sm',
                    current ? 'font-medium text-primary' : 'text-secondary',
                  )}
                >
                  {p.phase}
                </span>
                <span className="text-tertiary font-mono text-xs tabular-nums">
                  {formatElapsed(p.ms)}
                </span>
              </ListRow>
            )
          })}
        </ItemGroup>
      )}
    </div>
  )
}

/**
 * Retry a failed task as a new task, with what happened to it and an
 * optional note, then open the new task. Hidden without
 * `ticket:create`.
 */
function TaskRetry({ orgSlug, task }: { orgSlug: string; task: Ticket }) {
  const canCreate = useHasPermission('ticket:create', orgSlug)
  const navigate = useNavigate()
  const ticketHref = useTicketHref()
  const queryClient = useQueryClient()
  const [open, setOpen] = useState(false)
  const [note, setNote] = useState('')
  // Keep one key until a retry succeeds, so a repeat after a lost
  // response returns the first copy and does not make a second one.
  const [retryKey, setRetryKey] = useState(() => crypto.randomUUID())
  const retry = useMutation({
    mutationFn: () =>
      retryTicket(orgSlug, task.short_id, {
        idempotency_key: retryKey,
        note: note.trim() || null,
      }),
    onSuccess: (copy) => {
      setRetryKey(crypto.randomUUID())
      setOpen(false)
      setNote('')
      void queryClient.invalidateQueries({
        queryKey: queryKeys.tickets(orgSlug),
      })
      navigate(ticketHref(orgSlug, copy.short_id))
    },
  })
  // A 400 or 422 means the API did not make the task, so the note
  // can change. Any other error can come after the task was made.
  const rejected =
    retry.error instanceof ApiError &&
    (retry.error.status === 400 || retry.error.status === 422)
  if (!canCreate || !isFailed(task)) return null
  // A workflow's agent step made this task. The API refuses to retry
  // it: a copy would not belong to the run, so the run would not go on.
  const stepRunId = task.origin.workflow_run_id
  if (typeof stepRunId === 'string' && stepRunId) {
    return (
      <Popover>
        <IconTooltip label="A workflow step made this ticket">
          <PopoverTrigger asChild>
            <Button aria-label="Retry ticket" size="sm" variant="outline">
              <RotateCcw className="size-4" />
            </Button>
          </PopoverTrigger>
        </IconTooltip>
        <PopoverContent align="end" className="w-96">
          <p className="text-secondary text-sm" role="note">
            Step{' '}
            <span className="font-mono">
              {String(task.origin.node_key ?? '')}
            </span>{' '}
            of workflow run <span className="font-mono">{stepRunId}</span> made
            this ticket. A retry would not belong to the run, so the run would
            not continue. Use Retry step on the page of the run instead: the run
            continues from this step.
          </p>
        </PopoverContent>
      </Popover>
    )
  }
  return (
    <Popover onOpenChange={setOpen} open={open}>
      <IconTooltip label="Retry as a new ticket">
        <PopoverTrigger asChild>
          <Button aria-label="Retry ticket" size="sm" variant="outline">
            <RotateCcw className="size-4" />
          </Button>
        </PopoverTrigger>
      </IconTooltip>
      <PopoverContent align="end" className="flex w-96 flex-col gap-3">
        <p className="text-secondary text-sm">
          Imbi makes a new ticket with the same agent and description, and adds
          the outcome and the last agent message of {task.short_id}.
        </p>
        <form
          className="flex flex-col gap-3"
          onSubmit={(e) => {
            e.preventDefault()
            retry.mutate()
          }}
        >
          <Textarea
            aria-label="Note for the retry"
            maxLength={64 * 1024}
            onChange={(e) => setNote(e.target.value)}
            placeholder="What should the agent do differently? (optional)"
            // A failed retry can still have made the task, and a repeat
            // with the same key returns it unchanged, so lock the note.
            // Also lock it while the request runs.
            readOnly={retry.isPending || (retry.isError && !rejected)}
            rows={4}
            value={note}
          />
          <Button
            className="self-end"
            disabled={retry.isPending}
            size="sm"
            type="submit"
          >
            Retry
          </Button>
        </form>
        {retry.error && (
          <p className="text-danger text-xs" role="alert">
            {errorMessage(retry.error)}
            {rejected ? '' : ' Retry again to send the same note.'}
          </p>
        )}
      </PopoverContent>
    </Popover>
  )
}

/** The schema sections of the `Ticket` blueprints that match a ticket. */
function useTicketSections(orgSlug: string, task: Ticket) {
  const params = {
    label: task.labels,
    priority: task.priority,
    type: task.type,
  }
  const { data } = useQuery({
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => getTicketSchema(orgSlug, params, signal),
    queryKey: queryKeys.ticketSchema(orgSlug, params),
    staleTime: 60_000,
  })
  return data?.sections ?? NO_SECTIONS
}

const NO_SECTIONS: ProjectSchemaSection[] = []

/**
 * The Markdown fields of the sections, by label. As in the API, a
 * later section overrides an earlier one for the same field.
 */
function markdownFields(
  sections: ProjectSchemaSection[],
): [string, ProjectSchemaSectionProperty][] {
  const defs = new Map<string, ProjectSchemaSectionProperty>()
  for (const section of sections)
    for (const [key, def] of Object.entries(section.properties))
      defs.set(key, def)
  const label = ([key, def]: [string, ProjectSchemaSectionProperty]) =>
    def.title || formatFieldKey(key)
  return [...defs]
    .filter(([, def]) => isMarkdownField(def))
    .sort((a, b) => label(a).localeCompare(label(b)))
}

/**
 * The custom fields that the `Ticket` blueprints of the ticket declare,
 * editable with `ticket:manage`. A stored value that no blueprint
 * declares now stays hidden. Markdown fields get their own cards
 * (`TicketMarkdownFields`).
 */
function TicketCustomFields({
  editable,
  orgSlug,
  task,
}: {
  editable: boolean
  orgSlug: string
  task: Ticket
}) {
  const allSections = useTicketSections(orgSlug, task)
  const sections = useMemo(() => {
    const markdown = new Set(markdownFields(allSections).map(([key]) => key))
    return allSections.map((section) => ({
      ...section,
      properties: Object.fromEntries(
        Object.entries(section.properties).filter(
          ([key]) => !markdown.has(key),
        ),
      ),
    }))
  }, [allSections])
  const update = useTicketMutation(
    orgSlug,
    task.short_id,
    (custom_fields: Record<string, unknown>) =>
      updateTicket(orgSlug, task.short_id, { custom_fields }),
  )
  const values = task.custom_fields
  const valueOf = useCallback((key: string) => values?.[key], [values])
  if (!sections.some((s) => Object.keys(s.properties).length)) return null
  const pending = update.isPending && Object.keys(update.variables ?? {})[0]
  return (
    <Card className="p-5">
      <h3 className="text-overline text-tertiary mb-2 uppercase">
        Custom fields
      </h3>
      <BlueprintFields
        patch={(path, value) =>
          update
            .mutateAsync({ [path.slice(1)]: value })
            .then(() => undefined)
            .catch((err: Error) => {
              throw new Error(errorMessage(err))
            })
        }
        pendingPaths={pending ? new Set([`/${pending}`]) : NO_PENDING}
        readOnly={!editable}
        sections={sections}
        valueOf={valueOf}
      />
    </Card>
  )
}

function TicketMarkdownCard({
  editable,
  fieldKey,
  label,
  orgSlug,
  task,
}: {
  editable: boolean
  fieldKey: string
  label: string
  orgSlug: string
  task: Ticket
}) {
  const [editing, setEditing] = useState(false)
  // A ticket that closes, or a blueprint that stops the edit, closes the
  // editor; it stays closed when the field is editable again.
  if (editing && !editable) setEditing(false)
  const value = task.custom_fields?.[fieldKey]
  const text = value == null ? '' : String(value)
  return (
    <Card className="overflow-hidden p-0">
      <div className="border-tertiary flex items-center justify-between border-b px-5 py-3">
        <h3 className="text-overline text-tertiary uppercase">{label}</h3>
        {editable && !editing && (
          <EditButton label={`Edit ${label}`} onClick={setEditing} />
        )}
      </div>
      <div className="p-5">
        {editing ? (
          <TicketCustomFieldEditor
            fieldKey={fieldKey}
            label={label}
            onClose={() => setEditing(false)}
            orgSlug={orgSlug}
            task={task}
          />
        ) : text.trim() ? (
          <div className="document-markdown max-w-3xl text-sm [&>*:first-child]:mt-0 [&>*:last-child]:mb-0">
            <RichMarkdown deferImages>{text}</RichMarkdown>
          </div>
        ) : (
          <p className="text-tertiary text-sm italic">Not set</p>
        )}
      </div>
    </Card>
  )
}

/**
 * A card per Markdown custom field (`contentMediaType: text/markdown`),
 * rendered like the description and editable with `ticket:manage`.
 */
function TicketMarkdownFields({
  editable,
  orgSlug,
  task,
}: {
  editable: boolean
  orgSlug: string
  task: Ticket
}) {
  const sections = useTicketSections(orgSlug, task)
  return markdownFields(sections).map(([key, def]) => (
    <TicketMarkdownCard
      editable={editable && isFieldEditable(key, def)}
      fieldKey={key}
      key={key}
      label={def.title || formatFieldKey(key)}
      orgSlug={orgSlug}
      task={task}
    />
  ))
}

/**
 * Labels (each opens the tickets with it), the people in roles, and
 * the backlog place. Editable with `ticket:manage`.
 */
function TicketPeopleAndLabels({
  editable,
  onUpdate,
  orgSlug,
  pending,
  task,
}: {
  editable: boolean
  onUpdate: (body: TicketUpdate, onSuccess?: () => void) => void
  orgSlug: string
  pending: boolean
  task: Ticket
}) {
  const { isError: peopleError, people } = usePeople(orgSlug)
  const [roles, setRoles] = useState<null | ReturnType<typeof roleRows>>(null)
  const top = useTicketMutation(orgSlug, task.short_id, () =>
    rankTicket(orgSlug, task.short_id, null),
  )
  const roleList = Object.entries(task.roles)
  return (
    <Card className="flex flex-col gap-5 p-5">
      <div className="flex flex-col gap-2">
        <h3 className="text-overline text-tertiary uppercase">Labels</h3>
        {editable ? (
          <LabelInput
            disabled={pending}
            onChange={(labels) => onUpdate({ labels })}
            orgSlug={orgSlug}
            value={task.labels}
          />
        ) : null}
        {task.labels.length > 0 ? (
          <div className="flex flex-wrap gap-1.5">
            {task.labels.map((l) => (
              <LabelLink key={l} label={l} orgSlug={orgSlug} />
            ))}
          </div>
        ) : (
          !editable && <span className="text-tertiary text-sm">None</span>
        )}
      </div>
      <div className="flex flex-col gap-2">
        <div className="flex items-center gap-2">
          <h3 className="text-overline text-tertiary uppercase">Roles</h3>
          {editable && roles === null && (
            <Button
              className="ml-auto h-7 px-2 text-xs"
              onClick={() => setRoles(roleRows(task.roles))}
              size="sm"
              variant="ghost"
            >
              Edit
            </Button>
          )}
        </div>
        {roles !== null ? (
          <>
            <RolesEditor
              disabled={pending}
              loadError={peopleError}
              onChange={setRoles}
              people={people}
              rows={roles}
            />
            <div className="flex gap-2">
              <Button
                disabled={pending || roleErrors(roles).some((e) => !!e)}
                // The rows stay until the save succeeds, to retry.
                onClick={() =>
                  onUpdate({ roles: rolesOf(roles) }, () => setRoles(null))
                }
                size="sm"
              >
                Save roles
              </Button>
              <Button
                onClick={() => setRoles(null)}
                size="sm"
                variant="outline"
              >
                Cancel
              </Button>
            </div>
          </>
        ) : roleList.length ? (
          <dl className="grid grid-cols-[auto_1fr] items-center gap-x-4 gap-y-2">
            {roleList.map(([role, email]) => (
              <div className="contents" key={role}>
                <dt className="text-secondary font-mono text-[13px]">{role}</dt>
                <dd>
                  <UserIdentity email={email} size="small" />
                </dd>
              </div>
            ))}
          </dl>
        ) : (
          <span className="text-tertiary text-sm">
            None. Workflows can hand the ticket to the person in a role.
          </span>
        )}
      </div>
      {editable && BACKLOG.has(task.status) && (
        <div className="flex items-center gap-2">
          <h3 className="text-overline text-tertiary uppercase">Backlog</h3>
          <span className="text-tertiary text-xs">
            {task.backlog_rank == null ? 'Not ranked' : 'Ranked'}. Drag rows in
            the Queued group to reorder.
          </span>
          <Button
            className="ml-auto h-7 px-2 text-xs"
            disabled={top.isPending}
            onClick={() => top.mutate(undefined)}
            size="sm"
            variant="outline"
          >
            Move to top
          </Button>
        </div>
      )}
    </Card>
  )
}
