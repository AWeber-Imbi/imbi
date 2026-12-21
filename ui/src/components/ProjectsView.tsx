import * as React from 'react'
import {
  useCallback,
  useDeferredValue,
  useEffect,
  useLayoutEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { Link, useNavigate, useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'
import {
  ChevronDown,
  ChevronLeft,
  ChevronRight,
  ChevronsUpDown,
  ChevronUp,
  CircleCheck,
  GitCommit,
  GitPullRequest,
  Grid3x3,
  List,
  Plus,
  RefreshCw,
  Search,
  Tag,
  User,
} from 'lucide-react'
import { matchSorter } from 'match-sorter'

import {
  getProjectsSlim,
  type ProjectListItem,
  starProject,
  unstarProject,
} from '@/api/endpoints'
import { ListStar } from '@/components/ui/ListStar'
import { RelativeTime } from '@/components/ui/RelativeTime'
import { StatusIcon, type StatusKind } from '@/components/ui/status-badge'
import { useOrganization } from '@/contexts/OrganizationContext'
import { useTheme } from '@/contexts/ThemeContext'
import { useAuth } from '@/hooks/useAuth'
import { useSearchShortcut } from '@/hooks/useSearchShortcut'
import { useUrlSearchQuery } from '@/hooks/useUrlSearchQuery'
import { deriveChipColors } from '@/lib/chip-colors'
import { type DeliveryProject, resolveDelivery } from '@/lib/delivery'
import { computeDriftPairs, driftIsStale } from '@/lib/deployment-drift'
import { sortByPipelineOrder } from '@/lib/environment-chains'
import { absTime, parseServerTs, relTime } from '@/lib/formatDate'
import { projectPath } from '@/lib/project-path'
import { queryKeys } from '@/lib/queryKeys'
import { storage } from '@/lib/storage'
import type { DeploymentStatus, LatestDeployment } from '@/types'

import { ColumnPicker, useHiddenColumns } from './admin/ColumnPicker'
import { FindStub } from './agents/FindStub'
import { scrollToFound, useVirtualRows } from './agents/virtualRows'
import { NewProjectDialog } from './NewProjectDialog'
import { Button } from './ui/button'
import { Card } from './ui/card'
import { EnvironmentBadge } from './ui/environment-badge'
import {
  type FilterOption,
  FilterPopover,
  type FilterPopoverProps,
} from './ui/filter-popover'
import { HoverCard, HoverCardContent, HoverCardTrigger } from './ui/hover-card'
import { Input } from './ui/input'
import { Keystroke } from './ui/keystroke'
import { ScoreBadge } from './ui/score-badge'
import { Sk } from './ui/skeleton'
import { IconTooltip, MaybeTooltip } from './ui/tooltip'
import { ZonePage } from './ZonePage'

// The dropdown filters, each backed by its own URL search param.
type DriftCellProject = Pick<
  ProjectListItem,
  | 'drift_pairs'
  | 'has_deployment_plugin'
  | 'id'
  | 'release_drifted'
  | 'release_summary'
  | 'slug'
>

type FacetKey = 'drifts' | 'scores' | 'teams' | 'types'

interface FilterHeaderProps {
  activeFilters: Set<string>
  centerFilter?: FilterPopoverProps & { title: string }
  children: React.ReactNode
  className?: string
  hideMainFilter?: boolean
  label: string
  onSort: () => void
  onToggle: (slug: string) => void
  options: FilterOption[]
  rightFilter?: FilterPopoverProps & { title: string }
  sortDir: SortDir
  sorted: boolean
}

interface ProjectFindStubProps {
  index: number
  onFound: (index: number) => void
  pipelines: boolean
  project: ProjectListItem
  top: number
}

interface ProjectListRowProps {
  /** The optional columns the user hid. */
  hidden: string[]
  project: ProjectListItem
}

type SortDir = 'asc' | 'desc'

interface SortHeaderProps {
  children: React.ReactNode
  className?: string
  filter?: React.ReactNode
  onSort: () => void
  sortDir: SortDir
  sorted: boolean
  title?: string
}

type SortKey = 'drift' | 'name' | 'prs' | 'score' | 'team' | 'type'

// Footprint skeleton for the projects results area — mirrors the grid cards
// or the table rows depending on the active view, so the layout reads as
// present while the list loads. The filter chrome above renders immediately.
function ProjectsSkeleton({
  count = 9,
  viewMode,
}: {
  count?: number
  viewMode: 'grid' | 'table'
}) {
  if (viewMode === 'grid') {
    return (
      <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
        {Array.from({ length: count }).map((_, i) => (
          <Card
            aria-busy
            className="relative flex min-h-56 flex-col p-5"
            key={i}
          >
            <div className="mb-3 flex items-start justify-between gap-3">
              <div className="min-w-0 flex-1 space-y-2">
                <Sk line w="60%" />
                <Sk line w="40%" />
              </div>
              <Sk circle h={36} w={36} />
            </div>
            <div className="space-y-2">
              <Sk line w="100%" />
              <Sk line w="80%" />
            </div>
            <div className="border-tertiary mt-auto flex items-center gap-2 border-t pt-[18px]">
              <Sk h={20} r={6} w={48} />
              <Sk h={20} r={6} w={48} />
              <Sk className="ml-auto" h={20} r={6} w={72} />
            </div>
          </Card>
        ))}
      </div>
    )
  }
  return (
    <Card aria-busy className="divide-tertiary divide-y overflow-hidden">
      {Array.from({ length: count }).map((_, i) => (
        <div className="flex items-center py-4" key={i}>
          <div className="w-65 shrink-0 space-y-2 px-2.5">
            <Sk line w="70%" />
            <Sk line w="45%" />
          </div>
          <div className="flex w-40 shrink-0 justify-center">
            <Sk h={20} r={6} w={40} />
          </div>
          <div className="flex w-40 shrink-0 justify-center">
            <Sk h={20} r={6} w={56} />
          </div>
          <div className="flex min-w-0 flex-1 justify-center gap-2">
            <Sk h={20} r={6} w={48} />
            <Sk h={20} r={6} w={48} />
          </div>
          <div className="flex w-28 shrink-0 justify-center">
            <Sk circle h={28} w={28} />
          </div>
        </div>
      ))}
    </Card>
  )
}

const VIEW_MODE_STORAGE_KEY = 'imbi.projects.view-mode'

// The table columns the column picker can hide.
const OPTIONAL_COLUMNS: [string, string][] = [
  ['prs', 'PRs'],
  ['deployments', 'Current Deployments & Releases'],
  ['score', 'Score'],
]

// Trails the user by ~one settle so the URL ``?q=`` write (and the
// downstream filter+render pass) doesn't fire on every keystroke.
// 200ms is short enough to feel synchronous for the common
// type-pause-look pattern.

// Highlight colours for a change waiting to move on: amber, or red once
// it has waited past VITE_DRIFT_STALE_AFTER.
type DriftTone = 'amber' | 'red'

// fallow-ignore-next-line complexity
export function ProjectsView() {
  const navigate = useNavigate()
  const [searchParams, setSearchParams] = useSearchParams()
  const { selectedOrganization } = useOrganization()
  const { user } = useAuth()
  const orgSlug = selectedOrganization?.slug || ''

  // Team slugs the current user belongs to, scoped to the selected org.
  // Sourced from GET /users/me so the "My Teams" toggle can filter
  // client-side with no extra request, mirroring "My PRs".
  const myTeamSlugs = useMemo(
    () =>
      new Set(
        (user?.teams ?? [])
          .filter((t) => t.organization_slug === orgSlug)
          .map((t) => t.team_slug),
      ),
    [user, orgSlug],
  )

  const [storedView] = useState(() => storage.getItem(VIEW_MODE_STORAGE_KEY))
  const rawView = searchParams.get('view')
  const viewMode = resolveViewMode(rawView, storedView)
  // ``inputQuery`` drives the controlled <Input>; ``debouncedQuery``
  // is what gets persisted to the URL and consumed by the filter
  // pipeline. Local input state keeps typing responsive even though
  // filtering hundreds of rows is expensive.
  const { debouncedQuery, inputQuery, setInputQuery } = useUrlSearchQuery()
  const [searchFocused, setSearchFocused] = useState(false)
  const searchInputRef = useRef<HTMLInputElement>(null)
  useSearchShortcut(searchInputRef)
  // ``useDeferredValue`` lets React render the stale filtered list
  // first (so the input never freezes), then reconcile to the new
  // ``debouncedQuery`` at a lower priority. Cheap to add and
  // additive to the debounce.
  const deferredQuery = useDeferredValue(debouncedQuery)
  const sortKey = (searchParams.get('sort') ?? 'name') as SortKey
  const sortDir = (searchParams.get('dir') ?? 'asc') as SortDir
  const teamsParam = searchParams.get('teams') ?? ''
  const typesParam = searchParams.get('types') ?? ''
  const driftsParam = searchParams.get('drifts') ?? ''
  const scoresParam = searchParams.get('scores') ?? ''
  const hasDrift = searchParams.get('has_drift') === '1'
  const hasOpenPRs = searchParams.get('has_open_prs') === '1'
  const hasMyOpenPRs = searchParams.get('has_my_open_prs') === '1'
  const hasMyTeams = searchParams.get('has_my_teams') === '1'

  const setViewMode = (v: 'grid' | 'list') => {
    storage.setItem(VIEW_MODE_STORAGE_KEY, v)
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        next.set('view', v)
        return next
      },
      { replace: true },
    )
  }

  const setSort = (key: SortKey) =>
    setSearchParams((prev) => nextSortParams(prev, key), { replace: true })

  const toggleBoolParam = (key: string) => () =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        if (prev.get(key) === '1') next.delete(key)
        else next.set(key, '1')
        return next
      },
      { replace: true },
    )
  const toggleDrift = toggleBoolParam('has_drift')
  const toggleOpenPRs = toggleBoolParam('has_open_prs')
  const toggleMyOpenPRs = toggleBoolParam('has_my_open_prs')
  const toggleMyTeams = toggleBoolParam('has_my_teams')

  const toggleFilter = (param: string, slug: string) =>
    setSearchParams(
      (prev) => {
        const next = new URLSearchParams(prev)
        const current = new Set(
          prev.get(param)?.split(',').filter(Boolean) ?? [],
        )
        if (current.has(slug)) current.delete(slug)
        else current.add(slug)
        if (current.size > 0) next.set(param, [...current].sort().join(','))
        else next.delete(param)
        return next
      },
      { replace: true },
    )

  const [newProjectDialogOpen, setNewProjectDialogOpen] = useState(false)
  const [hidden, setHidden] = useHiddenColumns('projects')

  const {
    data: projects,
    isFetching,
    isLoading,
    refetch,
  } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => getProjectsSlim(orgSlug, signal),
    queryKey: queryKeys.projectsSlim(orgSlug),
  })

  const teamOptions = useMemo(
    () =>
      Array.from(
        new Map(
          (projects ?? []).map((p) => [p.team.slug, p.team.name]),
        ).entries(),
      )
        .map(([slug, label]) => ({ label, slug }))
        .sort((a, b) => a.label.localeCompare(b.label)),
    [projects],
  )

  // fallow-ignore-next-line complexity
  const typeOptions = useMemo(() => {
    const map = new Map<string, string>()
    for (const p of projects ?? []) {
      for (const pt of p.project_types ?? []) {
        map.set(pt.slug, pt.name)
      }
    }
    return Array.from(map.entries())
      .map(([slug, label]) => ({ label, slug }))
      .sort((a, b) => a.label.localeCompare(b.label))
  }, [projects])

  // One definition of "drifted" for the badge, the ``has_drift``
  // toggle, and the drift facet: a project drifts when it exhibits at
  // least one drift pair.
  const driftedProjectIds = useMemo(() => {
    const ids = new Set<string>()
    for (const p of projects ?? []) {
      if (driftSlugsFor(p).length > 0) ids.add(p.id)
    }
    return ids
  }, [projects])
  const totalDriftProjects = driftedProjectIds.size

  const driftPairOptions = useMemo(() => {
    const seen = new Set<string>()
    for (const p of projects ?? []) {
      for (const slug of driftSlugsFor(p)) seen.add(slug)
    }
    return Array.from(seen)
      .map((slug) => ({ label: driftPairLabel(slug), slug }))
      .sort((a, b) => a.label.localeCompare(b.label))
  }, [projects])

  const teamSet = useMemo(
    () => new Set(teamsParam.split(',').filter(Boolean)),
    [teamsParam],
  )
  const typeSet = useMemo(
    () => new Set(typesParam.split(',').filter(Boolean)),
    [typesParam],
  )
  const driftSet = useMemo(
    () => new Set(driftsParam.split(',').filter(Boolean)),
    [driftsParam],
  )
  const scoreSet = useMemo(
    () => new Set(scoresParam.split(',').filter(Boolean)),
    [scoresParam],
  )

  // Search runs before the facet filters so both the visible list and
  // the dropdown counts are scoped to the query. matchSorter orders by
  // relevance and ``Array.filter`` is stable, so that order survives.
  const searchedProjects = useMemo(() => {
    const all = projects ?? []
    if (!deferredQuery) return all
    return matchSorter(all, deferredQuery, {
      keys: [
        'name',
        'slug',
        'description',
        'team.name',
        { key: (p) => (p.project_types || []).map((pt) => pt.name) },
      ],
    })
  }, [projects, deferredQuery])

  // Applies every active filter, optionally holding one facet out. The
  // dropdown counts hold their own facet out so that selecting one
  // option doesn't drop its siblings to zero — each count answers "how
  // many projects would this option give me", not "how many match now".
  // fallow-ignore-next-line complexity
  const applyFilters = useCallback(
    (list: ProjectListItem[], skip?: FacetKey) => {
      let all = list
      if (skip !== 'teams' && teamSet.size > 0) {
        all = all.filter((p) => teamSet.has(p.team.slug))
      }
      if (skip !== 'types' && typeSet.size > 0) {
        all = all.filter((p) =>
          (p.project_types ?? []).some((pt) => typeSet.has(pt.slug)),
        )
      }
      if (skip !== 'drifts' && driftSet.size > 0) {
        all = all.filter((p) => driftSlugsFor(p).some((s) => driftSet.has(s)))
      }
      if (hasOpenPRs) {
        all = all.filter((p) => (p.open_pr_count ?? 0) > 0)
      }
      if (hasMyOpenPRs) {
        all = all.filter((p) => (p.viewer_open_pr_count ?? 0) > 0)
      }
      if (hasMyTeams) {
        all = all.filter((p) => myTeamSlugs.has(p.team.slug))
      }
      if (hasDrift) {
        all = all.filter((p) => driftedProjectIds.has(p.id))
      }
      if (skip !== 'scores' && scoreSet.size > 0) {
        all = all.filter((p) => scoreSet.has(scoreBucket(p.score)))
      }
      return all
    },
    [
      teamSet,
      typeSet,
      driftSet,
      scoreSet,
      hasDrift,
      hasOpenPRs,
      hasMyOpenPRs,
      hasMyTeams,
      myTeamSlugs,
      driftedProjectIds,
    ],
  )

  const filteredProjects = useMemo(() => {
    const all = applyFilters(searchedProjects)
    // A query already ordered the list by relevance; don't re-sort it.
    if (deferredQuery) return all
    // Case-insensitive collation so "AWeber" and "aws-foo" don't end up
    // ordered before "Account" via JS's default locale-strength tiebreak.
    // Names get trimmed because some legacy data carries leading
    // whitespace that would otherwise float those rows to the top.
    const collator = new Intl.Collator('en', { sensitivity: 'base' })
    const key = (s: null | string | undefined) => (s ?? '').trim()

    // Projects with no dated drift sort last in either direction.
    const waiting =
      sortKey === 'drift'
        ? new Map(all.map((p) => [p.id, oldestPendingTime(p)]))
        : null

    // fallow-ignore-next-line complexity
    return [...all].sort((a, b) => {
      // Starred projects lead in every sort, in either direction.
      if (a.starred !== b.starred) return a.starred ? -1 : 1
      let cmp = 0
      if (waiting) {
        const ta = waiting.get(a.id) ?? null
        const tb = waiting.get(b.id) ?? null
        if (ta === null || tb === null) {
          if (ta === tb) return 0
          return ta === null ? 1 : -1
        }
        cmp = ta - tb
      } else if (sortKey === 'name')
        cmp = collator.compare(key(a.name), key(b.name))
      else if (sortKey === 'team')
        cmp = collator.compare(key(a.team.name), key(b.team.name))
      else if (sortKey === 'type') {
        const aType = (a.project_types ?? [])[0]?.name ?? ''
        const bType = (b.project_types ?? [])[0]?.name ?? ''
        cmp = collator.compare(key(aType), key(bType))
      } else if (sortKey === 'prs')
        cmp = (a.open_pr_count ?? 0) - (b.open_pr_count ?? 0)
      else if (sortKey === 'score') cmp = (a.score ?? 0) - (b.score ?? 0)
      return sortDir === 'asc' ? cmp : -cmp
    })
  }, [applyFilters, searchedProjects, deferredQuery, sortKey, sortDir])

  // Per-option match totals, one map per facet, keyed by option slug.
  const facetCounts = useMemo(() => {
    const tally = (
      facet: FacetKey,
      slugsFor: (p: ProjectListItem) => string[],
    ) => {
      const counts = new Map<string, number>()
      for (const p of applyFilters(searchedProjects, facet)) {
        for (const slug of slugsFor(p)) {
          counts.set(slug, (counts.get(slug) ?? 0) + 1)
        }
      }
      return counts
    }
    return {
      drifts: tally('drifts', driftSlugsFor),
      scores: tally('scores', (p) => [scoreBucket(p.score)]),
      teams: tally('teams', (p) => [p.team.slug]),
      types: tally('types', (p) =>
        (p.project_types ?? []).map((pt) => pt.slug),
      ),
    }
  }, [applyFilters, searchedProjects])

  const totalOpenPRs = useMemo(
    () => (projects ?? []).reduce((sum, p) => sum + (p.open_pr_count ?? 0), 0),
    [projects],
  )
  const totalMyOpenPRs = useMemo(
    () =>
      (projects ?? []).reduce(
        (sum, p) => sum + (p.viewer_open_pr_count ?? 0),
        0,
      ),
    [projects],
  )
  const totalMyTeamProjects = useMemo(
    () => (projects ?? []).filter((p) => myTeamSlugs.has(p.team.slug)).length,
    [projects, myTeamSlugs],
  )

  const scoreOptions: FilterOption[] = [
    { dotClass: 'bg-success', label: 'Healthy 85–100', slug: 'healthy' },
    { dotClass: 'bg-warning', label: 'Fair 75–84', slug: 'fair' },
    { dotClass: 'bg-danger', label: 'At risk 50–74', slug: 'at-risk' },
    {
      dotClass: 'bg-[var(--color-status-failed-dot)]',
      label: 'Unhealthy < 50',
      slug: 'unhealthy',
    },
    { dotClass: 'bg-muted-foreground', label: 'Unscored', slug: 'unscored' },
  ]
  const teamFilterOptions = withCounts(teamOptions, facetCounts.teams)
  const typeFilterOptions = withCounts(typeOptions, facetCounts.types)
  const driftFilterOptions = withCounts(driftPairOptions, facetCounts.drifts)
  const scoreFilterOptions = withCounts(scoreOptions, facetCounts.scores)

  return (
    <ZonePage
      actions={
        <Button
          className="bg-action text-action-foreground hover:bg-action-hover"
          disabled={isLoading}
          onClick={() => setNewProjectDialogOpen(true)}
          size="sm"
        >
          <Plus className="mr-2 size-4" />
          New Project
        </Button>
      }
    >
      <div className="mb-6">
        {/* Search and Filters */}
        <div className="flex items-center gap-3">
          <div className="relative w-80 shrink-0">
            <Search className="text-tertiary absolute top-1/2 left-3 size-4 -translate-y-1/2" />
            <Input
              className="pr-8 pl-9"
              onBlur={() => setSearchFocused(false)}
              onChange={(e) => setInputQuery(e.target.value)}
              onFocus={() => setSearchFocused(true)}
              placeholder="Search projects..."
              ref={searchInputRef}
              type="text"
              value={inputQuery}
            />
            {!inputQuery && !searchFocused && (
              <div className="pointer-events-none absolute top-1/2 right-2.5 -translate-y-1/2">
                <Keystroke value="/" />
              </div>
            )}
          </div>

          <div className="flex flex-1 items-center gap-2">
            <StatBadge hidden label="Healthy" value={0} variant="success" />
            <StatBadge hidden label="Deploying" value={0} variant="warning" />
            <StatBadge hidden label="Failed" value={0} variant="danger" />
            <StatBadge
              active={hasDrift}
              disabled={isLoading}
              label="Drifted"
              onClick={toggleDrift}
              value={totalDriftProjects}
              variant="amber"
            />
            <StatBadge
              active={hasOpenPRs}
              disabled={isLoading}
              label="Open PRs"
              onClick={toggleOpenPRs}
              value={totalOpenPRs}
              variant="accent"
            />
            <StatBadge
              active={hasMyOpenPRs}
              disabled={isLoading}
              label="My PRs"
              onClick={toggleMyOpenPRs}
              value={totalMyOpenPRs}
              variant="info"
            />
            <StatBadge
              active={hasMyTeams}
              disabled={isLoading}
              label="My Teams"
              onClick={toggleMyTeams}
              value={totalMyTeamProjects}
              variant="teal"
            />
          </div>

          <div className="border-secondary flex items-center overflow-hidden rounded-lg border">
            <Button
              aria-label="List view"
              className={`rounded-r-none ${viewMode === 'list' ? 'bg-amber-bg text-amber-text' : ''}`}
              disabled={isLoading}
              onClick={() => setViewMode('list')}
              size="sm"
              variant="ghost"
            >
              <List className="size-4" />
            </Button>
            <Button
              aria-label="Grid view"
              className={`rounded-l-none ${viewMode === 'grid' ? 'bg-amber-bg text-amber-text' : ''}`}
              disabled={isLoading}
              onClick={() => setViewMode('grid')}
              size="sm"
              variant="ghost"
            >
              <Grid3x3 className="size-4" />
            </Button>
          </div>

          <div className="border-secondary flex items-center overflow-hidden rounded-lg border">
            <Button
              aria-label="Refresh"
              disabled={isFetching || isLoading}
              onClick={() => refetch()}
              size="sm"
              variant="ghost"
            >
              <RefreshCw
                className={`size-4${isFetching ? ' animate-spin' : ''}`}
              />
            </Button>
          </div>

          {viewMode === 'list' && (
            <ColumnPicker
              columns={OPTIONAL_COLUMNS}
              hidden={hidden}
              onChange={setHidden}
            />
          )}
        </div>
      </div>
      {isLoading ? (
        <ProjectsSkeleton viewMode={viewMode === 'grid' ? 'grid' : 'table'} />
      ) : viewMode === 'grid' ? (
        <div className="grid grid-cols-1 gap-4 sm:grid-cols-2 lg:grid-cols-3">
          {/* fallow-ignore-next-line complexity */}
          {filteredProjects.map((project) => {
            const typeNames = (project.project_types ?? [])
              .map((pt) => pt.name)
              .join(', ')
            const meta = [typeNames, project.team.name]
              .filter(Boolean)
              .join(' · ')
            const envs = [...(project.environments ?? [])].sort(
              (a, b) =>
                (a.sort_order ?? 0) - (b.sort_order ?? 0) ||
                a.name.localeCompare(b.name),
            )
            return (
              <Card
                className="relative flex min-h-56 cursor-pointer flex-col p-5 transition-shadow hover:shadow-md"
                key={`card-${project.id}`}
              >
                <Link
                  aria-label={`View ${project.name}`}
                  className="focus-visible:ring-ring absolute inset-0 rounded-lg focus-visible:ring-2 focus-visible:outline-none"
                  to={projectPath(project)}
                />
                <div className="mb-3 flex items-start justify-between gap-3">
                  <div className="min-w-0 flex-1">
                    <div className="mb-1 flex items-center gap-1.5">
                      <h3 className="text-primary truncate font-medium">
                        {project.name}
                      </h3>
                      <StarButton project={project} />
                    </div>
                    <p className="text-tertiary text-sm">{meta}</p>
                  </div>
                  <ScoreBadge
                    score={project.score}
                    size="md"
                    variant="circle"
                  />
                </div>

                {project.description && (
                  <p className="text-secondary line-clamp-2 text-sm">
                    {project.description}
                  </p>
                )}

                <div className="border-tertiary mt-auto border-t pt-[18px]">
                  <div className="flex min-h-8 flex-wrap items-center gap-2">
                    <Link
                      aria-label={`View pull requests for ${project.name}`}
                      className={`border-accent bg-accent text-accent relative z-10 inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs ${(project.open_pr_count ?? 0) > 0 ? '' : 'pointer-events-none invisible'}`}
                      to={`${projectPath(project)}/pull-requests?state=open`}
                    >
                      <GitPullRequest className="size-3.5" />
                      <span>{project.open_pr_count ?? 0}</span>
                    </Link>
                    <Link
                      aria-label={`View your pull requests for ${project.name}`}
                      className={`border-info bg-info text-info relative z-10 inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 text-xs ${(project.viewer_open_pr_count ?? 0) > 0 ? '' : 'pointer-events-none invisible'}`}
                      to={`${projectPath(project)}/pull-requests?state=open&author=me`}
                    >
                      <User className="size-3.5" />
                      <span>{project.viewer_open_pr_count ?? 0}</span>
                    </Link>
                    <div className="ml-auto flex flex-wrap items-center gap-2">
                      <DriftCell project={project} />
                    </div>
                    {isProjectDeployable(project) && envs.length > 0 && (
                      <div className="relative z-10 ml-auto flex flex-wrap items-center gap-2">
                        {envs.map((env) => (
                          <EnvDeploymentHover
                            env={env}
                            key={env.slug}
                            latest={
                              (project.latest_deployments ?? {})[env.slug]
                            }
                            release={(project.current_releases ?? {})[env.slug]}
                          />
                        ))}
                      </div>
                    )}
                  </div>
                </div>
              </Card>
            )
          })}
        </div>
      ) : (
        <Card className="overflow-hidden">
          <div className="border-tertiary bg-secondary text-secondary flex items-stretch border-b text-sm font-medium">
            <FilterHeader
              activeFilters={teamSet}
              centerFilter={{
                activeFilters: teamSet,
                label: 'team',
                onToggle: (s) => toggleFilter('teams', s),
                options: teamFilterOptions,
                title: 'Team',
              }}
              className="w-65 shrink-0"
              hideMainFilter
              label="team"
              onSort={() => setSort('name')}
              onToggle={(s) => toggleFilter('teams', s)}
              options={teamFilterOptions}
              rightFilter={{
                activeFilters: typeSet,
                label: 'type',
                onToggle: (s) => toggleFilter('types', s),
                options: typeFilterOptions,
                title: 'Type',
              }}
              sortDir={sortDir}
              sorted={sortKey === 'name'}
            >
              Project
            </FilterHeader>
            {!hidden.includes('prs') && (
              <SortHeader
                className="w-40 shrink-0 px-6 text-center whitespace-nowrap"
                onSort={() => setSort('prs')}
                sortDir={sortDir}
                sorted={sortKey === 'prs'}
              >
                PRs
              </SortHeader>
            )}
            {!hidden.includes('deployments') && (
              <SortHeader
                className="min-w-0 flex-1 px-6 text-center whitespace-nowrap"
                filter={
                  <FilterPopover
                    activeFilters={driftSet}
                    label="drift"
                    onToggle={(s) => toggleFilter('drifts', s)}
                    options={driftFilterOptions}
                  />
                }
                onSort={() => setSort('drift')}
                sortDir={sortDir}
                sorted={sortKey === 'drift'}
                title="Sort by the oldest change waiting to move on"
              >
                Current Deployments &amp; Releases
              </SortHeader>
            )}
            {!hidden.includes('score') && (
              <SortHeader
                className="w-28 shrink-0 px-6 text-center whitespace-nowrap"
                filter={
                  <FilterPopover
                    activeFilters={scoreSet}
                    label="health score"
                    onToggle={(s) => toggleFilter('scores', s)}
                    options={scoreFilterOptions}
                  />
                }
                onSort={() => setSort('score')}
                sortDir={sortDir}
                sorted={sortKey === 'score'}
              >
                Score
              </SortHeader>
            )}
          </div>
          {/* A new search or filter starts at the top of its results. */}
          <ProjectRows
            hidden={hidden}
            key={[
              deferredQuery,
              teamsParam,
              typesParam,
              driftsParam,
              scoresParam,
              hasDrift,
              hasOpenPRs,
              hasMyOpenPRs,
              hasMyTeams,
            ].join('|')}
            projects={filteredProjects}
          />
        </Card>
      )}
      {!isLoading && filteredProjects.length === 0 && (
        <div className="py-12 text-center">
          <p className="text-tertiary">
            No projects found matching your criteria
          </p>
        </div>
      )}
      <NewProjectDialog
        isOpen={newProjectDialogOpen}
        onClose={() => setNewProjectDialogOpen(false)}
        onProjectCreated={(id) => navigate(`/projects/${id}`)}
      />
    </ZonePage>
  )
}

