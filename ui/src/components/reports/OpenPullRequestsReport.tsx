import { type ReactNode, useMemo, useState } from 'react'

import { useQuery } from '@tanstack/react-query'
import {
  Check,
  Circle,
  ExternalLink,
  GitPullRequest,
  MessageSquare,
  RefreshCw,
  Users,
  X,
} from 'lucide-react'

import { getOrgPullRequests, type ProjectListItem } from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { DiffBar } from '@/components/pull-requests/DiffBar'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import {
  IconTooltip,
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { UserIdentity } from '@/components/ui/user-identity'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useLoginToEmail } from '@/hooks/useLoginToEmail'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import type {
  PullRequest,
  PullRequestReviewer,
  PullRequestReviewerState,
} from '@/types'

interface AuthorInfo {
  actor: string | undefined
  displayNamesForUser: Map<string, string> | undefined
  emailOrAuthor: string
  linkToProfile: boolean
  tooltip: string
}

interface EnrichedPR extends PullRequest {
  project_name: string
  project_slug: string
  project_types: { name: string; slug: string }[]
  team_name: string
  team_slug: string
}

// Reviewer state shown as a small badge on the avatar, plus its
// tooltip wording.
const REVIEW_STATE: Record<
  PullRequestReviewerState,
  { className: string; Icon: typeof Check; label: string }
> = {
  approved: {
    className: 'bg-success text-success',
    Icon: Check,
    label: 'approved',
  },
  changes_requested: {
    className: 'bg-danger text-danger',
    Icon: X,
    label: 'requested changes',
  },
  commented: {
    className: 'bg-secondary text-secondary',
    Icon: MessageSquare,
    label: 'commented',
  },
  dismissed: {
    className: 'bg-secondary text-tertiary',
    Icon: Circle,
    label: 'review dismissed',
  },
  requested: {
    className: 'bg-secondary text-tertiary',
    Icon: Circle,
    label: 'review requested',
  },
}

const PR_SORT = {
  author: (pr) => pr.author,
  diff: (pr) => pr.additions + pr.deletions,
  files: (pr) => pr.changed_files,
  number: (pr) => pr.pr_number,
  opened: (pr) => Date.parse(pr.created_at),
  project: (pr) => pr.project_name,
  project_type: (pr) => pr.project_types[0]?.slug,
  reviewers: (pr) => (pr.reviewers ?? []).length,
  team: (pr) => pr.team_slug,
  title: (pr) => pr.title,
  updated: (pr) => Date.parse(pr.updated_at),
} satisfies Record<
  string,
  (pr: EnrichedPR) => null | number | string | undefined
>

type PrSortKey = keyof typeof PR_SORT

const FACET_KEYS = ['author', 'project', 'project_type', 'team'] as const

// The columns the user can hide; Title always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['team', 'Team'],
  ['project_type', 'Project type'],
  ['project', 'Project'],
  ['number', '#'],
  ['author', 'Author'],
  ['reviewers', 'Reviewers'],
  ['files', 'Files'],
  ['diff', 'Diff'],
  ['opened', 'Opened'],
  ['updated', 'Updated'],
]

