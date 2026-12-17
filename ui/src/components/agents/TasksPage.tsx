import {
  Fragment,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import {
  Link,
  Navigate,
  useLocation,
  useNavigate,
  useParams,
} from 'react-router-dom'

import {
  keepPreviousData,
  useMutation,
  useQueries,
  useQuery,
  useQueryClient,
} from '@tanstack/react-query'
import {
  Bot,
  Boxes,
  ChevronRight,
  CircleCheck,
  Clock,
  Hand,
  Hourglass,
  Inbox,
  Layers,
  Loader,
  LocateFixed,
  type LucideIcon,
  Pause,
  Plus,
  RotateCw,
  Search,
  Target,
  UserRoundX,
} from 'lucide-react'
import {
  Group,
  Panel,
  Separator,
  useDefaultLayout,
} from 'react-resizable-panels'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import {
  getProjectListItem,
  getProjectsSlim,
  getTicketPosition,
  listTicketLabels,
  rankTicket,
} from '@/api/endpoints'
import { AddToInitiativeDialog } from '@/components/initiatives/AddToInitiativeDialog'
import { useInitiatives } from '@/components/initiatives/initiativeData'
import { Alert } from '@/components/ui/alert'
import { Button } from '@/components/ui/button'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { Sk } from '@/components/ui/skeleton'
import { StatusBadge } from '@/components/ui/status-badge'
import { SummaryChips } from '@/components/ui/summary-chips'
import { IconTooltip, MaybeTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useAuth } from '@/hooks/useAuth'
import { useDebouncedValue } from '@/hooks/useDebouncedValue'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useTeams } from '@/hooks/useOrgResources'
import { formatCount } from '@/lib/formatCount'
import { plural } from '@/lib/plural'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import { cn } from '@/lib/utils'
import type {
  TaskHighlight,
  TicketCounts,
  TicketListItem,
  TicketUnit,
} from '@/types'

import { AgentActivityIcon } from './AgentActivityIcon'
import { useAgentList } from './agentQueries'
import { ticketsPath, useTicketHref } from './agentsNav'
import { NewTaskDialog } from './NewTaskDialog'
import { PriorityBadge } from './priority'
import { TaskDetail } from './TaskDetail'
import {
  assigneeOf,
  INBOX_GROUPS,
  type InboxGroupId,
  isUnassigned,
  statusKind,
  statusLabel,
  TRIGGERS,
} from './taskEvents'
import {
  AgentMark,
  type FilterAgent,
  PersonMark,
  TaskFilterBar,
} from './TaskFilterBar'
import {
  activeCount,
  fieldFilters,
  type FilterField,
  ME,
  type TaskFilters,
  useTaskFilters,
} from './taskFilters'
import {
  errorMessage,
  TASK_PAGE,
  ticketPageQuery,
  useTicketCounts,
  useTicketFilterSchema,
  useTicketGroupPages,
} from './taskQueries'
import { SEARCH_MATCH, useMatchHighlight } from './taskSearch'
import { ProjectMark, TaskUnitRow } from './TaskUnitRow'
import { GROUP_SAYS } from './taskUnits'
import { DueDate, normalizeLabel, TypeIcon } from './ticketAttributes'
import { SHORT_ID } from './ticketLinkTarget'
import { useStoredState } from './useStoredState'
import { useVirtualRows } from './virtualRows'

/**
 * Tickets: the inbox in a resizable pane and the ticket in the URL
 * (`/tickets/<org slug>/<short id>[/<tab>]`). The org in the URL
 * becomes the selected org. An old link without the org goes to the
 * selected org.
 */
export function TasksPage() {
  const params = useParams<{
    action?: string
    slug?: string
    tab?: string
  }>()
  // An old link (`/agents/tasks/<short id>`) has no org. This stays with
  // the redirect in App.tsx.
  const legacy = SHORT_ID.test(params.slug ?? '')
  const taskOrg = legacy ? undefined : params.slug
  const shortId = legacy ? params.slug : params.action
  const tab = legacy ? params.action : params.tab
  const { hash, search } = useLocation()
  const navigate = useNavigate()
  const { organizations, selectedOrganization, setSelectedOrganization } =
    useOrganization()
  const orgSlug = selectedOrganization?.slug
  const canRead = useHasPermission('ticket:read', orgSlug)
  const urlOrg = organizations.find((o) => o.slug === taskOrg)
  useEffect(() => {
    if (urlOrg) setSelectedOrganization(urlOrg)
  }, [urlOrg, setSelectedOrganization])
  // A change to a different org in the header closes the task.
  const previousOrg = useRef(orgSlug)
  useEffect(() => {
    if (taskOrg && previousOrg.current === taskOrg && orgSlug !== taskOrg)
      navigate(ticketsPath())
    previousOrg.current = orgSlug
  }, [orgSlug, taskOrg, navigate])
  if (!orgSlug || !canRead) {
    return (
      <div className="text-tertiary p-8 text-center">
        {orgSlug
          ? 'You do not have permission to read tickets.'
          : 'Select an organization to see tickets.'}
      </div>
    )
  }

  // An old link without the org (ADR 0028).
  if (legacy) {
    const rest = [orgSlug, shortId!, ...(tab ? [tab] : [])]
    return <Navigate replace to={`${ticketsPath(...rest)}${search}${hash}`} />
  }

  if (taskOrg && !urlOrg) {
    return (
      <div className="text-tertiary p-8 text-center">
        You are not a member of the organization {taskOrg}.
      </div>
    )
  }

  return (
    <TicketsSplit
      orgSlug={orgSlug}
      shortId={taskOrg ? shortId : undefined}
      tab={tab}
      ticketOrg={taskOrg}
    />
  )
}