// Resolve a release's ``performed_by`` to an email when possible so the
// attribution chip renders a consistent display name + Gravatar:
// ``performed_by`` may be a raw remote login, an email, or an already
// resolved display name. Emails pass through; a bare login is mapped to
// the matching Imbi user's email via the local-part lookup; anything
// unmatched returns ``undefined`` so the caller falls back to the actor
// string verbatim.
export function resolveActorEmail(
  actor: null | string | undefined,
  loginToEmail: Map<string, string>,
): string | undefined {
  if (!actor) return undefined
  if (actor.includes('@')) return actor
  return loginToEmail.get(actor)
}

function abbreviateEnvName(name: string): string {
  const parts = name.trim().split(/\s+/).filter(Boolean)
  if (parts.length === 0) return ''
  if (parts.length === 1) return parts[0][0]!.toUpperCase()
  return parts.map((w) => w[0]!.toUpperCase()).join('')
}

const DRIFT_TONE: Record<
  DriftTone,
  { card: string; line: string; pill: string; tab: string; text: string }
> = {
  amber: {
    card: 'border-amber-border ring-1 ring-amber-border ring-inset',
    line: 'border-amber-border',
    pill: 'border-amber-border bg-amber-bg text-amber-text',
    tab: 'bg-amber-border',
    text: 'text-amber-text-mid',
  },
  red: {
    card: 'border-danger ring-1 ring-danger ring-inset',
    line: 'border-danger',
    pill: 'border-danger bg-danger text-danger',
    tab: 'bg-(--ds-border-danger)',
    text: 'text-danger',
  },
}

