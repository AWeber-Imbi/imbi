import { type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  Box,
  ChevronRight,
  ExternalLink,
  GitPullRequest,
  Link2,
  Trash2,
} from 'lucide-react'

import {
  addTicketLink,
  listTickets,
  removeTicketLink,
  setTicketDependency,
  setTicketParent,
  setTicketProject,
} from '@/api/endpoints'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import {
  Dialog,
  DialogContent,
  DialogDescription,
  DialogHeader,
  DialogTitle,
} from '@/components/ui/dialog'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import { useAuth } from '@/hooks/useAuth'
import { useDebouncedValue } from '@/hooks/useDebouncedValue'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { cn, sanitizeHttpUrl } from '@/lib/utils'
import type { Ticket, TicketRelated } from '@/types'

import { useAgentList } from './agentQueries'
import { ticketsPath } from './agentsNav'
import { assigneeOf, statusKind, statusLabel } from './taskEvents'
import {
  errorMessage,
  useTicketLinkMutation,
  useTicketLinks,
  useTicketProjects,
  useTicketRelationMutation,
  useTicketRelations,
} from './taskQueries'

/**
 * The kinds of a relation, as this task reads them. One dependency row
 * reads two ways: "this task requires T-5" is "this task is blocked by
 * T-5". `parent` moves this task under the other task.
 */
const KINDS = {
  blocked_by: { label: 'Blocked by', requires: true },
  blocks: { label: 'Blocks', requires: false },
  parent: { label: 'Parent', requires: false },
  required_by: { label: 'Required by', requires: false },
  requires: { label: 'Requires', requires: true },
} as const

type LinkKind = keyof typeof KINDS

const LINK_KINDS: LinkKind[] = [
  'requires',
  'required_by',
  'blocks',
  'blocked_by',
  'parent',
]

interface Row {
  alias: string
  kind: string
  /** The dependency `[dependent, prerequisite]`, or `parent`. */
  link?: 'parent' | [string, string]
  task: TicketRelated
  tone: 'accent' | 'info' | 'neutral'
}