export function OpenPullRequestsReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('open-pull-requests')
  const data = useOpenPrReportData(orgSlug)
  const { displayNames, loginToEmail } = useLoginToEmail()
  const q = search.trim().toLowerCase()
  const searched = useMemo(
    () => data.enriched.filter((r) => !q || matchesSearch(r, q)),
    [data.enriched, q],
  )
  const labels = useMemo(() => facetLabels(data.enriched), [data.enriched])
  const { facet, matches } = useTableFacets(FACET_KEYS, facetValues, searched)
  const filtered = searched.filter(matches)
  const sort = useSort(filtered, PR_SORT, { dir: 'desc', key: 'updated' })
  const header = (key: PrSortKey, label: string, filter?: ReactNode) => {
    const button = (
      <SortButton column={key} sort={sort}>
        {label}
      </SortButton>
    )
    return {
      ariaSort: sort.ariaSort(key),
      header: filter ? headerWithFilter(button, filter) : button,
      key,
    }
  }
  const labelOf = (key: string) => (slug: string) =>
    labels.get(`${key}:${slug}`) ?? slug

  const columns = [
    {
      ...header('team', 'Team', facet('team', 'Team', labelOf('team'))),
      render: (pr) => (
        <span className="text-secondary font-mono text-xs">{pr.team_slug}</span>
      ),
    },
    {
      ...header(
        'project_type',
        'Project type',
        facet('project_type', 'Project type', labelOf('project_type')),
      ),
      render: (pr) => (
        <div className="flex flex-wrap gap-1">
          {pr.project_types.map((pt) => (
            <Badge key={pt.slug} variant="neutral">
              {pt.slug}
            </Badge>
          ))}
        </div>
      ),
    },
    {
      ...header(
        'project',
        'Project',
        facet('project', 'Project', labelOf('project')),
      ),
      render: (pr) => (
        <span className="text-primary block max-w-44 truncate text-sm font-medium">
          {pr.project_name}
        </span>
      ),
    },
    {
      ...header('number', '#'),
      render: (pr) => (
        <span className="text-tertiary flex items-center gap-1.5 text-xs">
          <GitPullRequest className="text-success size-3.5 shrink-0" />
          {pr.pr_number}
        </span>
      ),
    },
    {
      ...header('title', 'Title'),
      // The title links to the pull request; it sits above the row link.
      interactive: true,
      render: (pr) => <PrTitleCell title={pr.title} url={pr.url} />,
    },
    {
      ...header(
        'author',
        'Author',
        facet('author', 'Author', (a) => a),
      ),
      cellAlign: 'center',
      headerAlign: 'center',
      interactive: true,
      render: (pr) => (
        <div className="flex justify-center">
          <PersonAvatar
            info={resolveAuthorInfo(pr.author, loginToEmail, displayNames)}
          />
        </div>
      ),
    },
    {
      ...header('reviewers', 'Reviewers'),
      interactive: true,
      render: (pr) => (
        <PrReviewers
          displayNames={displayNames}
          loginToEmail={loginToEmail}
          reviewers={pr.reviewers ?? []}
        />
      ),
    },
    {
      ...header('files', 'Files'),
      cellAlign: 'center',
      headerAlign: 'center',
      render: (pr) => (
        <span className="text-secondary text-sm">{pr.changed_files}</span>
      ),
    },
    {
      ...header('diff', 'Diff'),
      cellAlign: 'center',
      headerAlign: 'center',
      render: (pr) => (
        <DiffBar additions={pr.additions} deletions={pr.deletions} />
      ),
    },
    {
      ...header('opened', 'Opened'),
      cellAlign: 'right',
      headerAlign: 'right',
      render: (pr) => (
        <span className="text-tertiary text-xs tabular-nums">
          <RelativeTime value={pr.created_at} variant="narrow" />
        </span>
      ),
    },
    {
      ...header('updated', 'Updated'),
      cellAlign: 'right',
      headerAlign: 'right',
      render: (pr) => (
        <span className="text-tertiary text-xs tabular-nums">
          <RelativeTime value={pr.updated_at} variant="narrow" />
        </span>
      ),
    },
  ] satisfies AdminTableColumn<EnrichedPR>[]

  return (
    <TooltipProvider delayDuration={200}>
      <AdminSection
        errorTitle="Failed to load pull requests"
        headerActions={
          <>
            <IconTooltip label="Refresh">
              <Button
                aria-label="Refresh"
                disabled={data.isLoading}
                onClick={data.refreshAll}
                size="icon-sm"
                variant="ghost"
              >
                <RefreshCw
                  className={`size-4 ${data.isLoading ? 'animate-spin' : ''}`}
                />
              </Button>
            </IconTooltip>
            <ColumnPicker
              columns={OPTIONAL_COLUMNS}
              hidden={hidden}
              onChange={setHidden}
            />
          </>
        }
        headerExtras={
          <span className="text-tertiary text-xs">
            {filtered.length} of {data.enriched.length}
          </span>
        }
        onSearchChange={setSearch}
        search={search}
        searchPlaceholder="Filter by title, author, reviewer, project, or #"
      >
        {data.hasError ? (
          <div className="border-tertiary bg-primary rounded-lg border px-4 py-8 text-center">
            <div className="text-danger text-sm">
              Failed to load pull requests.
            </div>
            <Button
              className="mt-2"
              onClick={data.refreshAll}
              size="sm"
              variant="outline"
            >
              Retry
            </Button>
          </div>
        ) : (
          <AdminTable
            columns={columns.filter((c) => !hidden.includes(c.key))}
            emptyMessage="No open pull requests match the current filters."
            getRowHref={(pr) => `/projects/${pr.project_id}`}
            getRowKey={(pr) => pr.pr_id}
            getRowLabel={(pr) => pr.project_name}
            loading={data.isLoading && data.enriched.length === 0}
            rows={sort.sorted}
          />
        )}
      </AdminSection>
    </TooltipProvider>
  )
}

function enrichPullRequests(
  prs: PullRequest[],
  projectsById: Map<string, ProjectListItem>,
): EnrichedPR[] {
  const out: EnrichedPR[] = []
  for (const pr of prs) {
    const p = projectsById.get(pr.project_id)
    if (!p || !includePr(pr, p)) continue
    out.push({
      ...pr,
      project_name: p.name,
      project_slug: p.slug,
      project_types: p.project_types,
      team_name: p.team.name,
      team_slug: p.team.slug,
    })
  }
  return out
}

/** The display name of each facet value, by `<facet>:<slug or id>`. */
function facetLabels(rows: EnrichedPR[]): Map<string, string> {
  const labels = new Map<string, string>()
  for (const pr of rows) {
    labels.set(`project:${pr.project_id}`, pr.project_name)
    labels.set(`team:${pr.team_slug}`, pr.team_name)
    for (const pt of pr.project_types)
      labels.set(`project_type:${pt.slug}`, pt.name)
  }
  return labels
}

function facetValues(
  pr: EnrichedPR,
  key: (typeof FACET_KEYS)[number],
): string[] {
  if (key === 'author') return [pr.author]
  if (key === 'project') return [pr.project_id]
  if (key === 'team') return [pr.team_slug]
  return pr.project_types.map((pt) => pt.slug)
}

