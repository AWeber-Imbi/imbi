import { type ReactNode, useState } from 'react'

import { Link } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  Box,
  ChevronRight,
  ExternalLink,
  GitBranch,
  GitPullRequest,
  Link2,
  type LucideIcon,
  ShieldAlert,
  Ticket as TicketIcon,
  Unlink,
} from 'lucide-react'

import { ApiError } from '@/api/client'
import {
  addTicketLink,
  getTicket,
  type ProjectListItem,
  removeTicketLink,
  setTicketDependency,
  setTicketParent,
  setTicketProject,
} from '@/api/endpoints'
import { PullRequestStateBadge } from '@/components/PullRequestStateBadge'
import { Badge, type BadgeProps } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { Checkbox } from '@/components/ui/checkbox'
import { Input } from '@/components/ui/input'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { StatusBadge } from '@/components/ui/status-badge'
import { IconTooltip } from '@/components/ui/tooltip'
import { useAuth } from '@/hooks/useAuth'
import { useDebouncedValue } from '@/hooks/useDebouncedValue'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import { useUrlParam } from '@/hooks/useUrlParam'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { cn, sanitizeHttpUrl } from '@/lib/utils'
import type {
  ListedTicketLink,
  Ticket,
  TicketLink,
  TicketProject,
  TicketRelated,
  TicketRelations,
} from '@/types'

import { useAgentList } from './agentQueries'
import { useTicketHref } from './agentsNav'
import { assigneeOf, statusKind, statusLabel } from './taskEvents'
import {
  errorMessage,
  useTicketLinkMutation,
  useTicketLinks,
  useTicketProjects,
  useTicketRelationMutation,
  useTicketRelations,
} from './taskQueries'
import { matchRanges } from './taskSearch'
import {
  linkHost,
  linkTarget,
  pullRequestRepo,
  type ReferenceKind,
  referenceKind,
} from './ticketLinkTarget'

/** The relations of a ticket, as its badges name them. */
const RELATIONS = {
  child: 'Child',
  parent: 'Parent',
  required_by: 'Required by',
  requires: 'Requires',
} as const

const FILTERS = {
  all: 'All',
  projects: 'Projects',
  prs: 'Pull requests',
  refs: 'References',
  tickets: 'Tickets',
} as const

const REFERENCES: Record<
  ReferenceKind,
  { className?: string; icon: LucideIcon; label?: string }
> = {
  advisory: {
    className: 'bg-danger text-danger',
    icon: ShieldAlert,
    label: 'Security advisory',
  },
  other: { icon: Link2 },
  repository: { icon: GitBranch, label: 'Repository' },
}

/** The project matches that the add field shows. */
const MATCHES = 5

type Filter = keyof typeof FILTERS

type Relation = keyof typeof RELATIONS

interface TicketRow {
  kind: Relation
  task: TicketRelated
  tone: BadgeProps['variant']
  /** Removes the relation; absent when the caller may not. */
  unlink?: () => Promise<unknown>
}

/**
 * Everything that a ticket links to: its projects, its related tickets,
 * and the pull requests and reference URLs of the ticket and of its
 * descendants. One field adds each type.
 */