/** The projects of the task. */
export function AssociatedProjectsTab({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const projects = useTicketProjects(orgSlug, task.short_id)
  const [open, setOpen] = useState(false)
  const unlink = useTicketRelationMutation(orgSlug, (projectId: string) =>
    setTicketProject(orgSlug, task.short_id, projectId, false),
  )
  // An archived task is sealed: its projects cannot change.
  const editable = canManage && !task.log_archived_at
  return (
    <div>
      <PanelHeader
        action={
          editable && (
            <Button onClick={() => setOpen(true)} size="sm" variant="outline">
              Link project
            </Button>
          )
        }
      >
        Projects this ticket reads from or writes to
      </PanelHeader>
      {(projects.error ?? unlink.error) && (
        <p className="text-danger px-6 py-3 text-sm" role="alert">
          {errorMessage((projects.error ?? unlink.error)!)}
        </p>
      )}
      <ul aria-label="Associated projects">
        {(projects.data ?? []).map((p) => (
          <li
            className={cn(
              'border-tertiary relative flex items-center gap-4 border-b px-6 py-3',
              p.available && 'hover:bg-secondary transition-colors',
            )}
            key={p.project_id}
          >
            {p.available && (
              <Link
                aria-label={`Open project ${p.project_slug}`}
                className="focus-visible:ring-ring absolute inset-0 focus-visible:ring-2 focus-visible:outline-none"
                to={projectPath({ id: p.project_id, slug: p.project_slug })}
              />
            )}
            <Box className="text-tertiary size-4 shrink-0" />
            <span
              className={cn(
                'max-w-72 min-w-44 truncate text-sm font-medium',
                !p.available && 'text-tertiary',
              )}
            >
              {p.name ?? p.project_slug}
            </span>
            <span className="text-tertiary min-w-0 flex-1 truncate font-mono text-xs">
              {p.project_slug}
            </span>
            {!p.available && (
              <span className="text-tertiary text-xs">No longer available</span>
            )}
            {editable && (
              <button
                aria-label={`Remove project ${p.project_slug}`}
                className="text-tertiary hover:text-danger relative z-10 flex size-8 shrink-0 items-center justify-center rounded-md transition-colors"
                disabled={unlink.isPending}
                onClick={() => unlink.mutate(p.project_id)}
                title="Remove project"
                type="button"
              >
                <Trash2 className="size-3.5" />
              </button>
            )}
            {p.available ? (
              <ChevronRight className="text-tertiary size-4 shrink-0" />
            ) : (
              <span className="size-4 shrink-0" />
            )}
          </li>
        ))}
      </ul>
      {projects.data?.length === 0 && (
        <p className="text-tertiary px-6 py-10 text-center text-sm">
          No associated projects.
        </p>
      )}
      {open && (
        <LinkProjectDialog
          exclude={new Set((projects.data ?? []).map((p) => p.project_id))}
          onClose={() => setOpen(false)}
          orgSlug={orgSlug}
          shortId={task.short_id}
        />
      )}
    </div>
  )
}

/** Pick a project of the org and associate it (design: "Link project"). */
export function LinkProjectDialog({
  exclude,
  onClose,
  orgSlug,
  shortId,
}: {
  exclude: Set<string>
  onClose: () => void
  orgSlug: string
  shortId: string
}) {
  const [text, setText] = useState('')
  const [pick, setPick] = useState<null | string>(null)
  const { projectsById } = useProjectsSlimMap(orgSlug)
  const link = useTicketRelationMutation(orgSlug, (projectId: string) =>
    setTicketProject(orgSlug, shortId, projectId, true),
  )
  const q = text.trim().toLowerCase()
  const results = [...projectsById.values()]
    .filter((p) => !exclude.has(p.id))
    .filter(
      (p) =>
        !q || `${p.name} ${p.slug} ${p.team.name}`.toLowerCase().includes(q),
    )
    .sort((a, b) => a.name.localeCompare(b.name))
  const picked = pick ? projectsById.get(pick) : undefined
  return (
    <Dialog onOpenChange={(o) => !o && onClose()} open>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>Link project</DialogTitle>
          <DialogDescription>
            Pick a project this ticket touches.
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-4 p-6">
          <Input
            aria-label="Search projects"
            onChange={(e) => setText(e.target.value)}
            placeholder="Search projects by name or team"
            value={text}
          />
          <ul
            aria-label="Projects"
            className="border-tertiary max-h-80 overflow-y-auto rounded-md border"
          >
            {results.map((p) => (
              <li
                className="border-tertiary border-b last:border-b-0"
                key={p.id}
              >
                <button
                  aria-pressed={pick === p.id}
                  className={cn(
                    'flex w-full items-center gap-3 px-4 py-3 text-left transition-colors',
                    pick === p.id ? 'bg-amber-bg' : 'hover:bg-secondary',
                  )}
                  onClick={() => setPick(pick === p.id ? null : p.id)}
                  type="button"
                >
                  <Box className="text-tertiary size-4 shrink-0" />
                  <span className="min-w-0 flex-1 truncate text-sm font-medium">
                    {p.name}
                  </span>
                  <span className="text-tertiary text-xs whitespace-nowrap">
                    {p.team.name}
                  </span>
                </button>
              </li>
            ))}
            {results.length === 0 && (
              <li className="text-tertiary px-4 py-8 text-center text-sm">
                No projects match that search.
              </li>
            )}
          </ul>
          {link.error && (
            <p className="text-danger text-sm" role="alert">
              {errorMessage(link.error)}
            </p>
          )}
          <div className="flex items-center justify-end gap-3">
            <span className="text-secondary text-sm">
              {picked ? `Linking ${picked.name}` : 'Choose a project to link'}
            </span>
            <Button
              disabled={!pick || link.isPending}
              onClick={() => link.mutate(pick!, { onSuccess: onClose })}
            >
              <Link2 className="mr-2 size-4" />
              Link project
            </Button>
          </div>
        </div>
      </DialogContent>
    </Dialog>
  )
}

/**
 * Pick a task and the relation, then link it (design: "Link task").
 * `exclude` blocks the dependency kinds only: a task that is a
 * dependency can also be the parent.
 */
export function LinkTaskDialog({
  exclude,
  kinds = LINK_KINDS,
  onClose,
  orgSlug,
  shortId,
}: {
  exclude: Set<string>
  kinds?: LinkKind[]
  onClose: () => void
  orgSlug: string
  shortId: string
}) {
  const [text, setText] = useState('')
  const q = useDebouncedValue(text.trim(), 250)
  const [pick, setPick] = useState<null | string>(null)
  const [kind, setKind] = useState<LinkKind>(kinds[0])
  const [gates, setGates] = useState(false)
  const { data: agents } = useAgentList(orgSlug)
  const nameOf = (id: string) => agents?.find((a) => a.id === id)?.name ?? ''
  const found = useQuery({
    queryFn: ({ signal }) =>
      listTickets(orgSlug, { limit: 20, q: q || undefined }, signal),
    queryKey: queryKeys.tickets(orgSlug, { link: q }),
  })
  const link = useTicketRelationMutation(orgSlug, (other: string) =>
    kind === 'parent'
      ? setTicketParent(orgSlug, shortId, other)
      : KINDS[kind].requires
        ? setTicketDependency(orgSlug, shortId, other, true, gates)
        : setTicketDependency(orgSlug, other, shortId, true, gates),
  )
  const results = (found.data ?? []).filter((t) => t.short_id !== shortId)
  const blocked = (k: LinkKind) =>
    !pick || (k !== 'parent' && exclude.has(pick))
  return (
    <Dialog onOpenChange={(o) => !o && onClose()} open>
      <DialogContent className="max-w-3xl">
        <DialogHeader>
          <DialogTitle>Link ticket</DialogTitle>
          <DialogDescription>
            Choose the ticket, then set the relationship.
          </DialogDescription>
        </DialogHeader>
        <div className="flex flex-col gap-4 p-6">
          <Input
            aria-label="Search tickets"
            onChange={(e) => setText(e.target.value)}
            placeholder="Search tickets by id, title, project, or agent"
            value={text}
          />
          <ul
            aria-label="Tickets"
            className="border-tertiary max-h-80 overflow-y-auto rounded-md border"
          >
            {results.map((t) => (
              <li
                className="border-tertiary border-b last:border-b-0"
                key={t.id}
              >
                <button
                  aria-pressed={pick === t.short_id}
                  className={cn(
                    'flex w-full items-center gap-3 px-4 py-3 text-left transition-colors',
                    pick === t.short_id ? 'bg-amber-bg' : 'hover:bg-secondary',
                  )}
                  onClick={() => {
                    setPick(pick === t.short_id ? null : t.short_id)
                    if (exclude.has(t.short_id)) setKind('parent')
                  }}
                  type="button"
                >
                  <span className="text-tertiary shrink-0 font-mono text-xs tabular-nums">
                    {t.short_id}
                  </span>
                  <span className="min-w-0 flex-1 truncate text-sm">
                    {t.title}
                  </span>
                  <span className="text-tertiary text-xs whitespace-nowrap">
                    {assigneeOf(t, nameOf)}
                  </span>
                  <StatusBadge status={statusKind(t)}>
                    {statusLabel(t)}
                  </StatusBadge>
                </button>
              </li>
            ))}
            {found.data && results.length === 0 && (
              <li className="text-tertiary px-4 py-8 text-center text-sm">
                No tickets match that search.
              </li>
            )}
          </ul>
          <div
            className={cn(
              'flex flex-col gap-2 transition-opacity',
              !pick && 'opacity-45',
            )}
          >
            <span className="text-overline text-tertiary uppercase">
              Relationship
            </span>
            <SegmentedControl
              ariaLabel="Relationship"
              className="self-start"
              onValueChange={(v) => setKind(v as LinkKind)}
              value={kind}
            >
              {kinds.map((k) => (
                <SegmentedControlItem disabled={blocked(k)} key={k} value={k}>
                  {KINDS[k].label}
                </SegmentedControlItem>
              ))}
            </SegmentedControl>
            <p className="text-secondary text-sm">
              {pick
                ? linkHint(shortId, pick, kind)
                : 'Choose a ticket above, then set the relationship.'}
            </p>
            {kind !== 'parent' && (
              <label className="text-secondary flex items-center gap-2 text-sm">
                <Checkbox
                  checked={gates}
                  disabled={!pick}
                  onCheckedChange={(c) => setGates(c === true)}
                />
                Gating: hold the dependent until the prerequisite is done
              </label>
            )}
          </div>
          {link.error && (
            <p className="text-danger text-sm" role="alert">
              {errorMessage(link.error)}
            </p>
          )}
          <Button
            className="self-end"
            disabled={blocked(kind) || link.isPending}
            onClick={() => link.mutate(pick!, { onSuccess: onClose })}
          >
            <Link2 className="mr-2 size-4" />
            Link
          </Button>
        </div>
      </DialogContent>
    </Dialog>
  )
}

export function PanelHeader({
  action,
  children,
}: {
  action: ReactNode
  children: ReactNode
}) {
  return (
    <div className="border-tertiary flex items-center gap-3 border-b px-6 py-3">
      <span className="text-tertiary text-xs">{children}</span>
      <span className="ml-auto">{action}</span>
    </div>
  )
}

/** Requires, required by, parent, children, and tree of the task. */
export function RelatedTasksTab({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const { user } = useAuth()
  // The API lets the owner move the task without ticket:manage.
  const canMove = canManage || (!!user?.email && user.email === task.owner)
  const relations = useTicketRelations(orgSlug, task.short_id)
  const { data: agents } = useAgentList(orgSlug)
  const nameOf = (id: string) => agents?.find((a) => a.id === id)?.name ?? ''
  const [open, setOpen] = useState(false)
  const unlink = useTicketRelationMutation(
    orgSlug,
    (link: NonNullable<Row['link']>) =>
      link === 'parent'
        ? setTicketParent(orgSlug, task.short_id, null)
        : setTicketDependency(orgSlug, link[0], link[1], false),
  )
  const r = relations.data
  const rows: Row[] = r
    ? [
        ...r.requires.map((t) => ({
          alias: t.gates ? 'gated by' : 'blocked by',
          kind: 'Requires',
          link: [task.short_id, t.short_id] as [string, string],
          task: t,
          tone: 'info' as const,
        })),
        ...r.required_by.map((t) => ({
          alias: t.gates ? 'gates' : 'blocks',
          kind: 'Required by',
          link: [t.short_id, task.short_id] as [string, string],
          task: t,
          tone: 'neutral' as const,
        })),
        ...(r.parent ? [r.parent] : []).map((t) => ({
          alias: 'tree',
          kind: 'Parent',
          link: 'parent' as const,
          task: t,
          tone: 'accent' as const,
        })),
        ...r.children.map((t) => ({
          alias: 'tree',
          kind: 'Child',
          task: t,
          tone: 'accent' as const,
        })),
      ]
    : []
  // The gating prerequisites that hold a held ticket.
  const holding =
    task.status === 'held'
      ? (r?.requires ?? []).filter(
          (t) =>
            t.gates &&
            !(t.status === 'closed' && t.outcome?.startsWith('done_')),
        )
      : []
  const linked = new Set([
    task.short_id,
    ...(r?.requires ?? []).map((t) => t.short_id),
    ...(r?.required_by ?? []).map((t) => t.short_id),
  ])
  return (
    <div>
      <PanelHeader
        action={
          canMove && (
            <Button onClick={() => setOpen(true)} size="sm" variant="outline">
              Link ticket
            </Button>
          )
        }
      >
        Tickets this one requires or is required by, and its tree
      </PanelHeader>
      {r && r.tree.tickets > 1 && (
        <p className="border-tertiary text-secondary border-b px-6 py-3 text-xs">
          Tree of{' '}
          <Link
            className="font-mono"
            to={ticketsPath(orgSlug, r.tree.root_short_id)}
          >
            {r.tree.root_short_id}
          </Link>{' '}
          {r.tree.root_title}: {r.tree.open} of {r.tree.tickets} tickets open
        </p>
      )}
      {holding.length > 0 && (
        <p className="border-tertiary text-secondary border-b px-6 py-3 text-xs">
          Held: waiting on{' '}
          {holding.map((t, i) => (
            <span key={t.short_id}>
              {i > 0 && ', '}
              <Link className="font-mono" to={ticketsPath(orgSlug, t.short_id)}>
                {t.short_id}
              </Link>
            </span>
          ))}
        </p>
      )}
      {relations.error && (
        <p className="text-danger px-6 py-3 text-sm" role="alert">
          {errorMessage(relations.error)}
        </p>
      )}
      {unlink.error && (
        <p className="text-danger px-6 py-3 text-sm" role="alert">
          {errorMessage(unlink.error)}
        </p>
      )}
      <ul aria-label="Related tickets">
        {rows.map((row) => (
          <li
            className="border-tertiary hover:bg-secondary flex items-center gap-4 border-b px-6 py-3"
            key={`${row.kind}-${row.task.short_id}`}
          >
            <span className="flex w-44 shrink-0 items-center gap-1.5">
              <Badge variant={row.tone}>{row.kind}</Badge>
              <span className="text-tertiary text-xs">{row.alias}</span>
            </span>
            <Link
              className="flex min-w-0 flex-1 items-center gap-4"
              to={ticketsPath(orgSlug, row.task.short_id)}
            >
              <span className="text-tertiary shrink-0 font-mono text-xs tabular-nums">
                {row.task.short_id}
              </span>
              <span
                className="min-w-0 flex-1 truncate text-sm"
                title={row.task.title}
              >
                {row.task.title}
              </span>
              <span className="text-tertiary text-xs whitespace-nowrap">
                {assigneeOf(row.task, nameOf)}
              </span>
              <StatusBadge status={statusKind(row.task)}>
                {statusLabel(row.task)}
              </StatusBadge>
              <RelativeTime
                className="text-tertiary w-20 text-right font-mono text-xs whitespace-nowrap"
                tooltip={false}
                value={row.task.created_at}
              />
            </Link>
            {row.link && (row.link === 'parent' ? canMove : canManage) ? (
              <button
                aria-label={`Remove ${row.kind.toLowerCase()} ${row.task.short_id}`}
                className="text-tertiary hover:text-danger flex size-8 shrink-0 items-center justify-center rounded-md transition-colors"
                disabled={unlink.isPending}
                onClick={() => unlink.mutate(row.link!)}
                title="Remove link"
                type="button"
              >
                <Trash2 className="size-3.5" />
              </button>
            ) : (
              canMove && <span className="size-8 shrink-0" />
            )}
          </li>
        ))}
      </ul>
      {r && rows.length === 0 && (
        <p className="text-tertiary px-6 py-10 text-center text-sm">
          No related tickets.
        </p>
      )}
      {open && (
        <LinkTaskDialog
          exclude={linked}
          kinds={canManage ? LINK_KINDS : ['parent']}
          onClose={() => setOpen(false)}
          orgSlug={orgSlug}
          shortId={task.short_id}
        />
      )}
    </div>
  )
}

/**
 * The links of a ticket: pull requests that an agent opened, and
 * reference URLs that people add. The links of its descendants are
 * listed too, marked with the descendant; only the ticket's own links
 * can be removed here.
 */
export function TicketLinksTab({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const links = useTicketLinks(orgSlug, task.short_id)
  const [url, setUrl] = useState('')
  const [title, setTitle] = useState('')
  const add = useTicketLinkMutation(orgSlug, () =>
    addTicketLink(orgSlug, task.short_id, {
      kind: 'reference',
      title: title.trim() || null,
      url: url.trim(),
    }),
  )
  const remove = useTicketLinkMutation(orgSlug, (linkUrl: string) =>
    removeTicketLink(orgSlug, task.short_id, linkUrl),
  )
  // An archived task is sealed: its links cannot change.
  const editable = canManage && !task.log_archived_at
  const error = links.error ?? add.error ?? remove.error
  return (
    <div>
      <PanelHeader action={null}>
        Pull requests and reference URLs for this ticket and its child tickets
      </PanelHeader>
      {editable && (
        <form
          className="border-tertiary flex items-center gap-2 border-b px-6 py-3"
          onSubmit={(e) => {
            e.preventDefault()
            add.mutate(undefined, {
              onSuccess: () => {
                setUrl('')
                setTitle('')
              },
            })
          }}
        >
          <Input
            aria-label="URL"
            className="h-8 flex-1"
            disabled={add.isPending}
            onChange={(e) => setUrl(e.target.value)}
            pattern="https?://\S+"
            placeholder="https://…"
            required
            type="url"
            value={url}
          />
          <Input
            aria-label="Title"
            className="h-8 w-48"
            disabled={add.isPending}
            maxLength={200}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="Title (optional)"
            value={title}
          />
          <Button
            disabled={add.isPending}
            size="sm"
            type="submit"
            variant="outline"
          >
            Add link
          </Button>
        </form>
      )}
      {error && (
        <p className="text-danger px-6 py-3 text-sm" role="alert">
          {errorMessage(error)}
        </p>
      )}
      <ul aria-label="Links">
        {(links.data ?? []).map((l) => {
          const Icon = l.kind === 'pull_request' ? GitPullRequest : Link2
          const href = sanitizeHttpUrl(l.url)
          return (
            <li
              className="border-tertiary flex items-center gap-4 border-b px-6 py-3"
              key={l.url}
            >
              <Icon className="text-tertiary size-4 shrink-0" />
              {href ? (
                <a
                  className="min-w-0 flex-1 truncate text-sm font-medium hover:underline"
                  href={href}
                  rel="noopener noreferrer"
                  target="_blank"
                  title={l.url}
                >
                  {l.title ?? l.url}
                </a>
              ) : (
                <span className="min-w-0 flex-1 truncate text-sm">
                  {l.title ?? l.url}
                </span>
              )}
              <span className="text-tertiary shrink-0 text-xs">
                {l.via && (
                  <>
                    via{' '}
                    <Link
                      className="font-mono hover:underline"
                      to={ticketsPath(orgSlug, l.via)}
                    >
                      {l.via}
                    </Link>{' '}
                    ·{' '}
                  </>
                )}
                {l.added_by_kind === 'agent' ? 'Agent' : l.added_by} ·{' '}
                <RelativeTime value={l.added_at} />
              </span>
              <ExternalLink className="text-tertiary size-3.5 shrink-0" />
              {editable && !l.via && (
                <button
                  aria-label={`Remove link ${l.title ?? l.url}`}
                  className="text-tertiary hover:text-danger flex size-8 shrink-0 items-center justify-center rounded-md transition-colors"
                  disabled={remove.isPending}
                  onClick={() => remove.mutate(l.url)}
                  title="Remove link"
                  type="button"
                >
                  <Trash2 className="size-3.5" />
                </button>
              )}
            </li>
          )
        })}
      </ul>
      {links.data?.length === 0 && (
        <p className="text-tertiary px-6 py-10 text-center text-sm">
          No links.
        </p>
      )}
    </div>
  )
}

/** "T-1 requires T-5 · T-5 blocks T-1", for the chosen kind. */
function linkHint(shortId: string, other: string, kind: LinkKind): string {
  if (kind === 'parent') return `${shortId} moves under ${other}`
  const [dependent, prerequisite] = KINDS[kind].requires
    ? [shortId, other]
    : [other, shortId]
  return `${dependent} requires ${prerequisite} · ${prerequisite} blocks ${dependent}`
}