// The "BEHIND" tab and "↑ <version> waiting" footer of a card that is
// behind the one before it.
function BehindTab({ tone }: { tone: DriftTone }) {
  return (
    <span
      className={`absolute -top-2 right-2 rounded px-1.5 py-px text-[10px] leading-tight font-semibold tracking-wide text-white uppercase ${DRIFT_TONE[tone].tab}`}
    >
      Behind
    </span>
  )
}

// fallow-ignore-next-line complexity
function DeploymentCards({
  deployments,
  project,
}: {
  deployments: string | undefined
  project: ProjectListItem
}) {
  const environments = project.environments ?? []
  const releases = project.current_releases ?? {}
  const latest = project.latest_deployments ?? {}
  const sorted = sortByPipelineOrder(environments)
  const pairs = computeDriftPairs(environments, releases)
  const releaseDrifted = project.release_drifted
  const releaseSince = project.release_summary?.oldest_actionable_at
  return (
    <div className="flex w-full items-stretch justify-center-safe pt-2">
      {releaseDrifted && (
        <span className="mr-2 flex shrink-0 items-center self-center">
          <DriftPill
            label="Cut a release"
            since={releaseSince}
            to={deployments}
            tone={driftTone(releaseSince)}
          />
        </span>
      )}
      {/* fallow-ignore-next-line complexity */}
      {sorted.map((env, idx) => {
        const prev = idx > 0 ? sorted[idx - 1] : null
        const pair = prev
          ? pairs.find((p) => p.from === prev.name && p.toSlug === env.slug)
          : undefined
        // The server's verdict; ``pair`` only tells "=" from a plain line.
        const verdict = prev
          ? project.drift_pairs.find(
              (d) => d.head.slug === prev.slug && d.base.slug === env.slug,
            )
          : undefined
        const behind = !!verdict
        const since = verdict?.oldest ?? null
        const tone = driftTone(since)
        const release = releases[env.slug]
        const upstream = prev ? releases[prev.slug] : undefined
        const derived = env.label_color
          ? deriveChipColors(env.label_color, false)
          : null
        const base =
          'relative z-10 w-50 shrink-0 rounded-lg border px-3 py-2 wrap-anywhere'
        const cardClass = derived
          ? `${base}${!release ? ' border-dashed opacity-60' : ''}`
          : `${base}${release ? ' border-border bg-card' : ' border-tertiary/40 border-dashed opacity-60'}`
        const cardStyle = derived
          ? {
              backgroundColor: derived.bg,
              ...(behind ? {} : { borderColor: derived.border }),
            }
          : undefined
        return (
          <React.Fragment key={env.slug}>
            {prev &&
              (!pair ? (
                <PipelineConnector />
              ) : !pair.drifted ? (
                <EqualConnector />
              ) : behind ? (
                <PipelineConnector tone={tone}>
                  <DriftPill
                    label={`Deploy ${pair.from} to ${pair.to}`}
                    since={since}
                    to={
                      deployments &&
                      `${deployments}?env=${encodeURIComponent(pair.toSlug)}`
                    }
                    tone={tone}
                  />
                </PipelineConnector>
              ) : (
                <PipelineConnector />
              ))}
            <LinkOrDiv
              aria-label={`${deployments ? 'View ' : ''}${project.name} ${env.name} deployments: ${release ? (release.tag ?? release.committish ?? 'unknown release') : 'not deployed'}`}
              className={`${cardClass}${behind ? ` ${DRIFT_TONE[tone].card}` : ''}`}
              style={cardStyle}
              to={
                deployments &&
                `${deployments}?env=${encodeURIComponent(env.slug)}`
              }
            >
              {behind && <BehindTab tone={tone} />}
              {release ? (
                <>
                  <p className="text-secondary mb-1.5 flex items-center gap-1.5 text-sm font-medium">
                    <span
                      className="size-2 shrink-0 rounded-full"
                      style={
                        env.label_color
                          ? { backgroundColor: env.label_color }
                          : undefined
                      }
                    />
                    {env.name}
                  </p>
                  <p className="flex items-center gap-2 font-mono text-base leading-tight">
                    <ReleaseLabel release={release} />
                  </p>
                  <ReleaseStamp release={release} />
                  {behind && (
                    <WaitingLine
                      tone={tone}
                      version={upstream?.tag ?? upstream?.committish}
                    />
                  )}
                  <LatestDeploymentPill latest={latest[env.slug]} />
                </>
              ) : (
                <span className="text-tertiary flex h-full items-center justify-center text-sm">
                  no {env.name.toLowerCase()}
                </span>
              )}
            </LinkOrDiv>
          </React.Fragment>
        )
      })}
    </div>
  )
}