export function TicketLinksTab({
  orgSlug,
  task,
}: {
  orgSlug: string
  task: Ticket
}) {
  const canManage = useHasPermission('ticket:manage', orgSlug)
  const { user } = useAuth()
  // The API lets the owner move the ticket without ticket:manage.
  const canMove = canManage || (!!user?.email && user.email === task.owner)
  // An archived ticket is sealed: its projects and links cannot change.
  const editable = canManage && !task.log_archived_at
  const projects = useTicketProjects(orgSlug, task.short_id)
  const relations = useTicketRelations(orgSlug, task.short_id)
  const links = useTicketLinks(orgSlug, task.short_id)
  const { data: agents } = useAgentList(orgSlug)
  const nameOf = (id: string) => agents?.find((a) => a.id === id)?.name ?? ''
  const [filter, setFilter] = useUrlParam<Filter>(
    'show',
    'all',
    Object.keys(FILTERS) as Filter[],
  )
  const unlink = useTicketRelationMutation(
    orgSlug,
    (remove: () => Promise<unknown>) => remove(),
  )
  const removeLink = useTicketLinkMutation(orgSlug, (l: TicketLink) =>
    removeTicketLink(orgSlug, l.via ?? task.short_id, l.url),
  )
  const r = relations.data
  const tickets = r
    ? ticketRows(orgSlug, task.short_id, r, canManage, canMove)
    : []
  const prs = (links.data ?? []).filter((l) => l.kind === 'pull_request')
  const refs = (links.data ?? []).filter((l) => l.kind !== 'pull_request')
  const counts: Record<Filter, number> = {
    all:
      (projects.data?.length ?? 0) + tickets.length + prs.length + refs.length,
    projects: projects.data?.length ?? 0,
    prs: prs.length,
    refs: refs.length,
    tickets: tickets.length,
  }
  const shows = (group: Filter) =>
    counts[group] > 0 && (filter === 'all' || filter === group)
  const errors = [
    projects.error,
    relations.error,
    links.error,
    unlink.error,
    removeLink.error,
  ].filter((e) => e !== null)
  const loaded = projects.data && relations.data && links.data
  const linkRow = (l: ListedTicketLink) => (
    <UrlRow
      key={l.url}
      link={l}
      onRemove={editable ? () => removeLink.mutate(l) : undefined}
      orgSlug={orgSlug}
      pending={removeLink.isPending}
    />
  )
  return (
    <div className="bg-tertiary flex min-h-full flex-col gap-5 p-6">
      <p className="text-secondary text-sm">
        Projects, tickets, pull requests and reference URLs for this ticket and
        its child tickets.
      </p>
      {canMove && (
        <AddLinkBar
          canManage={canManage}
          editable={editable}
          nameOf={nameOf}
          orgSlug={orgSlug}
          projects={projects.data}
          shortId={task.short_id}
          tickets={tickets}
        />
      )}
      {errors.map((e, i) => (
        <p className="text-danger text-sm" key={i} role="alert">
          {errorMessage(e)}
        </p>
      ))}
      <div className="flex flex-wrap items-center justify-between gap-3">
        <SegmentedControl
          ariaLabel="Filter links by type"
          className="flex-wrap"
          onValueChange={(v) => setFilter(v as Filter)}
          value={filter}
        >
          {(['all', 'projects', 'tickets', 'prs', 'refs'] as const).map((f) => (
            <SegmentedControlItem key={f} value={f}>
              {FILTERS[f]} <span className="font-mono">{counts[f]}</span>
            </SegmentedControlItem>
          ))}
        </SegmentedControl>
        <span className="text-secondary text-xs">
          Includes links from child tickets
        </span>
      </div>
      {shows('projects') && (
        <LinkGroup
          count={counts.projects}
          note="Projects this ticket reads from or writes to"
          title="Projects"
        >
          {projects.data?.map((p) => (
            <ProjectRow
              key={p.project_id}
              onRemove={
                editable
                  ? () =>
                      unlink.mutate(() =>
                        setTicketProject(
                          orgSlug,
                          task.short_id,
                          p.project_id,
                          false,
                        ),
                      )
                  : undefined
              }
              pending={unlink.isPending}
              project={p}
            />
          ))}
        </LinkGroup>
      )}
      {shows('tickets') && r && (
        <LinkGroup
          aside={<TreeState orgSlug={orgSlug} relations={r} />}
          count={counts.tickets}
          note="Tickets this one requires or is required by, and its tree"
          title="Tickets"
        >
          {task.status === 'held' && (
            <HeldBy orgSlug={orgSlug} requires={r.requires} />
          )}
          {tickets.map((row) => (
            <RelatedRow
              key={`${row.kind}-${row.task.short_id}`}
              nameOf={nameOf}
              onRemove={row.unlink && (() => unlink.mutate(row.unlink!))}
              orgSlug={orgSlug}
              pending={unlink.isPending}
              row={row}
            />
          ))}
        </LinkGroup>
      )}
      {shows('prs') && (
        <LinkGroup
          count={counts.prs}
          note="Opened by this ticket or its child tickets"
          title="Pull requests"
        >
          {prs.map(linkRow)}
        </LinkGroup>
      )}
      {shows('refs') && (
        <LinkGroup
          count={counts.refs}
          note="Repositories, advisories and other URLs"
          title="References"
        >
          {refs.map(linkRow)}
        </LinkGroup>
      )}
      {loaded && counts[filter] === 0 && (
        <p className="text-secondary py-10 text-center text-sm">
          {filter === 'all'
            ? 'No links.'
            : `No ${FILTERS[filter].toLowerCase()}.`}
        </p>
      )}
    </div>
  )
}

