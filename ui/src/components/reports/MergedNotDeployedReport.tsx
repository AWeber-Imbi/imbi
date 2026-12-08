import { type ReactNode, useMemo, useState } from 'react'

import { useSearchParams } from 'react-router-dom'

import { useInfiniteQuery } from '@tanstack/react-query'
import type { InfiniteData } from '@tanstack/react-query'
import { GitMerge } from 'lucide-react'

import { getOrgPendingDeployPullRequests } from '@/api/endpoints'
import { AdminSection } from '@/components/admin/AdminSection'
import { ColumnPicker, useHiddenColumns } from '@/components/admin/ColumnPicker'
import { AdminTable, type AdminTableColumn } from '@/components/ui/admin-table'
import { Badge } from '@/components/ui/badge'
import { Button } from '@/components/ui/button'
import { ErrorBanner } from '@/components/ui/error-banner'
import { RelativeTime } from '@/components/ui/RelativeTime'
import {
  SegmentedControl,
  SegmentedControlItem,
} from '@/components/ui/segmented-control'
import { SortButton, useSort } from '@/components/ui/sortable'
import {
  headerWithFilter,
  useTableFacets,
} from '@/components/ui/table-controls'
import { IconTooltip } from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useProjectsSlimMap } from '@/hooks/useProjectsSlimMap'
import type { PendingDeployPullRequest, PendingDeployResponse } from '@/types'

const MINE = '@me'
const PAGE_SIZE = 200
const DAY_MS = 86_400_000
const FACET_KEYS = ['author', 'project'] as const

/**
 * Merged pull requests not yet deployed to a terminal environment.
 * ``?author=@me`` (the Slack Home link) shows only the caller's PRs.
 * Projects with no terminal deploy in the window are hidden unless
 * ``?stale=show``.
 */