// The Deployments tab (and its Releases pane) exists only with a
// deployment plugin, so without one the list links nowhere.
function deploymentsHref(project: {
  has_deployment_plugin: boolean
  id: string
  slug: string
}): string | undefined {
  return project.has_deployment_plugin
    ? projectPath(project, 'deployments')
    : undefined
}

// fallow-ignore-next-line complexity
function DriftCell({ project }: { project: DriftCellProject }) {
  const { isDarkMode } = useTheme()
  // z-10 lifts the badges above the card overlay Link so their own
  // deep-links win the click.
  const badgeBaseCls =
    'inline-flex items-center rounded-md px-1.5 py-0.5 text-xs font-mono text-xs'
  const fallbackCls = 'border-amber-border bg-amber-bg text-amber-text border'
  const staleCls = `border ${DRIFT_TONE.red.pill}`

  const deployDrifted = project.drift_pairs
  const releaseDrifted = project.release_drifted

  if (deployDrifted.length === 0 && !releaseDrifted) return null

  const releaseSince = project.release_summary?.oldest_actionable_at
  const deployments = deploymentsHref(project)

  return (
    <div className="relative z-10 flex flex-row flex-wrap items-center gap-1">
      {deployDrifted.map(({ base, head, oldest: since }) => {
        const stale = driftIsStale(since)
        const derived =
          !stale && base.label_color
            ? deriveChipColors(base.label_color, isDarkMode)
            : null
        return (
          <LinkOrDiv
            aria-label={
              since
                ? `Deploy ${head.name} to ${base.name}, waiting since ${absTime(since)}`
                : `Deploy ${head.name} to ${base.name}`
            }
            className={
              stale
                ? `${badgeBaseCls} ${staleCls}`
                : derived
                  ? `${badgeBaseCls} border`
                  : `${badgeBaseCls} ${fallbackCls}`
            }
            key={`${head.name}->${base.name}`}
            style={
              derived
                ? {
                    backgroundColor: derived.bg,
                    borderColor: derived.border,
                    color: derived.fg,
                  }
                : undefined
            }
            to={
              deployments &&
              `${deployments}?env=${encodeURIComponent(base.slug)}`
            }
          >
            <span className="font-medium">Δ</span>
            <span>{abbreviateEnvName(head.name)}</span>
            <span>→</span>
            <span>{abbreviateEnvName(base.name)}</span>
            <WaitingAge since={since} />
          </LinkOrDiv>
        )
      })}
      {releaseDrifted && (
        <LinkOrDiv
          aria-label={
            releaseSince
              ? `Cut a release, waiting since ${absTime(releaseSince)}`
              : 'Cut a release'
          }
          className={`${badgeBaseCls} ${driftIsStale(releaseSince) ? staleCls : fallbackCls}`}
          to={deployments}
        >
          <span className="font-medium">Δ</span>
          <span>C</span>
          <span>→</span>
          <span>R</span>
          <WaitingAge since={releaseSince} />
        </LinkOrDiv>
      )}
    </div>
  )
}