/** Who added a link, and when. */
function AddedBy({
  at,
  by,
  kind,
}: {
  at: null | string | undefined
  by: null | string | undefined
  kind: null | string | undefined
}) {
  if (!at) return null
  return (
    <>
      <span className="truncate">{kind === 'agent' ? 'Agent' : by}</span>
      <span className="shrink-0 whitespace-pre">
        {' · '}
        <RelativeTime value={at} />
      </span>
    </>
  )
}

function AddHint() {
  return (
    <div className="text-secondary flex flex-wrap gap-x-4 gap-y-1.5 text-xs">
      <span>The type is detected as you type:</span>
      <span>
        <span className="text-primary font-mono">https://…</span> reference or
        pull request
      </span>
      <span>
        <span className="text-primary font-mono">CSLEAD-…</span> ticket
      </span>
      <span>
        <span className="text-primary font-mono">slug</span> project
      </span>
    </div>
  )
}

/** One field for each type of link: the text decides the type. */
function AddLinkBar({
  canManage,
  editable,
  nameOf,
  orgSlug,
  projects,
  shortId,
  tickets,
}: {
  canManage: boolean
  editable: boolean
  nameOf: (id: string) => string
  orgSlug: string
  projects: TicketProject[] | undefined
  shortId: string
  tickets: TicketRow[]
}) {
  const [text, setText] = useState('')
  const [title, setTitle] = useState('')
  const [pick, setPick] = useState<null | string>(null)
  const [chosen, setChosen] = useState<null | Relation>(null)
  const [gates, setGates] = useState(false)
  const target = linkTarget(text)
  const ticketId = target?.kind === 'ticket' ? target.shortId : ''
  const lookup = useDebouncedValue(ticketId, 250)
  const found = useQuery({
    enabled: !!lookup && lookup === ticketId && lookup !== shortId,
    queryFn: ({ signal }) => getTicket(orgSlug, lookup, signal),
    queryKey: queryKeys.ticket(orgSlug, lookup),
    retry: (count, error) =>
      !(error instanceof ApiError && error.status === 404) && count < 2,
  })
  const { isError, isFetching, projectsById, refetch } = useProjectsSlimMap(
    editable && target?.kind === 'project' ? orgSlug : '',
  )
  const retarget = (value: string) => {
    setText(value)
    setPick(null)
    setChosen(null)
    setGates(false)
  }
  const addUrl = useTicketLinkMutation(orgSlug, (add: () => Promise<unknown>) =>
    add(),
  )
  const relate = useTicketRelationMutation(
    orgSlug,
    (add: () => Promise<unknown>) => add(),
  )
  const pending = addUrl.isPending || relate.isPending
  const error = addUrl.error ?? relate.error

  // The cache has this ticket, so the disabled query can return it.
  const other =
    ticketId && ticketId !== shortId && found.data?.short_id === ticketId
      ? found.data
      : null
  const linkedAs = tickets.filter((t) => t.task.short_id === ticketId)
  const blocked = (k: Relation) =>
    !other ||
    (k !== 'parent' && !canManage) ||
    linkedAs.some((t) => isTree(t.kind) === isTree(k))
  // The owner without ticket:manage can only move the ticket.
  const relation = canManage ? chosen : 'parent'

  const matches =
    target?.kind === 'project' ? matchProjects(projectsById, target.q) : []
  const project = matches.find((p) => p.id === pick) ?? matches[0]
  const isLinked = (id: string) => !!projects?.some((p) => p.project_id === id)

  /** The change that the form makes; null when it is not allowed yet. */
  const change = (): (() => Promise<unknown>) | null => {
    if (target?.kind === 'ticket') {
      if (!relation || blocked(relation)) return null
      if (relation === 'parent')
        return () => setTicketParent(orgSlug, shortId, ticketId)
      const [dependent, prerequisite] =
        relation === 'requires' ? [shortId, ticketId] : [ticketId, shortId]
      return () =>
        setTicketDependency(orgSlug, dependent, prerequisite, true, gates)
    }
    if (!target || !editable) return null
    if (target.kind === 'url')
      return () =>
        addTicketLink(orgSlug, shortId, {
          kind: target.link,
          title: title.trim() || null,
          url: target.url,
        })
    if (!projects || !project || isLinked(project.id)) return null
    return () => setTicketProject(orgSlug, shortId, project.id, true)
  }
  const add = change()
  const lookupMessage = () => {
    if (ticketId === shortId) return 'A ticket cannot link to itself.'
    if (!found.error || lookup !== ticketId) return `Looking for ${ticketId}…`
    return found.error instanceof ApiError && found.error.status === 404
      ? `No ticket ${ticketId} in this organization.`
      : errorMessage(found.error)
  }

  return (
    <form
      className="border-tertiary bg-primary flex flex-col gap-2.5 rounded-xl border p-4"
      onSubmit={(e) => {
        e.preventDefault()
        if (!add || pending) return
        const mutation = target?.kind === 'url' ? addUrl : relate
        mutation.mutate(add, {
          onSuccess: () => {
            retarget('')
            setTitle('')
          },
        })
      }}
    >
      <div className="flex flex-wrap items-center gap-2.5">
        <Input
          aria-label="Link to add"
          className={cn(
            'min-w-0 flex-[999_1_420px]',
            target && target.kind !== 'url' && 'font-mono',
          )}
          disabled={pending}
          onChange={(e) => {
            retarget(e.target.value)
            addUrl.reset()
            relate.reset()
          }}
          placeholder="Paste a URL, a ticket ID like CSLEAD-12, or a project slug"
          value={text}
        />
        {(!target || target.kind === 'url') && (
          <Input
            aria-label="Title (optional)"
            className="flex-[1_1_220px]"
            disabled={pending}
            maxLength={200}
            onChange={(e) => setTitle(e.target.value)}
            placeholder="Title (optional)"
            value={title}
          />
        )}
        <Button disabled={!add || pending} type="submit">
          {target?.kind === 'ticket'
            ? 'Link ticket'
            : target?.kind === 'project'
              ? 'Link project'
              : 'Add link'}
        </Button>
      </div>
      {!text.trim() && <AddHint />}
      {text.trim() && !target && (
        <p className="text-secondary text-xs">This URL is not complete.</p>
      )}
      {target && target.kind !== 'ticket' && !editable && (
        <p className="text-secondary text-xs">
          {canManage
            ? 'The log of this ticket is archived. Its projects and URLs cannot change.'
            : 'You can only move this ticket under a parent. Enter a ticket ID.'}
        </p>
      )}
      {target?.kind === 'url' && editable && (
        <div className="text-secondary flex items-center gap-2.5 text-xs">
          <Badge className="shrink-0" variant="secondary">
            {target.link === 'pull_request' ? 'Pull request' : 'Reference'}
          </Badge>
          {target.link === 'pull_request'
            ? 'Goes under Pull requests.'
            : 'Goes under References.'}{' '}
          Left blank, the title is the URL.
        </div>
      )}
      {target?.kind === 'ticket' && (
        <>
          {other ? (
            <div className="bg-tertiary flex items-center gap-3 rounded-lg px-3 py-2.5">
              <LinkIcon className="text-accent" icon={TicketIcon} />
              <span className="flex min-w-0 flex-1 flex-col">
                <span className="text-sm font-medium">{other.title}</span>
                <span className="text-secondary text-xs">
                  <span className="font-mono">{other.short_id}</span> ·{' '}
                  {assigneeOf(other, nameOf)}
                </span>
              </span>
              <StatusBadge status={statusKind(other)}>
                {statusLabel(other)}
              </StatusBadge>
            </div>
          ) : (
            <p className="text-secondary text-xs" role="status">
              {lookupMessage()}
            </p>
          )}
          {other && (
            <div className="text-secondary flex flex-wrap items-center gap-2.5 text-xs">
              <span className="text-primary font-medium">Relationship</span>
              <SegmentedControl
                ariaLabel="Ticket relationship"
                onValueChange={(v) => setChosen(v as Relation)}
                value={relation ?? ''}
              >
                {(canManage
                  ? (['requires', 'required_by', 'parent'] as const)
                  : (['parent'] as const)
                ).map((k) => (
                  <SegmentedControlItem
                    className="disabled:cursor-not-allowed disabled:opacity-50"
                    disabled={blocked(k)}
                    key={k}
                    value={k}
                  >
                    {RELATIONS[k]}
                  </SegmentedControlItem>
                ))}
              </SegmentedControl>
              {linkedAs.map((t) => (
                <StatusBadge key={t.kind} status="warning">
                  Already linked as {RELATIONS[t.kind]}
                </StatusBadge>
              ))}
              {relation && !blocked(relation) && (
                <span>{relationHint(shortId, ticketId, relation)}</span>
              )}
              {relation && relation !== 'parent' && (
                <label className="flex items-center gap-2">
                  <Checkbox
                    checked={gates}
                    onCheckedChange={(c) => setGates(c === true)}
                  />
                  Gating: hold the dependent until the prerequisite is done
                </label>
              )}
            </div>
          )}
        </>
      )}
      {target?.kind === 'project' && editable && (
        <>
          <ul aria-label="Matching projects" className="flex flex-col gap-1">
            {matches.map((p) => (
              <li key={p.id}>
                <button
                  aria-pressed={p === project}
                  className={cn(
                    'focus-visible:ring-ring flex w-full items-center gap-3 rounded-lg px-3 py-2.5 text-left transition-colors focus-visible:ring-2 focus-visible:outline-none',
                    p === project ? 'bg-tertiary' : 'hover:bg-secondary',
                  )}
                  onClick={() => setPick(p.id)}
                  type="button"
                >
                  <LinkIcon className="text-info" icon={Box} />
                  <span className="flex min-w-0 flex-1 flex-col">
                    <span className="truncate text-sm font-medium">
                      {p.name}
                    </span>
                    <span className="text-secondary truncate text-xs">
                      <span className="font-mono">
                        <Match q={target.q} text={p.slug} />
                      </span>{' '}
                      · {p.team.name}
                    </span>
                  </span>
                  {isLinked(p.id) && (
                    <StatusBadge status="warning">Already linked</StatusBadge>
                  )}
                </button>
              </li>
            ))}
          </ul>
          {isError && !isFetching && !projectsById.size ? (
            <p className="text-danger text-xs" role="alert">
              Could not load the projects.{' '}
              <button
                className="underline"
                onClick={() => void refetch()}
                type="button"
              >
                Try again
              </button>
            </p>
          ) : (
            <p className="text-secondary text-xs">
              {isFetching && !matches.length
                ? 'Loading projects…'
                : matches.length
                  ? 'Matches search project names and slugs.'
                  : 'No project name or slug matches.'}
            </p>
          )}
        </>
      )}
      {error && (
        <p className="text-danger text-sm" role="alert">
          {errorMessage(error)}
        </p>
      )}
    </form>
  )
}