export function MergedNotDeployedReport() {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug ?? ''
  const [searchParams, setSearchParams] = useSearchParams()
  const author = searchParams.get('author') ?? undefined
  const showStale = searchParams.get('stale') === 'show'

  const {
    data,
    error,
    fetchNextPage,
    hasNextPage,
    isError,
    isFetchingNextPage,
    isFetchNextPageError,
    isLoading,
  } = useInfiniteQuery<
    PendingDeployResponse,
    Error,
    InfiniteData<PendingDeployResponse>,
    readonly unknown[],
    number
  >({
    enabled: !!orgSlug,
    getNextPageParam: (lastPage, _pages, lastPageParam) => {
      const nextOffset = lastPageParam + lastPage.data.length
      return nextOffset < (lastPage.total ?? 0) ? nextOffset : undefined
    },
    initialPageParam: 0,
    queryFn: ({ pageParam, signal }) =>
      getOrgPendingDeployPullRequests(
        orgSlug,
        {
          author,
          include_stale: showStale,
          limit: PAGE_SIZE,
          offset: pageParam,
        },
        signal,
      ),
    queryKey: ['pending-deploy-report', orgSlug, author, showStale],
    staleTime: 60_000,
  })
  const { projectsById } = useProjectsSlimMap(orgSlug)
  const [search, setSearch] = useState('')
  const [hidden, setHidden] = useHiddenColumns('waiting-to-ship')
  const prs = useMemo(() => data?.pages.flatMap((p) => p.data) ?? [], [data])
  const projectName = (pr: PendingDeployPullRequest) =>
    projectsById.get(pr.project_id)?.name ?? ''
  const q = search.trim().toLowerCase()
  const searched = prs.filter(
    (pr) =>
      !q ||
      `${pr.title} #${pr.pr_number} ${pr.author} ${projectName(pr)}`
        .toLowerCase()
        .includes(q),
  )
  const { facet, matches } = useTableFacets(
    FACET_KEYS,
    (pr, key) => [key === 'author' ? pr.author : pr.project_id],
    searched,
  )
  const sortKeys = useMemo(
    () => ({
      author: (pr: PendingDeployPullRequest) => pr.author,
      deployed: (pr: PendingDeployPullRequest) => new Date(pr.last_deployed_at),
      merged: (pr: PendingDeployPullRequest) => new Date(pr.merged_at),
      project: (pr: PendingDeployPullRequest) =>
        projectsById.get(pr.project_id)?.name ?? '',
      title: (pr: PendingDeployPullRequest) => pr.title,
      waiting: (pr: PendingDeployPullRequest) => daysSince(pr.merged_at),
    }),
    [projectsById],
  )
  const sort = useSort(searched.filter(matches), sortKeys, {
    dir: 'desc',
    key: 'waiting',
  })
  const header = (
    key: keyof typeof sortKeys,
    label: string,
    filter?: ReactNode,
  ) => {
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
  const first = data?.pages[0]
  // A failed next page keeps the loaded rows; only a failed first page
  // replaces the list with the error state.
  const initialError = isError && !data

  const setParam = (key: string, value: null | string) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (value === null) next.delete(key)
        else next.set(key, value)
        return next
      },
      { replace: true },
    )

  return (
    <AdminSection
      errorTitle="Could not load the pull requests waiting to ship"
      headerActions={
        <ColumnPicker
          columns={OPTIONAL_COLUMNS}
          hidden={hidden}
          onChange={setHidden}
        />
      }
      headerExtras={
        <>
          <SegmentedControl
            ariaLabel="Author"
            onValueChange={(v) =>
              setParam('author', v === 'mine' ? MINE : null)
            }
            value={author === MINE ? 'mine' : 'all'}
          >
            <SegmentedControlItem value="all">All</SegmentedControlItem>
            <SegmentedControlItem value="mine">Mine</SegmentedControlItem>
          </SegmentedControl>
          <IconTooltip label="Show projects with no terminal deploy in the last 90 days">
            <Button
              aria-pressed={showStale}
              onClick={() => setParam('stale', showStale ? null : 'show')}
              size="sm"
              variant={showStale ? 'secondary' : 'ghost'}
            >
              Show stale projects
            </Button>
          </IconTooltip>
          {!isLoading && !initialError && (
            <span className="text-tertiary text-xs">
              {first?.total ?? prs.length}
            </span>
          )}
        </>
      }
      onSearchChange={setSearch}
      search={search}
      searchPlaceholder="Search pull requests"
    >
      {initialError ? (
        <ErrorBanner
          error={error}
          title="Could not load the pull requests waiting to ship"
        />
      ) : (
        <AdminTable
          columns={(
            [
              {
                ...header('title', 'Pull request'),
                render: (pr) => (
                  <span className="flex min-w-0 items-baseline gap-1.5">
                    <GitMerge className="size-4 shrink-0 self-center text-purple-500" />
                    <span className="text-primary truncate font-medium">
                      {pr.title}
                    </span>
                    <span className="text-tertiary shrink-0 text-xs">
                      #{pr.pr_number}
                    </span>
                  </span>
                ),
              },
              {
                ...header(
                  'project',
                  'Project',
                  facet(
                    'project',
                    'Project',
                    (id) => projectsById.get(id)?.name ?? id,
                  ),
                ),
                render: (pr) => (
                  <span className="text-secondary text-sm">
                    {projectName(pr)}
                  </span>
                ),
              },
              ...(author === MINE
                ? []
                : [
                    {
                      ...header(
                        'author',
                        'Author',
                        facet('author', 'Author', (a) => a),
                      ),
                      render: (pr: PendingDeployPullRequest) => (
                        <span className="text-secondary text-sm">
                          {pr.author}
                        </span>
                      ),
                    },
                  ]),
              {
                ...header('waiting', 'Waiting'),
                render: (pr) => <WaitingBadge mergedAt={pr.merged_at} />,
              },
              {
                ...header('merged', 'Merged'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (pr) => (
                  <span className="text-secondary text-sm">
                    <RelativeTime value={pr.merged_at} />
                  </span>
                ),
              },
              {
                ...header('deployed', 'Last terminal deploy'),
                cellAlign: 'right',
                headerAlign: 'right',
                render: (pr) => (
                  <span className="text-secondary text-sm">
                    <RelativeTime value={pr.last_deployed_at} />
                  </span>
                ),
              },
            ] satisfies AdminTableColumn<PendingDeployPullRequest>[]
          ).filter((c) => !hidden.includes(c.key))}
          emptyMessage={
            prs.length > 0
              ? 'No pull requests match these filters.'
              : first?.github_identity_missing
                ? 'No GitHub identity connected.'
                : showStale
                  ? 'Every merged pull request has reached a terminal environment.'
                  : 'No recent pull requests are waiting. Stale projects are hidden; select Show stale projects to include them.'
          }
          getRowHref={(pr) => `/projects/${pr.project_id}/deployments`}
          getRowKey={(pr) => pr.pr_id}
          getRowLabel={(pr) => pr.title}
          loading={isLoading}
          rows={sort.sorted}
        />
      )}
      {hasNextPage && (
        <div className="mt-3 flex items-center justify-center gap-3">
          {isFetchNextPageError && (
            <span className="text-danger text-xs">
              Could not load more pull requests.
            </span>
          )}
          <Button
            disabled={isFetchingNextPage}
            onClick={() => void fetchNextPage()}
            size="sm"
            variant="outline"
          >
            Load more
          </Button>
        </div>
      )}
    </AdminSection>
  )
}

// The columns the user can hide; Pull request always shows.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['project', 'Project'],
  ['author', 'Author'],
  ['waiting', 'Waiting'],
  ['merged', 'Merged'],
  ['deployed', 'Last terminal deploy'],
]

/** Whole days since the merge. */
function daysSince(iso: string): number {
  return Math.max(
    0,
    Math.floor((Date.now() - new Date(iso).getTime()) / DAY_MS),
  )
}

function WaitingBadge({ mergedAt }: { mergedAt: string }) {
  const days = daysSince(mergedAt)
  return (
    <Badge variant="warning">
      {days === 0 ? 'Merged today' : `${days} day${days === 1 ? '' : 's'}`}
    </Badge>
  )
}