// Human-readable name for a slug produced by ``driftSlugsFor``.
function driftPairLabel(slug: string): string {
  if (slug === 'C->R') return 'C → R (commit → release)'
  const [from, to] = slug.split('->')
  return `${abbreviateEnvName(from)} → ${abbreviateEnvName(to)}`
}

function DriftPill({
  label,
  since,
  to,
  tone,
}: {
  label: string
  since: null | string | undefined
  to: string | undefined
  tone: DriftTone
}) {
  return (
    <LinkOrDiv
      aria-label={since ? `${label}, waiting since ${absTime(since)}` : label}
      className={`relative z-10 mx-1 inline-flex items-center rounded-full border px-1.5 py-0.5 font-mono text-xs whitespace-nowrap ${DRIFT_TONE[tone].pill}`}
      to={to}
    >
      <span className="font-medium">Δ</span>
      <WaitingAge since={since} />
    </LinkOrDiv>
  )
}

// Every drift-pair slug a project currently exhibits: ``from->to`` for
// each drifted adjacent environment pair, plus the pseudo-pair ``C->R``
// when a releasable project has commits past its latest tag. Backs both
// the drift filter and the per-option counts in its popover.
function driftSlugsFor(project: ProjectListItem): string[] {
  const slugs = project.drift_pairs.map((p) => `${p.head.name}->${p.base.name}`)
  if (project.release_drifted) slugs.push('C->R')
  return slugs
}

function driftTone(since: null | string | undefined): DriftTone {
  return driftIsStale(since) ? 'red' : 'amber'
}

// fallow-ignore-next-line complexity
function EnvDeploymentHover({
  env,
  latest,
  release,
}: {
  env: {
    label_color?: null | string
    name: string
    slug: string
    sort_order?: null | number
  }
  latest?: LatestDeployment | null
  release?: {
    committish?: null | string
    deployed_at: string
    performed_by?: null | string
    tag?: null | string
  }
}) {
  const { isDarkMode } = useTheme()
  const derived = env.label_color
    ? deriveChipColors(env.label_color, isDarkMode)
    : null
  const cardStyle = derived
    ? { backgroundColor: derived.bg, borderColor: derived.border }
    : undefined
  return (
    <HoverCard openDelay={150}>
      <HoverCardTrigger asChild>
        <span>
          <EnvironmentBadge
            label_color={env.label_color}
            name={env.name}
            slug={env.slug}
          />
        </span>
      </HoverCardTrigger>
      <HoverCardContent align="center" className="w-55 overflow-hidden p-0">
        <div className="p-3" style={cardStyle}>
          <p className="text-secondary mb-1.5 flex items-center gap-1.5 text-sm font-medium">
            <span
              className="size-2 shrink-0 rounded-full"
              style={
                env.label_color
                  ? { backgroundColor: env.label_color }
                  : undefined
              }
            />
            {env.name}
          </p>
          <p className="flex items-center gap-2 font-mono text-base leading-tight font-bold">
            <ReleaseLabel release={release} />
            {release && (
              <CircleCheck className="text-success size-4 shrink-0" />
            )}
          </p>
          <ReleaseStamp release={release} />
          <LatestDeploymentPill latest={latest} />
        </div>
      </HoverCardContent>
    </HoverCard>
  )
}

function EqualConnector() {
  return (
    <PipelineConnector>
      <span className="text-tertiary mx-1.5 text-xs">=</span>
    </PipelineConnector>
  )
}

// The usual height of a table row, used until the row renders and is
// measured. A close estimate keeps the scrollbar steady.
// fallow-ignore-next-line complexity
function estimateRowHeight(
  project: ProjectListItem,
  pipelines: boolean,
): number {
  const deployable = isProjectDeployable(project)
  const cards = deployable
    ? project.environments?.length > 0
    : isProjectReleasable(project) && !!project.release_summary
  if (!pipelines || !cards) return 97
  // A card that is behind has one more line of text.
  const behind = deployable
    ? project.drift_pairs.length > 0
    : project.release_drifted
  return behind ? 156 : 132
}