/** The open gates of a held ticket. */
function HeldBy({
  orgSlug,
  requires,
}: {
  orgSlug: string
  requires: TicketRelated[]
}) {
  const ticketHref = useTicketHref()
  const holding = requires.filter((t) => t.gates && statusKind(t) !== 'success')
  if (!holding.length) return null
  return (
    <li className="border-tertiary text-secondary border-t px-5 py-3 text-xs">
      Held: waiting on{' '}
      {holding.map((t, i) => (
        <span key={t.short_id}>
          {i > 0 && ', '}
          <Link className="font-mono" to={ticketHref(orgSlug, t.short_id)}>
            {t.short_id}
          </Link>
        </span>
      ))}
    </li>
  )
}

/** Whether a relation is a place in the tree, not a dependency. */
function isTree(relation: Relation): boolean {
  return relation === 'child' || relation === 'parent'
}

function LinkGroup({
  aside,
  children,
  count,
  note,
  title,
}: {
  aside?: ReactNode
  children: ReactNode
  count: number
  note: string
  title: string
}) {
  return (
    <section className="border-tertiary bg-primary overflow-hidden rounded-xl border">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 px-5 py-3">
        <h2 className="text-overline text-primary uppercase">
          {title} <span className="text-secondary font-mono">{count}</span>
        </h2>
        <span className="text-secondary flex-1 text-xs">{note}</span>
        {aside}
      </div>
      <ul aria-label={title}>{children}</ul>
    </section>
  )
}