/**
 * The inbox in a resizable pane beside the open ticket. `projectId`
 * keeps the tickets of one project. The ticket is in `ticketOrg`, which
 * the selected org can lag behind. The caller checks `ticket:read`.
 */
export function TicketsSplit({
  orgSlug,
  projectId,
  shortId,
  tab,
  ticketOrg = orgSlug,
}: {
  orgSlug: string
  projectId?: string
  shortId?: string
  tab?: string
  ticketOrg?: string
}) {
  const { defaultLayout, onLayoutChanged } = useDefaultLayout({
    id: 'imbi:tickets:split',
    panelIds: ['list', 'detail'],
    storage,
  })
  // The Group sets its own height to 100%; the page sets the height.
  return (
    <div className="h-full">
      <Group
        defaultLayout={defaultLayout}
        onLayoutChanged={onLayoutChanged}
        orientation="horizontal"
      >
        <Panel
          className="border-tertiary bg-primary flex min-h-0 flex-col"
          defaultSize="32%"
          id="list"
          maxSize="55%"
          minSize="20%"
        >
          <TaskInbox
            key={`${orgSlug}:${projectId ?? ''}`}
            orgSlug={orgSlug}
            projectId={projectId}
            selected={ticketOrg === orgSlug ? shortId : undefined}
          />
        </Panel>
        <Separator className="hover:after:bg-amber-border focus-visible:after:bg-amber-border relative z-20 -mx-0.75 w-1.5 cursor-col-resize bg-transparent outline-none after:absolute after:inset-y-0 after:left-1/2 after:w-px after:-translate-x-1/2 after:bg-(--ds-border-primary) after:transition-colors" />
        <Panel className="flex min-h-0 flex-col" id="detail" minSize="35%">
          {shortId ? (
            <TaskDetail
              key={`${ticketOrg}:${shortId}`}
              orgSlug={ticketOrg}
              shortId={shortId}
              tab={tab}
            />
          ) : (
            <div className="text-tertiary flex flex-1 flex-col items-center justify-center gap-2 text-sm">
              <Inbox className="size-8" />
              Select a ticket.
            </div>
          )}
        </Panel>
      </Group>
    </div>
  )
}

/** The text of an inbox with no tickets. */
function emptyText(
  q: string | undefined,
  filters: TaskFilters,
  canCreate: boolean,
) {
  const active = activeCount(filters)
  if (!q && active === 0)
    return canCreate
      ? 'No tickets yet. Create one with New ticket.'
      : 'No tickets yet.'
  // The filter that the page starts with.
  if (!q && active === 1 && filters.assignees.join() === ME)
    return 'You have no tickets. Remove the Assignee filter to see all tickets.'
  return 'No tickets match.'
}

const ROWS = { one: '# row', other: '# rows' }
const TICKETS = { one: '# ticket', other: '# tickets' }

/** The footer: the tickets, or in the run view the rows and the
 * tickets they hold. */
function footerText(
  rows: number,
  tickets: null | number | undefined,
  byRun: boolean,
) {
  if (!byRun) return plural(rows, TICKETS)
  return tickets == null
    ? plural(rows, ROWS)
    : `${plural(rows, ROWS)} for ${plural(tickets, TICKETS)}`
}

/** A row of the run view that stands for more than one ticket. */
function isUnit(
  task: TicketListItem,
): task is TicketListItem & { unit: TicketUnit } {
  return !!task.unit && task.unit.tickets > 1
}

function Marked({
  parts,
  text,
}: {
  parts?: TaskHighlight['parts']
  text: string
}) {
  if (!parts) return text
  let at = 0
  return parts.map((part) => {
    const key = at
    at += part.text.length
    return part.match ? (
      <span key={key} {...{ [SEARCH_MATCH]: '' }}>
        {part.text}
      </span>
    ) : (
      <Fragment key={key}>{part.text}</Fragment>
    )
  })
}

function nonEmpty<T>(values: T[]) {
  return values.length ? values : undefined
}

/** The data of the query results that have some. */
function presentData<T>(results: { data?: null | T }[]): T[] {
  return results.flatMap((r) => (r.data ? [r.data] : []))
}

/** Whether the unit lists the ticket `shortId`. */
function unitHolds(unit: TicketUnit, shortId: string | undefined) {
  const id = shortId?.toUpperCase()
  return !!id && unit.items.some((i) => i.short_id.toUpperCase() === id)
}

const HEADER_HEIGHT = 29

type GroupInfo = (typeof INBOX_GROUPS)[number]
const ROW_HEIGHT = 72

type InboxRow =
  | { count: number; group: GroupInfo; kind: 'group' }
  | { group: InboxGroupId; index: number; kind: 'task' }

/**
 * Drag and drop of a backlog row (the Queued group) to set its rank.
 * Without `ticket:manage` the rows do not move.
 */
interface RowDrag {
  dragging: boolean
  onDragEnd: () => void
  onDragStart: () => void
  /** `below`: the drop was on the bottom half of the row. */
  onDrop: (below: boolean) => void
}