// fallow-ignore-next-line complexity
function FilterHeader({
  activeFilters,
  centerFilter,
  children,
  className,
  hideMainFilter,
  label,
  onSort,
  onToggle,
  options,
  rightFilter,
  sortDir,
  sorted,
}: FilterHeaderProps) {
  return (
    <div className={`px-6 py-3${className ? ` ${className}` : ''}`}>
      <div className="flex items-center justify-between gap-0.5">
        <div className="flex items-center gap-0.5">
          <button
            className="hover:text-primary inline-flex items-center gap-1"
            onClick={onSort}
            type="button"
          >
            {children}
            {sorted ? (
              sortDir === 'asc' ? (
                <ChevronUp className="size-3.5 shrink-0" />
              ) : (
                <ChevronDown className="size-3.5 shrink-0" />
              )
            ) : (
              <ChevronsUpDown className="text-tertiary/50 size-3.5 shrink-0" />
            )}
          </button>
          {!hideMainFilter && (
            <FilterPopover
              activeFilters={activeFilters}
              label={label}
              onToggle={onToggle}
              options={options}
            />
          )}
        </div>
        {centerFilter && (
          <div className="flex items-center gap-1">
            <span className="text-tertiary text-sm font-medium">
              {centerFilter.title}
            </span>
            <FilterPopover {...centerFilter} />
          </div>
        )}
        {rightFilter && (
          <div className="flex items-center gap-1">
            <span className="text-tertiary text-sm font-medium">
              {rightFilter.title}
            </span>
            <FilterPopover {...rightFilter} />
          </div>
        )}
      </div>
    </div>
  )
}

function isProjectDeployable(project: DeliveryProject): boolean {
  return resolveDelivery(project).deployable
}

function isProjectReleasable(project: DeliveryProject): boolean {
  return resolveDelivery(project).releasable
}

// A link when there is a target, else the same box without one (a
// project without a deployment plugin has no Deployments tab).
function LinkOrDiv({
  to,
  ...props
}: {
  'aria-label': string
  children: React.ReactNode
  className: string
  style?: React.CSSProperties
  to: string | undefined
}) {
  return to ? <Link to={to} {...props} /> : <div role="group" {...props} />
}

// fallow-ignore-next-line complexity
function nextSortParams(prev: URLSearchParams, key: SortKey): URLSearchParams {
  const next = new URLSearchParams(prev)
  const curKey = (prev.get('sort') ?? 'name') as SortKey
  const curDir = (prev.get('dir') ?? 'asc') as SortDir
  const flipping = curKey === key && curDir === 'asc'
  const nextDir: SortDir = flipping ? 'desc' : 'asc'
  // Keep the URL clean when reverting to the default (name asc).
  const isDefault = key === 'name' && nextDir === 'asc'
  if (isDefault) {
    next.delete('sort')
    next.delete('dir')
    return next
  }
  next.set('sort', key)
  next.set('dir', nextDir)
  return next
}

// When the oldest change waiting behind any of the project's badges
// landed, in ms. Null when no badge has a date.
function oldestPendingTime(project: DriftCellProject): null | number {
  const dates = project.drift_pairs.map((p) => p.oldest)
  if (project.release_drifted)
    dates.push(project.release_summary?.oldest_actionable_at ?? null)
  const times = dates
    .filter((d): d is string => !!d)
    .map((d) => parseServerTs(d).getTime())
    .filter(Number.isFinite)
  return times.length > 0 ? Math.min(...times) : null
}

// The line between two cards: dashed with a Δ pill when the later card
// is behind, plain with "=" when both run the same code, plain and bare
// when they differ but CI says nothing needs promoting.
function PipelineConnector({
  children,
  tone,
}: {
  children?: React.ReactNode
  tone?: DriftTone
}) {
  const line = tone
    ? `border-t-2 border-dashed ${DRIFT_TONE[tone].line}`
    : 'border-tertiary border-t'
  return (
    <span className="flex w-24 shrink-0 items-center self-center px-1">
      <span className={`flex-1 ${line}`} />
      {children}
      <span className={`flex-1 ${line}`} />
    </span>
  )
}

// fallow-ignore-next-line complexity
function ReleaseCards({
  deployments,
  projectName,
  release_summary,
  releaseDrifted,
}: {
  deployments: string | undefined
  projectName: string
  release_summary: NonNullable<ProjectListItem['release_summary']>
  releaseDrifted: boolean
}) {
  const headSha =
    release_summary.head_short_sha ??
    release_summary.head_sha?.slice(0, 7) ??
    null
  const behind = releaseDrifted
  const since = release_summary.oldest_actionable_at
  const tone = driftTone(since)
  const viewSuffix = deployments ? ': view releases' : ''
  return (
    <div className="flex items-stretch pt-2" style={{ flexWrap: 'nowrap' }}>
      <LinkOrDiv
        aria-label={`${projectName} latest commit ${headSha ?? 'unknown'}${viewSuffix}`}
        className="border-border bg-card relative z-10 w-50 rounded-lg border px-3 py-2 wrap-anywhere"
        to={deployments}
      >
        <p className="text-secondary mb-1.5 flex items-center gap-1.5 text-sm font-medium">
          <GitCommit className="size-3 shrink-0" />
          Latest Commit
        </p>
        <p className="flex items-center gap-2 font-mono text-base leading-tight">
          <span className="text-primary">{headSha ?? '—'}</span>
        </p>
        <p className="text-tertiary mt-1 flex items-center text-xs">
          {release_summary.head_authored_at && (
            <RelativeTime value={release_summary.head_authored_at} />
          )}
        </p>
      </LinkOrDiv>
      {behind ? (
        <PipelineConnector tone={tone}>
          <DriftPill
            label="Cut a release"
            since={since}
            to={deployments}
            tone={tone}
          />
        </PipelineConnector>
      ) : release_summary.commits_since_tag === 0 ? (
        <EqualConnector />
      ) : (
        <PipelineConnector />
      )}
      <LinkOrDiv
        aria-label={`${projectName} current release ${release_summary.latest_tag ?? 'none'}${behind ? `, waiting on ${headSha ?? 'a new release'}` : ''}${viewSuffix}`}
        className={`bg-amber-bg relative z-10 w-50 rounded-lg border px-3 py-2 wrap-anywhere ${behind ? DRIFT_TONE[tone].card : 'border-amber-border'}`}
        to={deployments}
      >
        {behind && <BehindTab tone={tone} />}
        <p className="text-amber-text mb-1.5 flex items-center gap-1.5 text-sm font-medium">
          <Tag className="size-3 shrink-0" />
          Current Release
        </p>
        <p className="flex items-center gap-2 font-mono text-base leading-tight">
          <span className="text-primary">
            {release_summary.latest_tag ?? '—'}
          </span>
          {release_summary.latest_tag_sha && (
            <span className="text-tertiary text-xs font-normal">
              {release_summary.latest_tag_sha.slice(0, 7)}
            </span>
          )}
        </p>
        <p className="text-tertiary mt-1 flex items-center text-xs">
          {release_summary.latest_tag_at && (
            <RelativeTime value={release_summary.latest_tag_at} />
          )}
        </p>
        {behind && <WaitingLine tone={tone} version={headSha} />}
      </LinkOrDiv>
    </div>
  )
}

// fallow-ignore-next-line complexity
function ReleaseLabel({
  release,
}: {
  release?: null | {
    committish?: null | string
    tag?: null | string
  }
}) {
  return (
    <span className="min-w-0 flex-1">
      {release ? (
        <>
          <span className="text-primary">
            {release.tag ?? release.committish ?? '—'}
          </span>
          {release.tag && release.committish && (
            <span className="text-tertiary ml-2 text-xs font-normal">
              {release.committish}
            </span>
          )}
        </>
      ) : (
        <span className="text-tertiary text-sm font-normal">Not deployed</span>
      )}
    </span>
  )
}

// Deployment timestamp footer shared by the grid card and the hover card.
function ReleaseStamp({
  release,
}: {
  release?: null | { deployed_at: string }
}) {
  return (
    <p className="text-tertiary mt-1 flex items-center text-xs">
      {release ? (
        <RelativeTime value={release.deployed_at} />
      ) : (
        <span className="invisible">—</span>
      )}
    </p>
  )
}

// The age of the oldest waiting change, as a badge suffix.
function WaitingAge({ since }: { since: null | string | undefined }) {
  if (!since) return null
  return (
    <IconTooltip label={`Waiting since ${absTime(since)}`}>
      <span className="ml-1 opacity-75">{relTime(since)}</span>
    </IconTooltip>
  )
}