function LinkIcon({
  className,
  icon: Icon,
}: {
  className?: string
  icon: LucideIcon
}) {
  return (
    <span
      className={cn(
        'flex size-8 shrink-0 items-center justify-center rounded-lg bg-secondary text-secondary',
        className,
      )}
    >
      <Icon aria-hidden className="size-4" />
    </span>
  )
}

/** One row of a group: icon, title, badges, who added it, and actions. */
function LinkRow({
  added,
  badges,
  icon,
  name,
  onRemove,
  open,
  pending,
  removeLabel,
  subtitle,
  title,
}: {
  added: ReactNode
  badges?: ReactNode
  icon: ReactNode
  /** What the labels of the row call the link. */
  name: string
  onRemove?: () => void
  open?: ReactNode
  pending: boolean
  removeLabel: string
  subtitle: ReactNode
  title: ReactNode
}) {
  return (
    <li className="border-tertiary hover:bg-secondary flex flex-wrap items-center gap-x-4 gap-y-3 border-t px-5 py-3.5 transition-colors">
      {icon}
      <div className="flex min-w-0 flex-[999_1_320px] flex-col text-sm">
        {title}
        <span className="text-secondary text-xs">{subtitle}</span>
      </div>
      {badges && <div className="flex shrink-0 gap-1.5">{badges}</div>}
      <span className="text-secondary flex w-44 shrink-0 justify-end text-xs">
        {added}
      </span>
      <div className="flex shrink-0 gap-0.5">
        {onRemove && (
          <IconTooltip label={removeLabel}>
            <Button
              aria-label={`${removeLabel} ${name}`}
              disabled={pending}
              onClick={onRemove}
              size="icon"
              type="button"
              variant="ghost"
            >
              <Unlink />
            </Button>
          </IconTooltip>
        )}
        {open || <span className="size-10" />}
      </div>
    </li>
  )
}