function includePr(pr: PullRequest, p: ProjectListItem): boolean {
  if (pr.draft) return false
  if (pr.state !== 'open') return false
  if (p.archived) return false
  return true
}

function matchesSearch(r: EnrichedPR, q: string): boolean {
  return (
    r.title.toLowerCase().includes(q) ||
    r.author.toLowerCase().includes(q) ||
    r.project_name.toLowerCase().includes(q) ||
    (r.reviewers ?? []).some((rv) => rv.login.toLowerCase().includes(q)) ||
    String(r.pr_number).includes(q)
  )
}

/** Small avatar with a name tooltip; ``children`` overlays a badge. */
function PersonAvatar({
  children,
  info,
  label,
}: {
  children?: ReactNode
  info: AuthorInfo
  label?: string
}) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span aria-label={label} className="relative inline-flex">
          <UserIdentity
            actor={info.actor}
            displayNames={info.displayNamesForUser}
            email={info.actor ? undefined : info.emailOrAuthor}
            hideName
            linkToProfile={info.linkToProfile}
            size="small"
            title=""
          />
          {children}
        </span>
      </TooltipTrigger>
      <TooltipContent>{label ?? info.tooltip}</TooltipContent>
    </Tooltip>
  )
}

function PrReviewers({
  displayNames,
  loginToEmail,
  reviewers,
}: {
  displayNames: Map<string, string>
  loginToEmail: Map<string, string>
  reviewers: PullRequestReviewer[]
}) {
  return reviewers.length === 0 ? (
    <span className="text-tertiary text-xs">—</span>
  ) : (
    <div className="flex flex-wrap items-center gap-1.5">
      {reviewers.map((r) =>
        r.team ? (
          <TeamReviewer key={`team:${r.login}`} slug={r.login} />
        ) : (
          <UserReviewer
            info={resolveAuthorInfo(r.login, loginToEmail, displayNames)}
            key={r.login}
            state={r.state}
          />
        ),
      )}
    </div>
  )
}

function PrTitleCell({ title, url }: { title: string; url: string }) {
  return (
    <div className="max-w-96 min-w-0">
      <Tooltip>
        <TooltipTrigger asChild>
          <a
            className="text-primary hover:text-action inline-flex max-w-full items-center gap-1.5 transition-colors"
            href={url}
            rel="noreferrer"
            target="_blank"
          >
            <span className="truncate">{title}</span>
            <ExternalLink className="text-tertiary size-3 shrink-0" />
          </a>
        </TooltipTrigger>
        <TooltipContent>{title}</TooltipContent>
      </Tooltip>
    </div>
  )
}

function resolveAuthorInfo(
  author: string,
  loginToEmail: Map<string, string>,
  displayNames: Map<string, string>,
): AuthorInfo {
  const email = loginToEmail.get(author)
  if (!email) {
    return {
      actor: author,
      displayNamesForUser: undefined,
      emailOrAuthor: author,
      linkToProfile: false,
      tooltip: author,
    }
  }
  return {
    actor: undefined,
    displayNamesForUser: displayNames,
    emailOrAuthor: email,
    linkToProfile: true,
    tooltip: displayNames.get(email) ?? author,
  }
}

function TeamReviewer({ slug }: { slug: string }) {
  return (
    <Tooltip>
      <TooltipTrigger asChild>
        <span className="inline-flex">
          <Badge variant="neutral">
            <Users className="size-3" />
            {slug}
          </Badge>
        </span>
      </TooltipTrigger>
      <TooltipContent>Team {slug}: review requested</TooltipContent>
    </Tooltip>
  )
}

function useOpenPrReportData(orgSlug: string) {
  const {
    data: prData,
    isError: prsError,
    isFetching: prsFetching,
    refetch: refetchPrs,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) =>
      getOrgPullRequests(orgSlug, { limit: 500, state: 'open' }, signal),
    queryKey: ['org-prs', orgSlug, 'open'],
    staleTime: 60_000,
  })

  const {
    isError: projectsError,
    isFetching: projectsFetching,
    projectsById,
    refetch: refetchProjects,
  } = useProjectsSlimMap(orgSlug)

  const enriched = useMemo(
    () => enrichPullRequests(prData?.data ?? [], projectsById),
    [prData, projectsById],
  )

  function refreshAll() {
    void refetchPrs()
    void refetchProjects()
  }

  return {
    enriched,
    hasError: prsError || projectsError,
    isLoading: prsFetching || projectsFetching,
    refreshAll,
  }
}

function UserReviewer({
  info,
  state,
}: {
  info: AuthorInfo
  state: PullRequestReviewerState
}) {
  const { className, Icon, label } = REVIEW_STATE[state]
  return (
    <PersonAvatar info={info} label={`${info.tooltip}: ${label}`}>
      <span
        className={`ring-primary absolute -right-1 -bottom-1 flex size-3 items-center justify-center rounded-full ring-2 ${className}`}
      >
        <Icon className="size-2" strokeWidth={3} />
      </span>
    </PersonAvatar>
  )
}