function WaitingLine({
  tone,
  version,
}: {
  tone: DriftTone
  version: null | string | undefined
}) {
  return (
    <p
      className={`mt-1 font-mono text-xs font-medium ${DRIFT_TONE[tone].text}`}
    >
      ↑ {version ?? '—'} waiting
    </p>
  )
}

// Wording for an attempt newer than the release being served, keyed by
// the API's `DeploymentStatus`. `success` cannot occur -- the newest
// success *is* the current release -- but the map stays exhaustive.
const LATEST_LABEL: Record<DeploymentStatus, string> = {
  failed: 'failed',
  in_progress: 'deploying',
  pending: 'queued',
  rolled_back: 'rolled back',
  success: 'deployed',
}

const LATEST_KIND: Record<DeploymentStatus, StatusKind> = {
  failed: 'danger',
  in_progress: 'running',
  pending: 'pending',
  rolled_back: 'danger',
  success: 'success',
}

// The environments of a deployable project, or the release of a
// releasable one. The project list and Work › Deployments show it.
// fallow-ignore-next-line complexity
export function ProjectPipeline({ project }: { project: ProjectListItem }) {
  const deployments = deploymentsHref(project)
  if (isProjectDeployable(project)) {
    return project.environments?.length > 0 ? (
      <ScrollableDeployments environments={project.environments}>
        <DeploymentCards deployments={deployments} project={project} />
      </ScrollableDeployments>
    ) : null
  }
  return isProjectReleasable(project) && project.release_summary ? (
    <div className="min-w-0 overflow-x-auto">
      <ReleaseCards
        deployments={deployments}
        projectName={project.name}
        release_summary={project.release_summary}
        releaseDrifted={project.release_drifted}
      />
    </div>
  ) : null
}

// Status affordance for a deployment attempt newer than the release the
// environment serves: a rollout in flight, or one that failed. Absent
// (and so nothing rendered) when the newest attempt is the current
// release.
function LatestDeploymentPill({
  latest,
}: {
  latest?: LatestDeployment | null
}) {
  if (!latest) return null
  const tone =
    latest.status === 'failed' || latest.status === 'rolled_back'
      ? 'border-danger bg-danger text-danger'
      : 'border-warning bg-warning text-warning'
  return (
    <p
      className={`mt-1 inline-flex items-center gap-1 rounded-md border px-1.5 py-0.5 font-mono text-xs ${tone}`}
    >
      <StatusIcon status={LATEST_KIND[latest.status]} />
      <span>{latest.tag ?? latest.committish ?? '—'}</span>
      <span>{LATEST_LABEL[latest.status]}</span>
    </p>
  )
}

// The text of a row that tells projects apart, for the browser's find.
// Words, ages, and scores that many rows share are left out.
// fallow-ignore-next-line complexity
function projectFindText(project: ProjectListItem, pipelines: boolean): string {
  const versions: (null | string | undefined)[] = []
  if (pipelines && isProjectDeployable(project)) {
    for (const { slug } of project.environments ?? []) {
      const release = project.current_releases?.[slug]
      const latest = project.latest_deployments?.[slug]
      versions.push(release?.tag, release?.committish)
      versions.push(latest?.tag ?? latest?.committish)
    }
  } else if (pipelines && isProjectReleasable(project)) {
    const summary = project.release_summary
    versions.push(
      summary?.head_short_sha ?? summary?.head_sha?.slice(0, 7),
      summary?.latest_tag,
      summary?.latest_tag_sha?.slice(0, 7),
    )
  }
  return [
    project.name,
    (project.project_types ?? []).map((pt) => pt.name).join(', '),
    project.team.name,
    ...new Set(versions),
  ]
    .filter(Boolean)
    .join('\n')
}

// The table body: only the rows in view, plus a few around them, render.
// Each other row is text that only the browser's find sees.
function ProjectRows({
  hidden,
  projects,
}: {
  hidden: string[]
  projects: ProjectListItem[]
}) {
  const scroller = useRef<HTMLDivElement>(null)
  const [focusedId, setFocusedId] = useState<string>()
  const focused = projects.findIndex((p) => p.id === focusedId)
  const pipelines = !hidden.includes('deployments')
  // Without the pipeline column a row has a different height, so it needs
  // a different key: the virtualizer caches each height by key.
  const getItemKey = useCallback(
    (index: number) => `${projects[index].id}:${pipelines}`,
    [pipelines, projects],
  )
  const virtualizer = useVirtualRows({
    count: projects.length,
    estimateSize: (index) => estimateRowHeight(projects[index], pipelines),
    getItemKey,
    // Tab enters the list at its first or last row, and goes from the
    // focused row to the next one, even when those are out of view.
    keep: [
      0,
      projects.length - 1,
      ...(focused < 0 ? [] : [focused - 1, focused, focused + 1]),
    ],
    scroller,
  })

  // When the pipeline column hides or shows, every row above changes
  // height, so scroll to keep the same project at the top of the view.
  // Until that scroll applies, the range is for the old offset: ignore it.
  const shown = useRef({ first: 0, pipelines, scrolling: false })
  useLayoutEffect(() => {
    if (shown.current.pipelines !== pipelines) {
      shown.current.pipelines = pipelines
      shown.current.scrolling = true
      virtualizer.scrollToIndex(shown.current.first, { align: 'start' })
    } else if (!shown.current.scrolling) {
      shown.current.first = virtualizer.range?.startIndex ?? 0
    }
  })

  const onFound = useCallback(
    (index: number) => scrollToFound(virtualizer, index),
    [virtualizer],
  )
  const rendered = new Map(
    virtualizer.getVirtualItems().map((item) => [item.index, item]),
  )

  return (
    <div
      className="overflow-y-auto"
      onFocus={(e) => {
        const row = e.target.closest<HTMLElement>('[data-index]')
        if (row) setFocusedId(projects[Number(row.dataset.index)]?.id)
      }}
      onScroll={() => {
        shown.current.scrolling = false
      }}
      ref={scroller}
      style={{
        maxHeight: 'calc(100vh - 320px)',
      }}
    >
      <div className="relative" style={{ height: virtualizer.getTotalSize() }}>
        {/* One loop keeps the DOM in list order, so find goes down the list. */}
        {projects.map((project, index) => {
          const item = rendered.get(index)
          return item ? (
            <div
              className={`border-tertiary absolute inset-x-0 top-0${index < projects.length - 1 ? ' border-b' : ''}`}
              data-index={index}
              key={item.key}
              ref={virtualizer.measureElement}
              style={{ transform: `translateY(${item.start}px)` }}
            >
              <ProjectListRow hidden={hidden} project={project} />
            </div>
          ) : (
            <ProjectFindStub
              index={index}
              key={getItemKey(index)}
              onFound={onFound}
              pipelines={pipelines}
              project={project}
              top={virtualizer.measurementsCache[index]?.start ?? 0}
            />
          )
        })}
      </div>
    </div>
  )
}

// fallow-ignore-next-line complexity
function resolveViewMode(
  raw: null | string,
  stored: null | string,
): 'grid' | 'list' {
  if (raw === 'grid' || raw === 'list') return raw
  if (stored === 'grid' || stored === 'list') return stored
  return 'list'
}

// Health-score bucket slug, matching the ``scoreOptions`` slugs.
function scoreBucket(score: null | number | undefined): string {
  if (score == null) return 'unscored'
  if (score >= 85) return 'healthy'
  if (score >= 75) return 'fair'
  if (score >= 50) return 'at-risk'
  return 'unhealthy'
}