/** `text`, with the first match of `q` in bold. */
function Match({ q, text }: { q: string; text: string }) {
  const [hit] = matchRanges(text, q)
  if (!hit) return text
  return (
    <>
      {text.slice(0, hit[0])}
      <b className="text-primary">{text.slice(...hit)}</b>
      {text.slice(hit[1])}
    </>
  )
}

/** The projects whose name or slug has `q`: exact, then prefix matches first. */
function matchProjects(
  projects: Map<string, ProjectListItem>,
  q: string,
): ProjectListItem[] {
  const rank = (p: ProjectListItem) =>
    p.slug === q ? 0 : p.slug.startsWith(q) ? 1 : 2
  return [...projects.values()]
    .filter((p) => `${p.name}\n${p.slug}`.toLowerCase().includes(q))
    .sort((a, b) => rank(a) - rank(b) || a.name.localeCompare(b.name))
    .slice(0, MATCHES)
}

function OpenTicketButton({ label, to }: { label: string; to: string }) {
  return (
    <Button asChild size="icon" variant="ghost">
      <Link aria-label={label} to={to}>
        <ChevronRight />
      </Link>
    </Button>
  )
}

function ProjectRow({
  onRemove,
  pending,
  project: p,
}: {
  onRemove?: () => void
  pending: boolean
  project: TicketProject
}) {
  const to = projectPath({ id: p.project_id, slug: p.project_slug })
  const name = p.name ?? p.project_slug
  return (
    <LinkRow
      added={<AddedBy at={p.added_at} by={p.added_by} kind={p.added_by_kind} />}
      badges={
        !p.available && <Badge variant="neutral">No longer available</Badge>
      }
      icon={<LinkIcon className="text-info" icon={Box} />}
      name={p.project_slug}
      onRemove={onRemove}
      open={
        p.available && (
          <OpenTicketButton label={`Open ${p.project_slug}`} to={to} />
        )
      }
      pending={pending}
      removeLabel="Unlink"
      subtitle={<span className="font-mono">{p.project_slug}</span>}
      title={
        p.available ? (
          <Link className="font-medium hover:underline" to={to}>
            {name}
          </Link>
        ) : (
          <span className="text-secondary font-medium">{name}</span>
        )
      }
    />
  )
}