function GroupHeader({
  count,
  group,
  onToggle,
  open,
  pinned = false,
}: {
  count: number
  group: GroupInfo
  onToggle: () => void
  open: boolean
  pinned?: boolean
}) {
  return (
    <h3
      aria-hidden={pinned || undefined}
      className="border-tertiary bg-secondary text-overline text-tertiary border-b"
    >
      <Button
        aria-expanded={open}
        className="text-tertiary hover:text-secondary h-auto w-full justify-between rounded-none px-4 py-1.5 text-[length:inherit] uppercase hover:bg-transparent [&_svg]:size-3"
        onClick={onToggle}
        tabIndex={pinned ? -1 : undefined}
        variant="ghost"
      >
        <span className="flex items-center gap-1.5">
          <ChevronRight
            aria-hidden
            className={cn('size-3 transition-transform', open && 'rotate-90')}
          />
          <GroupIcon id={group.id} />
          {group.label}
        </span>
        <span className="font-mono tabular-nums">{formatCount(count)}</span>
      </Button>
    </h3>
  )
}

/**
 * The rows of the inbox: a header for each group that has tasks, then a
 * slot for each of its tasks unless the group is collapsed.
 */
function inboxRows(
  counts: TicketCounts | undefined,
  collapsed: InboxGroupId[],
): InboxRow[] {
  if (!counts) return []
  return INBOX_GROUPS.flatMap((group): InboxRow[] => {
    const count = counts[group.id]
    if (!count) return []
    const header: InboxRow = { count, group, kind: 'group' }
    if (collapsed.includes(group.id)) return [header]
    return [
      header,
      ...Array.from({ length: count }, (_, index) => ({
        group: group.id,
        index,
        kind: 'task' as const,
      })),
    ]
  })
}

function pageOf(row: { group: InboxGroupId; index: number }) {
  return `${row.group}:${Math.floor(row.index / TASK_PAGE)}`
}

function parseGroupList(raw: unknown): InboxGroupId[] | undefined {
  return Array.isArray(raw)
    ? INBOX_GROUPS.map((g) => g.id).filter((id) => raw.includes(id))
    : undefined
}

function rowKey(row: InboxRow | undefined) {
  if (!row) return ''
  return row.kind === 'group' ? row.group.id : `${row.group}:${row.index}`
}

/**
 * The header row that sticks at the top: the last one above `top`, and
 * how far the next header pushes it up. None while the header is in its
 * own place.
 */
function stickyHeader(
  headers: number[],
  starts: (index: number) => number,
  top: number,
): undefined | { index: number; push: number } {
  let current = -1
  let next = -1
  for (const i of headers) {
    if (starts(i) < top) current = i
    else {
      next = i
      break
    }
  }
  if (current < 0) return undefined
  const push = next < 0 ? 0 : Math.min(0, starts(next) - top - HEADER_HEIGHT)
  return { index: current, push }
}