function ScrollableDeployments({
  children,
  environments,
}: {
  children: React.ReactNode
  environments: unknown[]
}) {
  const scrollRef = useRef<HTMLDivElement>(null)
  const [canScrollLeft, setCanScrollLeft] = useState(false)
  const [canScrollRight, setCanScrollRight] = useState(false)

  const checkScroll = () => {
    const el = scrollRef.current
    if (!el) return
    setCanScrollLeft(el.scrollLeft > 0)
    setCanScrollRight(el.scrollLeft + el.clientWidth < el.scrollWidth - 1)
  }

  useEffect(() => {
    const el = scrollRef.current
    if (!el) return
    checkScroll()
    el.addEventListener('scroll', checkScroll)
    const ro = new ResizeObserver(checkScroll)
    ro.observe(el)
    return () => {
      el.removeEventListener('scroll', checkScroll)
      ro.disconnect()
    }
  }, [environments])

  const scroll = (dir: 'left' | 'right') => {
    const el = scrollRef.current
    if (!el) return
    el.scrollBy({ behavior: 'smooth', left: dir === 'left' ? -200 : 200 })
  }

  return (
    <div className="relative flex w-full min-w-0 items-center">
      {canScrollLeft && (
        <Button
          aria-label="Scroll left"
          className="from-card/90 text-secondary hover:text-primary absolute left-0 z-20 h-full w-auto rounded-none bg-transparent bg-linear-to-r to-transparent pr-3 pl-0.5 hover:bg-transparent"
          onClick={() => scroll('left')}
          size="icon"
          variant="ghost"
        >
          <ChevronLeft className="size-4" />
        </Button>
      )}
      <div
        className="w-full overflow-x-auto"
        ref={scrollRef}
        style={{ scrollbarWidth: 'none' }}
      >
        {children}
      </div>
      {canScrollRight && (
        <Button
          aria-label="Scroll right"
          className="from-card/90 text-secondary hover:text-primary absolute right-0 z-20 h-full w-auto rounded-none bg-transparent bg-linear-to-l to-transparent pr-0.5 pl-3 hover:bg-transparent"
          onClick={() => scroll('right')}
          size="icon"
          variant="ghost"
        >
          <ChevronRight className="size-4" />
        </Button>
      )}
    </div>
  )
}

function SortHeader({
  children,
  className,
  filter,
  onSort,
  sortDir,
  sorted,
  title,
}: SortHeaderProps) {
  return (
    <div className={`py-3${className ? ` ${className}` : ''}`}>
      <span className="inline-flex items-center gap-1">
        <MaybeTooltip label={title}>
          <button
            className="hover:text-primary inline-flex items-center gap-1"
            onClick={onSort}
            type="button"
          >
            {children}
            {sorted ? (
              sortDir === 'asc' ? (
                <ChevronUp className="size-3.5 shrink-0" />
              ) : (
                <ChevronDown className="size-3.5 shrink-0" />
              )
            ) : (
              <ChevronsUpDown className="text-tertiary/50 size-3.5 shrink-0" />
            )}
          </button>
        </MaybeTooltip>
        {filter}
      </span>
    </div>
  )
}

// Toggles the caller's star on the cached slim list.
function StarButton({
  project,
}: {
  project: Pick<ProjectListItem, 'id' | 'name' | 'starred'>
}) {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug || ''
  return (
    <ListStar
      idKey="id"
      queryKey={queryKeys.projectsSlim(orgSlug)}
      row={project}
      star={(id) => starProject(orgSlug, id)}
      unstar={(id) => unstarProject(orgSlug, id)}
    />
  )
}

// fallow-ignore-next-line complexity
function StatBadge({
  active,
  disabled,
  hidden,
  label,
  onClick,
  value,
  variant,
}: {
  active?: boolean
  disabled?: boolean
  hidden?: boolean
  label: string
  onClick?: () => void
  value: number
  variant?:
    | 'accent'
    | 'amber'
    | 'danger'
    | 'info'
    | 'success'
    | 'teal'
    | 'warning'
}) {
  if (hidden) return null
  const variantCls =
    variant === 'success'
      ? 'bg-success border-success text-success'
      : variant === 'warning'
        ? 'bg-warning border-warning text-warning'
        : variant === 'danger'
          ? 'bg-danger border-danger text-danger'
          : variant === 'accent'
            ? 'bg-accent border-accent text-accent'
            : variant === 'info'
              ? 'bg-info border-info text-info'
              : variant === 'teal'
                ? 'bg-teal border-teal text-teal'
                : variant === 'amber'
                  ? 'bg-amber-bg border-amber-border text-amber-text'
                  : 'border-secondary text-secondary'
  const interactiveCls = onClick
    ? disabled
      ? 'cursor-not-allowed opacity-50'
      : `cursor-pointer transition-shadow${active ? ' ring-2 ring-current ring-offset-2 ring-offset-background' : ' hover:ring-1 hover:ring-current hover:ring-offset-1 hover:ring-offset-background'}`
    : ''
  const content = (
    <>
      <span className={variant ? 'font-medium' : 'text-primary font-medium'}>
        {value}
      </span>
      <span>{label}</span>
    </>
  )
  const cls = `inline-flex h-10 items-center gap-1.5 rounded-md border p-3 text-xs ${variantCls} ${interactiveCls}`
  if (onClick) {
    return (
      <Button
        aria-pressed={active}
        className={`font-normal ${cls}`}
        disabled={disabled}
        onClick={onClick}
        variant="ghost"
      >
        {content}
      </Button>
    )
  }
  return <span className={cls}>{content}</span>
}

// Attaches each option's match total; slugs missing from the tally have
// no matching projects left under the other active filters.
function withCounts(
  options: FilterOption[],
  counts: Map<string, number>,
): FilterOption[] {
  return options.map((opt) => ({ ...opt, count: counts.get(opt.slug) ?? 0 }))
}

// Memoized because each scroll step renders the table body again, with a
// stub for almost every project.
const ProjectFindStub = React.memo(function ProjectFindStub({
  index,
  onFound,
  pipelines,
  project,
  top,
}: ProjectFindStubProps) {
  return (
    <FindStub
      index={index}
      onFound={onFound}
      style={{ insetInline: 0, position: 'absolute', top }}
      text={projectFindText(project, pipelines)}
    />
  )
})

// Memoized list-mode row so a parent re-render (e.g. an ``inputQuery``
// keystroke) doesn't redo the JSX for every row in the table. The
// ``project`` reference comes from a memoized filter pipeline, so as
// long as the underlying object identity is stable (it is — React Query
// returns the same array between renders), the row skips its render.
// fallow-ignore-next-line complexity
const ProjectListRow = React.memo(function ProjectListRow({
  hidden,
  project,
}: ProjectListRowProps) {
  const navigate = useNavigate()
  return (
    // Positioned cells (the deployments scroller, cards without a link)
    // cover the row link, so a click there that is not on a link or a
    // button opens the project here. The row link stays for the keyboard.
    <div
      className="hover:bg-secondary relative flex cursor-pointer items-center transition-colors"
      onClick={(e) => {
        // contains() skips clicks that bubble up from a portal (popovers).
        const target = e.target as Element
        if (e.currentTarget.contains(target) && !target.closest('a, button')) {
          void navigate(projectPath(project))
        }
      }}
    >
      <Link
        aria-label={`View ${project.name}`}
        className="focus-visible:ring-ring absolute inset-0 focus-visible:ring-2 focus-visible:outline-none"
        to={projectPath(project)}
      />
      <div className="w-65 shrink-0 px-6 py-4">
        <div className="flex items-center gap-1.5">
          <p className="text-primary font-medium">{project.name}</p>
          <StarButton project={project} />
        </div>
        {(project.project_types ?? []).length > 0 && (
          <p className="text-secondary text-xs">
            {project.project_types!.map((pt) => pt.name).join(', ')}
          </p>
        )}
        <p className="text-tertiary text-xs">{project.team.name}</p>
      </div>
      {!hidden.includes('prs') && (
        <div className="w-40 shrink-0 px-6 py-4 whitespace-nowrap">
          <div className="flex items-center justify-center gap-1.5">
            {(project.open_pr_count ?? 0) > 0 && (
              <Link
                aria-label={`View pull requests for ${project.name}`}
                className="border-accent bg-accent text-accent relative z-10 inline-flex items-center gap-1.5 rounded-md border px-2 py-1 font-mono text-xs"
                to={`${projectPath(project)}/pull-requests?state=open`}
              >
                <GitPullRequest className="size-3.5" />
                <span>{project.open_pr_count}</span>
              </Link>
            )}
            {(project.viewer_open_pr_count ?? 0) > 0 && (
              <Link
                aria-label={`View your pull requests for ${project.name}`}
                className="border-info bg-info text-info relative z-10 inline-flex items-center gap-1.5 rounded-md border px-2 py-1 font-mono text-xs"
                to={`${projectPath(project)}/pull-requests?state=open&author=me`}
              >
                <User className="size-3.5" />
                <span>{project.viewer_open_pr_count}</span>
              </Link>
            )}
          </div>
        </div>
      )}
      {!hidden.includes('deployments') && (
        <div
          className="flex min-w-0 flex-1 px-6 py-4"
          style={{ justifyContent: 'safe center' }}
        >
          <ProjectPipeline project={project} />
        </div>
      )}
      {!hidden.includes('score') && (
        <div className="flex w-28 shrink-0 justify-center px-6 py-4 whitespace-nowrap">
          <ScoreBadge score={project.score} size="md" variant="circle" />
        </div>
      )}
    </div>
  )
})