function RelatedRow({
  nameOf,
  onRemove,
  orgSlug,
  pending,
  row,
}: {
  nameOf: (id: string) => string
  onRemove?: () => void
  orgSlug: string
  pending: boolean
  row: TicketRow
}) {
  const ticketHref = useTicketHref()
  const t = row.task
  const to = ticketHref(orgSlug, t.short_id)
  return (
    <LinkRow
      added={
        t.linked_at ? (
          <AddedBy at={t.linked_at} by={t.linked_by} kind={t.linked_by_kind} />
        ) : (
          <>
            Created&nbsp;
            <RelativeTime value={t.created_at} />
          </>
        )
      }
      badges={
        <>
          <Badge variant={row.tone}>{RELATIONS[row.kind]}</Badge>
          {t.gates && <Badge variant="outline">Gating</Badge>}
          <StatusBadge status={statusKind(t)}>{statusLabel(t)}</StatusBadge>
        </>
      }
      icon={<LinkIcon className="text-accent" icon={TicketIcon} />}
      name={`${RELATIONS[row.kind].toLowerCase()} ${t.short_id}`}
      onRemove={onRemove}
      open={<OpenTicketButton label={`Open ${t.short_id}`} to={to} />}
      pending={pending}
      removeLabel="Unlink"
      subtitle={
        <>
          <span className="font-mono">{t.short_id}</span> ·{' '}
          {assigneeOf(t, nameOf)}
        </>
      }
      title={
        <Link className="font-medium hover:underline" to={to}>
          {t.title}
        </Link>
      }
    />
  )
}

/** "T-1 requires T-5", for the chosen relation. */
function relationHint(
  shortId: string,
  other: string,
  relation: Relation,
): string {
  if (relation === 'parent') return `${shortId} moves under ${other}`
  return relation === 'requires'
    ? `${shortId} requires ${other}`
    : `${other} requires ${shortId}`
}