function TaskInbox({
  orgSlug,
  projectId,
  selected,
}: {
  orgSlug: string
  projectId?: string
  selected?: string
}) {
  const [allFilters, setAllFilters] = useTaskFilters(!!projectId)
  // The inbox of one project has no Project filter; the filter that the
  // Tickets page set stays for that page (see useTaskFilters).
  const filters = projectId ? { ...allFilters, projects: [] } : allFilters
  const setFilters = (next: TaskFilters) =>
    setAllFilters(projectId ? { ...next, projects: allFilters.projects } : next)
  const { byRun } = filters
  const { user } = useAuth()
  const [creating, setCreating] = useState(false)
  const [adding, setAdding] = useState(false)
  const [collapsed, setCollapsed] = useStoredState<InboxGroupId[]>(
    'imbi.tasks.collapsed',
    [],
    parseGroupList,
  )
  // The units of work shown expanded in the run view, by unit key.
  const [expanded, setExpanded] = useState<ReadonlySet<string>>(new Set())
  const listRef = useRef<HTMLDivElement>(null)
  const queryClient = useQueryClient()
  useMatchHighlight(listRef, 'task-list-search')
  const canCreate = useHasPermission('ticket:create', orgSlug)
  const canRank = useHasPermission('ticket:manage', orgSlug)
  // The text goes in the address when the typing stops; a link or Back
  // that changes the address changes the text.
  const [text, setText] = useState(filters.q)
  // An object, so that each stop in the typing is new, also when the text
  // is the same as at the last one: the address can have changed between.
  const typed = useDebouncedValue(
    useMemo(() => ({ q: text.trim() }), [text]),
    250,
  )
  const synced = useRef(filters.q)
  useEffect(() => {
    if (typed.q === synced.current) return
    synced.current = typed.q
    setFilters({ ...filters, q: typed.q })
    // Only new text: the other filters go in the address themselves.
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [typed])
  useEffect(() => {
    if (filters.q === synced.current) return
    synced.current = filters.q
    setText(filters.q)
  }, [filters.q])
  const q = filters.q || undefined
  const { data: schema } = useTicketFilterSchema(orgSlug)
  // A field in an old link that the list cannot filter on now would
  // make every list request fail with 400, so it is not sent.
  const filterable = schema?.filterable?.map((f) => f.field)
  const fields = Object.fromEntries(
    Object.entries(filters.fields).filter(
      ([name]) => !filterable || filterable.includes(name),
    ),
  )
  const params = {
    agent_id: nonEmpty(filters.agents),
    assignee: nonEmpty(filters.assignees.filter((a) => a !== ME)),
    filter: nonEmpty(fieldFilters({ ...filters, fields })),
    group_by: byRun ? ('run' as const) : undefined,
    initiative: nonEmpty(filters.initiatives),
    label: nonEmpty(filters.labels),
    mine: filters.assignees.includes(ME),
    owner: nonEmpty(
      filters.owners.flatMap((o) => (o !== ME ? [o] : (user?.email ?? []))),
    ),
    project_id: projectId ? [projectId] : nonEmpty(filters.projects),
    q,
    status: nonEmpty(filters.states),
    swarm_runs: filters.swarmRuns || undefined,
    team: nonEmpty(filters.teams),
  }
  const paramsKey = JSON.stringify(params)
  const shownParams = useRef(paramsKey)
  useEffect(() => {
    if (shownParams.current === paramsKey) return
    shownParams.current = paramsKey
    if (listRef.current) listRef.current.scrollTop = 0
  }, [paramsKey])
  const counts = useTicketCounts(orgSlug, params)
  const rows = useMemo(
    () => inboxRows(counts.data, collapsed),
    [counts.data, collapsed],
  )
  const getItemKey = useCallback((i: number) => rowKey(rows[i]), [rows])
  const virtualizer = useVirtualRows({
    count: rows.length,
    estimateSize: (i) =>
      rows[i]?.kind === 'group' ? HEADER_HEIGHT : ROW_HEIGHT,
    getItemKey,
    overscan: 12,
    scroller: listRef,
  })
  const items = virtualizer.getVirtualItems()
  const [revealing, setRevealing] = useState<{
    /** The ticket inside an expanded unit to bring into view. */
    focus?: string
    group: InboxGroupId
    index: number
    smooth: boolean
  }>()
  const revealRequest = useRef(0)
  const revealScope = useRef([paramsKey, selected])
  useEffect(() => {
    const [shownKey, shownSelected] = revealScope.current
    if (shownKey === paramsKey && shownSelected === selected) return
    revealScope.current = [paramsKey, selected]
    revealRequest.current += 1
    setRevealing(undefined)
  }, [paramsKey, selected])
  useEffect(() => {
    if (!revealing) return
    const at = rows.findIndex(
      (r) =>
        r.kind === 'task' &&
        r.group === revealing.group &&
        r.index === revealing.index,
    )
    if (at < 0) {
      if (counts.data && !collapsed.includes(revealing.group))
        setRevealing(undefined)
      return
    }
    setRevealing(undefined)
    const behavior =
      revealing.smooth &&
      !window.matchMedia('(prefers-reduced-motion: reduce)').matches
        ? 'smooth'
        : 'auto'
    const { focus } = revealing
    virtualizer.scrollToIndex(at, {
      align: focus ? 'start' : 'center',
      behavior,
    })
    if (!focus) return
    // An expanded unit can be taller than the list, so once it is
    // rendered and measured, bring the ticket's own row into view.
    // Not cancelled on cleanup: clearing `revealing` reruns this effect.
    requestAnimationFrame(() =>
      requestAnimationFrame(() =>
        listRef.current
          ?.querySelector(`[data-ticket="${focus}"]`)
          ?.scrollIntoView({ behavior, block: 'nearest' }),
      ),
    )
  }, [collapsed, counts.data, revealing, rows, virtualizer])
  const scrollTop = useScrollTop(listRef)
  const headers = useMemo(
    () => rows.flatMap((row, i) => (row.kind === 'group' ? [i] : [])),
    [rows],
  )
  const sticky = stickyHeader(
    headers,
    (i) => virtualizer.measurementsCache[i]?.start ?? 0,
    scrollTop,
  )
  const stickyRow = sticky && rows[sticky.index]
  const stuck =
    sticky && stickyRow?.kind === 'group'
      ? { ...sticky, row: stickyRow }
      : undefined
  const pageNames = [
    ...new Set(
      items.flatMap((item) => {
        const row = rows[item.index]
        return row?.kind === 'task' ? [pageOf(row)] : []
      }),
    ),
  ]
  const pages = useTicketGroupPages(orgSlug, params, pageNames)
  const loaded = new Map(pageNames.map((name, i) => [name, pages[i]?.data]))
  const tasks = pages.flatMap((p) => p.data ?? [])
  const agentList = useAgentList(orgSlug)
  const owners = useSeenAssignees(tasks, filters.assignees, filters.owners)
  const agents = useMemo(
    () =>
      (agentList.data ?? [])
        .map((a) => ({ icon: a.icon, id: a.id, name: a.name }))
        .sort((a, b) => a.name.localeCompare(b.name)),
    [agentList.data],
  )
  const agentsById = useMemo(
    () => new Map(agents.map((a) => [a.id, a])),
    [agents],
  )
  // The filter menu asks for the labels that match what is typed, so
  // a label past the most used ones can be found too.
  const [labelText, setLabelText] = useState('')
  const labelQ = useDebouncedValue(normalizeLabel(labelText), 150)
  const { data: topLabels = [] } = useQuery({
    placeholderData: keepPreviousData,
    queryFn: ({ signal }) => listTicketLabels(orgSlug, labelQ, signal),
    queryKey: queryKeys.ticketLabels(orgSlug, labelQ),
    staleTime: 60_000,
  })
  const { data: teams = [] } = useTeams(orgSlug)
  const { data: projectList } = useQuery({
    enabled: !projectId,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    // Shared with the other project lists; the default staleness keeps
    // the inbox polls from reading it again.
    queryKey: queryKeys.projectsSlim(orgSlug),
  })
  // The slim list leaves out archived projects, so a selected project
  // that it lacks is read on its own.
  const unlisted = useMemo(
    () =>
      projectList
        ? filters.projects.filter((id) => !projectList.some((p) => p.id === id))
        : [],
    [filters.projects, projectList],
  )
  const selectedArchived = useQueries({
    combine: presentData,
    queries: unlisted.map((id) => ({
      queryFn: ({ signal }: { signal: AbortSignal }) =>
        getProjectListItem(orgSlug, id, signal),
      queryKey: [...queryKeys.projectsSlim(orgSlug), id],
    })),
  })
  // An archived project is offered only while the filter has it.
  const projects = useMemo(
    () =>
      projectId
        ? undefined
        : [...(projectList ?? []), ...selectedArchived]
            .filter((p) => !p.archived || filters.projects.includes(p.id))
            .sort((a, b) => a.slug.localeCompare(b.slug)),
    [filters.projects, projectId, projectList, selectedArchived],
  )
  const { data: initiatives = [] } = useInitiatives(orgSlug)
  // The menu offers only the fields with a fixed set of values.
  const customFields = useMemo(
    () =>
      (schema?.filterable ?? []).flatMap((f): FilterField[] => {
        const values =
          f.enum ?? (f.type === 'boolean' ? ['true', 'false'] : undefined)
        return values
          ? [{ label: f.title || f.field, name: f.field, values }]
          : []
      }),
    [schema],
  )
  const [dragging, setDragging] = useState<string>()
  const rank = useMutation({
    mutationFn: ({
      after,
      shortId,
    }: {
      after: null | string
      shortId: string
    }) => rankTicket(orgSlug, shortId, after),
    onError: (err) => toast.error(`Could not move: ${errorMessage(err)}`),
    onSettled: () =>
      queryClient.invalidateQueries({ queryKey: queryKeys.tickets(orgSlug) }),
  })
  const taskAt = (group: InboxGroupId, index: number) =>
    loaded.get(pageOf({ group, index }))?.[index % TASK_PAGE]
  // A drop on the top half of a row goes before it; on the bottom
  // half, after it.
  const dropOn = (index: number, below: boolean) => {
    const shortId = dragging
    setDragging(undefined)
    if (!shortId) return
    const after = below
      ? taskAt('queued', index)?.short_id
      : index > 0
        ? taskAt('queued', index - 1)?.short_id
        : null
    if (after === undefined || after === shortId) return
    const target = taskAt('queued', index)?.short_id
    if (target === shortId) return
    rank.mutate({ after, shortId })
  }
  // A project inbox is narrowed to its project, with or without filters.
  const filtered = !!projectId || activeCount(filters) > 0
  const total = counts.data
    ? INBOX_GROUPS.reduce((sum, g) => sum + (counts.data[g.id] ?? 0), 0)
    : 0
  const failed = [counts, ...pages].filter((r) => r.error)
  const error = failed[0]?.error
  const retrying = failed.some((r) => r.isFetching)
  const retry = () => {
    for (const result of failed) void result.refetch()
  }
  const toggle = (id: InboxGroupId) =>
    setCollapsed(
      collapsed.includes(id)
        ? collapsed.filter((g) => g !== id)
        : [...collapsed, id],
    )
  const selectedId = selected?.toUpperCase()
  const viewTop = scrollTop + (stuck ? HEADER_HEIGHT + stuck.push : 0)
  const viewBottom = scrollTop + (virtualizer.scrollRect?.height ?? 0)
  const selectedInView = items.some((item) => {
    const row = rows[item.index]
    const shown =
      row?.kind === 'task'
        ? loaded.get(pageOf(row))?.[row.index % TASK_PAGE]
        : undefined
    // A unit row stands for its ticket only when the ticket shows: in
    // a collapsed unit that leaves it out of its items, it does not.
    const asRow =
      !!shown &&
      shown.short_id.toUpperCase() === selectedId &&
      !(
        isUnit(shown) &&
        !expanded.has(shown.unit.key) &&
        !unitHolds(shown.unit, selectedId)
      )
    return (
      !!shown &&
      (asRow ||
        (!!shown.unit &&
          expanded.has(shown.unit.key) &&
          unitHolds(shown.unit, selectedId))) &&
      item.start >= viewTop &&
      item.end <= viewBottom
    )
  })
  const toggleUnit = (key: string) =>
    setExpanded((current) => {
      const next = new Set(current)
      if (!next.delete(key)) next.add(key)
      return next
    })
  const reveal = async (onLoad = false) => {
    if (!selected) return
    const request = ++revealRequest.current
    try {
      const at = await getTicketPosition(orgSlug, selected, params)
      const { group } = at
      const offset = Math.floor(at.index / TASK_PAGE) * TASK_PAGE
      // The page may not be loaded yet: fetch it, then open the unit
      // at the position in the run view.
      const [, page] = await Promise.all([
        counts.refetch(),
        queryClient.fetchQuery(ticketPageQuery(orgSlug, params, group, offset)),
      ])
      if (request !== revealRequest.current) return
      const row = page[at.index % TASK_PAGE]
      // Open the unit unless the ticket is its row and the unit lists it;
      // a truncated unit can leave out even its own row's ticket, and
      // opening it shows that it does.
      const unit =
        row &&
        isUnit(row) &&
        (row.short_id !== selected.toUpperCase() ||
          !unitHolds(row.unit, selected))
          ? row.unit
          : undefined
      if (unit) setExpanded((current) => new Set(current).add(unit.key))
      const focus =
        unit && unitHolds(unit, selected) ? selected.toUpperCase() : undefined
      setCollapsed((current) =>
        current.includes(group) ? current.filter((g) => g !== group) : current,
      )
      setRevealing({ ...at, focus, smooth: !onLoad })
    } catch (err) {
      if (onLoad || request !== revealRequest.current) return
      toast.error(
        err instanceof ApiError && err.status === 404
          ? `The filters hide ${selected}.`
          : `Could not find ${selected} in the list.`,
      )
    }
  }
  const revealOnLoad = useRef(selected !== undefined)
  useEffect(() => {
    if (!revealOnLoad.current) return
    revealOnLoad.current = false
    void reveal(true)
  })
  // A header that collapses its group from the top keeps its place.
  const toggleSticky = (index: number, id: InboxGroupId) => {
    toggle(id)
    requestAnimationFrame(() =>
      virtualizer.scrollToIndex(index, { align: 'start' }),
    )
  }

  return (
    <>
      <TaskFilterBar
        action={
          <>
            <IconTooltip label="Reveal in list">
              <Button
                aria-label="Reveal in list"
                className="border-input size-8 shrink-0"
                disabled={!selected || selectedInView}
                onClick={() => void reveal()}
                size="icon"
                variant="outline"
              >
                <LocateFixed />
              </Button>
            </IconTooltip>
            <IconTooltip label="Group by workflow run">
              <Button
                aria-label="Group by workflow run"
                aria-pressed={byRun}
                className={cn(
                  'size-8 shrink-0 border-input',
                  byRun && 'bg-secondary text-primary',
                )}
                onClick={() => setFilters({ ...filters, byRun: !byRun })}
                size="icon"
                variant="outline"
              >
                <Layers />
              </Button>
            </IconTooltip>
            <IconTooltip label="Show swarm runs">
              <Button
                aria-label="Show swarm runs"
                aria-pressed={filters.swarmRuns}
                className={cn(
                  'size-8 shrink-0 border-input',
                  filters.swarmRuns && 'bg-secondary text-primary',
                )}
                onClick={() =>
                  setFilters({ ...filters, swarmRuns: !filters.swarmRuns })
                }
                size="icon"
                variant="outline"
              >
                <Boxes />
              </Button>
            </IconTooltip>
            <IconTooltip label="Waiting on me">
              <Button
                asChild
                className="border-input size-8 shrink-0"
                size="icon"
                variant="outline"
              >
                <Link aria-label="Waiting on me" to={ticketsPath('waiting')}>
                  <Hourglass />
                </Link>
              </Button>
            </IconTooltip>
            {canRank && filtered && total > 0 && initiatives.length > 0 && (
              <IconTooltip label="Add these tickets to an initiative">
                <Button
                  aria-label="Add these tickets to an initiative"
                  className="border-input size-8 shrink-0"
                  onClick={() => setAdding(true)}
                  size="icon"
                  variant="outline"
                >
                  <Target />
                </Button>
              </IconTooltip>
            )}
            {canCreate && (
              <IconTooltip label="New ticket">
                <Button
                  aria-label="New ticket"
                  className="border-input size-8 shrink-0"
                  onClick={() => setCreating(true)}
                  size="icon"
                  variant="outline"
                >
                  <Plus />
                </Button>
              </IconTooltip>
            )}
          </>
        }
        agents={agents}
        customFields={customFields}
        filters={filters}
        initiatives={initiatives}
        labels={topLabels.map((l) => l.name)}
        me={user?.email}
        onChange={setFilters}
        onLabelSearch={setLabelText}
        owners={owners}
        projects={projects}
        search={
          <div className="relative min-w-0 flex-1">
            <Search className="text-tertiary pointer-events-none absolute top-1/2 left-2.5 size-3.5 -translate-y-1/2" />
            <Input
              aria-label="Filter tickets"
              className="h-8 rounded-r-none pl-8 text-sm"
              onChange={(e) => setText(e.target.value)}
              placeholder="Search tickets"
              value={text}
            />
          </div>
        }
        teams={teams}
      />
      {error && (
        <Alert className="m-3" title="Could not load tickets" variant="danger">
          <div className="flex items-center justify-between gap-3">
            <span className="text-secondary min-w-0 truncate">
              {error.message}
            </span>
            <Button
              className="shrink-0"
              disabled={retrying}
              onClick={retry}
              size="sm"
              variant="outline"
            >
              <RotateCw
                className={cn(retrying && 'animate-spin')}
                data-icon="inline-start"
              />
              Retry
            </Button>
          </div>
        </Alert>
      )}
      <div className="min-h-0 flex-1 overflow-y-auto" ref={listRef}>
        {counts.isLoading && (
          <div aria-busy aria-label="Loading tickets">
            {Array.from({ length: 6 }, (_, i) => (
              <TaskSlot key={i} />
            ))}
          </div>
        )}
        {counts.data && !error && total === 0 && (
          <p className="text-tertiary p-6 text-center text-sm">
            {emptyText(q, filters, canCreate)}
          </p>
        )}
        <div
          className="relative"
          style={{ height: virtualizer.getTotalSize() }}
        >
          {stuck && (
            <div className="sticky top-0 z-10 h-0" data-sticky="">
              <div style={{ transform: `translateY(${stuck.push}px)` }}>
                <GroupHeader
                  count={stuck.row.count}
                  group={stuck.row.group}
                  onToggle={() => toggleSticky(stuck.index, stuck.row.group.id)}
                  open={!collapsed.includes(stuck.row.group.id)}
                  pinned={items.some((item) => item.index === stuck.index)}
                />
              </div>
            </div>
          )}
          {items.map((item) => {
            const row = rows[item.index]
            if (!row) return null
            const task =
              row.kind === 'task'
                ? loaded.get(pageOf(row))?.[row.index % TASK_PAGE]
                : undefined
            return (
              <div
                className="absolute inset-x-0 top-0"
                data-index={item.index}
                key={item.key}
                ref={virtualizer.measureElement}
                style={{ transform: `translateY(${item.start}px)` }}
              >
                {row.kind === 'group' ? (
                  <GroupHeader
                    count={row.count}
                    group={row.group}
                    onToggle={() => toggle(row.group.id)}
                    open={!collapsed.includes(row.group.id)}
                  />
                ) : task && isUnit(task) ? (
                  <TaskUnitRow
                    agents={agentsById}
                    expanded={expanded.has(task.unit.key)}
                    group={row.group}
                    onToggle={() => toggleUnit(task.unit.key)}
                    orgSlug={orgSlug}
                    selectedId={selectedId}
                    task={task}
                  />
                ) : task ? (
                  <TaskRow
                    active={task.short_id.toUpperCase() === selectedId}
                    agent={agentsById.get(task.agent_id ?? '')}
                    drag={
                      canRank && !byRun && row.group === 'queued'
                        ? {
                            dragging: dragging === task.short_id,
                            onDragEnd: () => setDragging(undefined),
                            onDragStart: () => setDragging(task.short_id),
                            onDrop: (below) => dropOn(row.index, below),
                          }
                        : undefined
                    }
                    group={row.group}
                    orgSlug={orgSlug}
                    task={task}
                  />
                ) : (
                  <TaskSlot />
                )}
              </div>
            )
          })}
        </div>
      </div>
      {counts.data && (
        <div className="border-tertiary text-tertiary shrink-0 border-t py-2 text-center text-xs">
          {footerText(total, byRun ? counts.data.tickets : undefined, byRun)}
        </div>
      )}
      <NewTaskDialog
        isOpen={creating}
        onClose={() => setCreating(false)}
        projectId={projectId}
      />
      {adding && (
        <AddToInitiativeDialog
          // With one row per run, the total is not a number of tickets.
          count={byRun ? undefined : total}
          filters={{ ...params, group_by: undefined }}
          onClose={() => setAdding(false)}
          orgSlug={orgSlug}
        />
      )}
    </>
  )
}

function TaskSlot() {
  return (
    <div className="border-tertiary flex h-18 items-start gap-3 border-b px-4 py-3">
      <Sk h={20} r={4} w={20} />
      <div className="flex flex-1 flex-col gap-2.5 pt-1">
        <Sk line w="70%" />
        <Sk line w="45%" />
      </div>
    </div>
  )
}

function useScrollTop(ref: React.RefObject<HTMLElement | null>) {
  const [top, setTop] = useState(0)
  useEffect(() => {
    const el = ref.current
    if (!el) return
    const onScroll = () => setTop(el.scrollTop)
    el.addEventListener('scroll', onScroll, { passive: true })
    return () => el.removeEventListener('scroll', onScroll)
  }, [ref])
  return top
}

const GROUP_ICONS: Record<InboxGroupId, LucideIcon> = {
  closed: CircleCheck,
  input: Hand,
  paused: Pause,
  queued: Clock,
  running: Loader,
}

function GroupIcon({ id }: { id: InboxGroupId }) {
  const Icon = GROUP_ICONS[id]
  return <Icon aria-hidden className="size-3" />
}

function TaskRow({
  active,
  agent,
  drag,
  group,
  orgSlug,
  task,
}: {
  active: boolean
  agent?: FilterAgent
  drag?: RowDrag
  group: InboxGroupId
  orgSlug: string
  task: TicketListItem
}) {
  const { search } = useLocation()
  const ticketHref = useTicketHref()
  const [over, setOver] = useState<'above' | 'below'>()
  const half = (e: React.DragEvent<HTMLElement>) => {
    const box = e.currentTarget.getBoundingClientRect()
    return e.clientY > box.top + box.height / 2 ? 'below' : 'above'
  }
  const dnd = drag && {
    draggable: true,
    onDragEnd: () => {
      setOver(undefined)
      drag.onDragEnd()
    },
    onDragLeave: () => setOver(undefined),
    onDragOver: (e: React.DragEvent<HTMLElement>) => {
      e.preventDefault()
      e.dataTransfer.dropEffect = 'move'
      setOver(half(e))
    },
    onDragStart: (e: React.DragEvent<HTMLElement>) => {
      e.dataTransfer.effectAllowed = 'move'
      e.dataTransfer.setData('text/plain', task.short_id)
      drag.onDragStart()
    },
    onDrop: (e: React.DragEvent<HTMLElement>) => {
      e.preventDefault()
      setOver(undefined)
      drag.onDrop(half(e) === 'below')
    },
  }
  const trigger = TRIGGERS[task.origin.kind]
  const TriggerIcon = trigger.icon
  const since =
    task.blocked_since ??
    (task.status === 'closed' ? task.closed_at : task.created_at)
  const label =
    task.status === 'running' && task.phase
      ? task.phase[0].toUpperCase() + task.phase.slice(1)
      : statusLabel(task)
  const marked = (field: TaskHighlight['field'], id?: string) =>
    task.highlights?.find(
      (h) => h.field === field && (id === undefined || h.id === id),
    )?.parts
  const agentMatch = marked('agent')
  const projects = task.projects
    .map((p) => ({ ...p, parts: marked('project', p.project_id) }))
    .sort((a, b) => Number(!!b.parts) - Number(!!a.parts))
  return (
    <Link
      aria-current={active ? 'page' : undefined}
      className={cn(
        'flex items-start gap-3 border-b border-tertiary px-4 py-3 transition-colors',
        active ? 'bg-secondary' : 'hover:bg-secondary',
        drag && 'cursor-grab',
        drag?.dragging && 'opacity-50',
        over === 'above' &&
          'shadow-[inset_0_2px_0_var(--border-color-amber-border)]',
        over === 'below' &&
          'shadow-[inset_0_-2px_0_var(--border-color-amber-border)]',
      )}
      to={{ pathname: ticketHref(orgSlug, task.short_id), search }}
      {...dnd}
    >
      <MaybeTooltip
        label={assigneeOf(task, () => agent?.name ?? '') || undefined}
      >
        <span className="mt-px flex shrink-0">
          {task.assignee ? (
            <PersonMark email={task.assignee} />
          ) : isUnassigned(task) ? (
            <span
              aria-hidden
              className="border-secondary text-tertiary flex size-5 items-center justify-center rounded-full border border-dashed"
            >
              <UserRoundX className="size-3" />
            </span>
          ) : agent ? (
            <AgentMark agent={agent} />
          ) : (
            <span
              aria-hidden
              className="bg-tertiary text-secondary flex size-5 items-center justify-center rounded"
            >
              <Bot className="size-3" />
            </span>
          )}
          {task.assignee ? (
            <span className="sr-only">Assigned to {task.assignee}</span>
          ) : isUnassigned(task) ? (
            <span className="sr-only">Unassigned</span>
          ) : (
            agent &&
            !agentMatch && <span className="sr-only">{agent.name}</span>
          )}
        </span>
      </MaybeTooltip>
      <span className="flex min-w-0 flex-1 flex-col gap-1">
        <span className="flex items-baseline gap-2">
          {/* One tooltip per row part: a row-wide one would open with
                the title and avatar tooltips. */}
          <IconTooltip
            label={
              drag ? (
                <>
                  {task.title}
                  <span className="block opacity-70">
                    Drag to change the backlog order
                  </span>
                </>
              ) : (
                task.title
              )
            }
          >
            <span className="min-w-0 flex-1 truncate text-sm font-medium">
              <Marked parts={marked('title')} text={task.title} />
            </span>
          </IconTooltip>
          <RelativeTime
            className="text-tertiary shrink-0 font-mono text-xs"
            tooltip={false}
            value={since}
            variant="narrow"
          />
        </span>
        <span className="text-tertiary flex items-center gap-2 text-xs">
          <span className="shrink-0 font-mono">
            <Marked parts={marked('short_id')} text={task.short_id} />
          </span>
          <AgentActivityIcon activity={task.agent_activity} />
          {label !== GROUP_SAYS[group] && (
            <StatusBadge className="shrink-0 py-0" status={statusKind(task)}>
              {label}
            </StatusBadge>
          )}
          <TypeIcon type={task.type} />
          <PriorityBadge priority={task.priority} />
          <SummaryChips
            className="min-w-0 shrink flex-nowrap overflow-hidden"
            fields={task.summary_fields}
          />
          <DueDate due={task.due_date} />
          {agentMatch && (
            <span className="text-secondary max-w-1/2 shrink-0 truncate">
              <Marked parts={agentMatch} text="" />
            </span>
          )}
          <span className="text-secondary min-w-0 flex-1 truncate font-mono">
            {projects.map((p, i) => (
              <Fragment key={p.project_id}>
                {i > 0 && ', '}
                <ProjectMark icon={task.project_icons?.[p.project_id]} />
                <Marked parts={p.parts} text={p.project_slug} />
              </Fragment>
            ))}
            {task.labels.length > 0 && (
              <span className="text-tertiary">
                {projects.length > 0 && ' · '}
                {task.labels.slice(0, 2).join(', ')}
                {task.labels.length > 2 && ` +${task.labels.length - 2}`}
              </span>
            )}
          </span>
          <IconTooltip label={trigger.label}>
            <span className="flex shrink-0">
              <TriggerIcon aria-hidden className="size-3" />
              <span className="sr-only">{trigger.label}</span>
            </span>
          </IconTooltip>
          <PersonMark email={task.owner} title={task.owner} />
          <span className="sr-only">Owned by {task.owner}</span>
        </span>
      </span>
    </Link>
  )
}

/**
 * The people who have or own the tasks seen so far, so that the Assignee
 * and Owner lists keep them when a filter hides their tasks. The API has
 * no list of them.
 */
function useSeenAssignees(
  tasks: TicketListItem[],
  assignees: string[],
  owners: string[],
) {
  const [seen, setSeen] = useState<string[]>([])
  useEffect(() => {
    const next = new Set(seen)
    for (const t of tasks) {
      next.add(t.owner)
      if (t.assignee_kind === 'person' && t.assignee) next.add(t.assignee)
    }
    for (const a of [...assignees, ...owners]) if (a !== ME) next.add(a)
    if (next.size > seen.length) setSeen([...next].sort())
  }, [assignees, owners, seen, tasks])
  return seen
}