/** The related tickets, each with the change that removes its relation. */
function ticketRows(
  orgSlug: string,
  shortId: string,
  r: TicketRelations,
  canManage: boolean,
  canMove: boolean,
): TicketRow[] {
  return [
    ...r.requires.map((t) => ({
      kind: 'requires' as const,
      task: t,
      tone: 'info' as const,
      unlink: canManage
        ? () => setTicketDependency(orgSlug, shortId, t.short_id, false)
        : undefined,
    })),
    ...r.required_by.map((t) => ({
      kind: 'required_by' as const,
      task: t,
      tone: 'neutral' as const,
      unlink: canManage
        ? () => setTicketDependency(orgSlug, t.short_id, shortId, false)
        : undefined,
    })),
    ...(r.parent ? [r.parent] : []).map((t) => ({
      kind: 'parent' as const,
      task: t,
      tone: 'accent' as const,
      unlink: canMove
        ? () => setTicketParent(orgSlug, shortId, null)
        : undefined,
    })),
    // The child becomes a root.
    ...r.children.map((t) => ({
      kind: 'child' as const,
      task: t,
      tone: 'accent' as const,
      unlink: canManage
        ? () => setTicketParent(orgSlug, t.short_id, null)
        : undefined,
    })),
  ]
}

function TreeState({
  orgSlug,
  relations: { tree },
}: {
  orgSlug: string
  relations: TicketRelations
}) {
  const ticketHref = useTicketHref()
  if (tree.tickets < 2) return null
  return (
    <IconTooltip label={`Root: ${tree.root_short_id} ${tree.root_title}`}>
      <Link
        className="text-secondary text-xs hover:underline"
        to={ticketHref(orgSlug, tree.root_short_id)}
      >
        Tree: {tree.open} of {tree.tickets} tickets open
      </Link>
    </IconTooltip>
  )
}

/** A pull request or a reference of the ticket or of a descendant. */
function UrlRow({
  link: l,
  onRemove,
  orgSlug,
  pending,
}: {
  link: ListedTicketLink
  onRemove?: () => void
  orgSlug: string
  pending: boolean
}) {
  const ticketHref = useTicketHref()
  const href = sanitizeHttpUrl(l.url)
  const name = l.title ?? l.url
  const isPr = l.kind === 'pull_request'
  const look = isPr
    ? {
        className: 'text-success',
        icon: GitPullRequest,
        label: pullRequestRepo(l.url),
      }
    : REFERENCES[referenceKind(l.url)]
  return (
    <LinkRow
      added={<AddedBy at={l.added_at} by={l.added_by} kind={l.added_by_kind} />}
      badges={l.state && <PullRequestStateBadge state={l.state} />}
      icon={<LinkIcon className={look.className} icon={look.icon} />}
      name={name}
      onRemove={onRemove}
      open={
        href && (
          <Button asChild size="icon" variant="ghost">
            <a
              aria-label={`Open ${name} in a new tab`}
              href={href}
              rel="noopener noreferrer"
              target="_blank"
            >
              <ExternalLink />
            </a>
          </Button>
        )
      }
      pending={pending}
      removeLabel="Remove"
      subtitle={
        <>
          {look.label ?? linkHost(l.url)}
          {l.via && (
            <>
              {' '}
              · {isPr ? 'opened by' : 'from'} child ticket{' '}
              <Link
                className="font-mono hover:underline"
                to={ticketHref(orgSlug, l.via)}
              >
                {l.via}
              </Link>
            </>
          )}
        </>
      }
      title={
        href ? (
          <a
            className="font-medium wrap-anywhere hover:underline"
            href={href}
            rel="noopener noreferrer"
            target="_blank"
          >
            {name}
          </a>
        ) : (
          <span className="font-medium wrap-anywhere">{name}</span>
        )
      }
    />
  )
}
