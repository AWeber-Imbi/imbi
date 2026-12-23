import {
  type ReactNode,
  useCallback,
  useEffect,
  useMemo,
  useRef,
  useState,
} from 'react'

import { useLocation, useNavigate } from 'react-router-dom'

import { useQuery, useQueryClient } from '@tanstack/react-query'
import { formatDistanceToNow } from 'date-fns'
import {
  Check,
  Copy,
  Stethoscope as DoctorIcon,
  RefreshCw,
  Rocket,
  Settings2 as SettingsIcon,
} from 'lucide-react'

import {
  type AnalysisResultStatus,
  type AttributeContribution,
  getMyIdentities,
  getProjectAnalysis,
  getProjectBreakdown,
  getProjectPullRequests,
  getProjectSchema,
  getScoreTrend,
  listCurrentReleases,
  listIdentityPlugins,
  listIntegrations,
  listLinkDefinitions,
  listProjectDocuments,
  listProjectPlugins,
  listScoringPolicies,
  previewProjectLifecycle,
  type ScoreTrend,
} from '@/api/endpoints'
import { Breadcrumb } from '@/components/Breadcrumb'
import { DependenciesTab } from '@/components/dependencies/DependenciesTab'
import { ConnectIdentityPrompt } from '@/components/deploy/ConnectIdentityPrompt'
import {
  type DeploymentRunStarted,
  DeploymentRunWatcher,
} from '@/components/deploy/DeploymentRunWatcher'
import {
  type ReleaseBuildStarted,
  ReleaseBuildWatcher,
} from '@/components/deploy/ReleaseBuildWatcher'
import { useAdoptInFlightPromote } from '@/components/deploy/useAdoptInFlightPromote'
import { DeploymentsTab } from '@/components/deployments/DeploymentsTab'
import { ProjectDocumentsTab } from '@/components/documents/ProjectDocumentsTab'
import { ProjectErrorsTab } from '@/components/errors/ProjectErrorsTab'
import { MemoryPanel } from '@/components/memory/MemoryPanel'
import { OperationsLog } from '@/components/OperationsLog'
import { CardBar, CardBarLink } from '@/components/project/CardBar'
import { ConfigurationTab } from '@/components/project/ConfigurationTab'
import {
  HealthCard,
  HealthCardSkeleton,
  scoreContributions,
  type ScoredContribution,
} from '@/components/project/HealthCard'
import { IncidentsTab } from '@/components/project/IncidentsTab'
import { LogsTab } from '@/components/project/LogsTab'
import { ProjectPullRequestsTab } from '@/components/project/ProjectPullRequestsTab'
import { ProjectTicketsTab } from '@/components/project/ProjectTicketsTab'
import { ProjectActivityLog } from '@/components/ProjectActivityLog'
import {
  GENERAL,
  ProjectAttributesSection,
  withGeneral,
} from '@/components/ProjectAttributesSection'
import { ProjectDoctorTab } from '@/components/ProjectDoctorTab'
import {
  EnvironmentCount,
  ProjectEnvironmentsCard,
} from '@/components/ProjectEnvironmentsCard'
import { ProjectRelationshipsTab } from '@/components/ProjectRelationshipsTab'
import { ProjectSettingsTab } from '@/components/ProjectSettingsTab'
import {
  RELEASE_IDLE,
  type ReleaseInFlightState,
  useReleaseInFlightState,
} from '@/components/releases/releaseInFlight'
import { ReleaseInFlightBanner } from '@/components/releases/ReleaseInFlightBanner'
import { ReleasesTab } from '@/components/releases/ReleasesTab'
import { useReleaseBlockMutation } from '@/components/releases/useReleaseBlockMutation'
import { RelocatePreviewDialog } from '@/components/RelocatePreviewDialog'
import { ScoreHistoryTab } from '@/components/ScoreHistoryTab'
import { Button } from '@/components/ui/button'
import { Card, CardContent } from '@/components/ui/card'
import { InlineMultiSelect } from '@/components/ui/inline-edit/InlineMultiSelect'
import { InlineSelect } from '@/components/ui/inline-edit/InlineSelect'
import { InlineText } from '@/components/ui/inline-edit/InlineText'
import { InlineTextarea } from '@/components/ui/inline-edit/InlineTextarea'
import { Sk, Swap } from '@/components/ui/skeleton'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import {
  IconTooltip,
  Tooltip,
  TooltipContent,
  TooltipProvider,
  TooltipTrigger,
} from '@/components/ui/tooltip'
import { useOrganization } from '@/contexts/OrganizationContext'
import { ProjectRepoProvider } from '@/contexts/ProjectRepoContext'
import { useBalancedEnvLayout } from '@/hooks/useBalancedEnvLayout'
import { useClipboard } from '@/hooks/useClipboard'
import { useFitsBeside } from '@/hooks/useFitsBeside'
import { useHasPermission } from '@/hooks/useHasPermission'
import { useProjectTypes, useTeams } from '@/hooks/useOrgResources'
import { useProjectDriftVerdicts } from '@/hooks/useProjectDriftVerdicts'
import { useProjectPatch } from '@/hooks/useProjectPatch'
import { resolveDelivery } from '@/lib/delivery'
import { formatDateTime } from '@/lib/formatDate'
import { projectRepoUrl } from '@/lib/github-refs'
import { getIcon, useIconRegistryVersion } from '@/lib/icons'
import { settingsPath } from '@/lib/nav'
import { projectPath } from '@/lib/project-path'
import { treatNotFoundAsNull } from '@/lib/queryHelpers'
import { queryKeys } from '@/lib/queryKeys'
import { sanitizeHttpUrl, sortEnvironments } from '@/lib/utils'
import type { LatestDeployment, LifecyclePreviewEntry, Project } from '@/types'

// ponytail: a deploy attempt still pending after this long is treated as
// stuck, so a lost status update cannot disable deploys forever. Raise it
// if real rollouts take longer.
const DEPLOY_STUCK_MS = 60 * 60 * 1000

interface ProjectDetailProps {
  initialSubAction?: string
  initialSubId?: string
  initialTab?: string
  project: Project
}

const VALID_TABS = [
  'overview',
  'configuration',
  'dependencies',
  'deployments',
  'relationships',
  'logs',
  'incidents',
  'documents',
  'errors',
  'memory',
  'operations-log',
  'pull-requests',
  'score-history',
  'doctor',
  'settings',
  'tickets',
] as const

type TabType = (typeof VALID_TABS)[number]

// The tab row shows these groups; a group with more than one tab shows its
// tabs in a second row. A group with no label has one tab and uses the
// label of that tab. Each tab keeps its own URL.
const TAB_GROUPS: { label?: string; tabs: TabType[] }[] = [
  { tabs: ['overview'] },
  { label: 'Graph', tabs: ['relationships', 'dependencies'] },
  { tabs: ['deployments'] },
  { tabs: ['pull-requests'] },
  {
    label: 'Operations',
    tabs: [
      'configuration',
      'errors',
      'logs',
      'incidents',
      'operations-log',
      'tickets',
    ],
  },
  { tabs: ['documents'] },
  { tabs: ['memory'] },
  { label: 'Health', tabs: ['score-history', 'doctor'] },
]

const VALID_TAB_SET: Set<string> = new Set(VALID_TABS)

// Release-only and deployable projects share the ``deployments`` slug; the
// project type decides whether it shows the Releases or Deployments pane.
// ``releases`` was the release-only slug before that, and ``deploy/<env>``
// and ``promote/<env>`` opened a since-removed modal, so old links redirect.
const TAB_ALIASES: Record<string, TabType> = {
  deploy: 'deployments',
  promote: 'deployments',
  releases: 'deployments',
}

// fallow-ignore-next-line complexity
export function ProjectDetail({
  initialSubAction,
  initialSubId,
  initialTab,
  project,
}: ProjectDetailProps) {
  const { selectedOrganization } = useOrganization()
  const orgSlug = selectedOrganization?.slug || ''
  const { patch, pendingPaths } = useProjectPatch(orgSlug, project.id)
  // When a project-type change would relocate a backing remote, hold the
  // pending slugs + the relocating plugins here to drive the opt-in
  // confirmation dialog (null = no pending relocate decision).
  const [relocatePreview, setRelocatePreview] = useState<null | {
    entries: LifecyclePreviewEntry[]
    slugs: string[]
  }>(null)
  // Tracks the in-flight lifecycle-preview request so a later commit can
  // cancel an earlier one and we can ignore superseded responses (which
  // would otherwise reopen the dialog with stale slugs).
  const previewRequestRef = useRef<AbortController | null>(null)
  const navigate = useNavigate()
  const { search } = useLocation()
  const { copied: copiedProjectId, copy: copyProjectId } = useClipboard()

  const projectBase = projectPath(project)
  const resolvedTab = initialTab ? (TAB_ALIASES[initialTab] ?? initialTab) : ''
  const activeTab: TabType = VALID_TAB_SET.has(resolvedTab)
    ? (resolvedTab as TabType)
    : 'overview'

  const handleTabChange = (value: string) => {
    const path = value === 'overview' ? projectBase : `${projectBase}/${value}`
    navigate(path, { replace: true })
  }

  const sortedEnvironments = useMemo(
    () => sortEnvironments(project.environments || []),
    [project.environments],
  )

  // Decides whether the Environments card nests under Project details or spans
  // the full width below both overview columns (see hook for the rule).
  const {
    activityHeaderRef,
    activityInnerRef,
    activityMaxHeightPx,
    detailsRef,
    healthRef,
    spanFull: envSpanFull,
  } = useBalancedEnvLayout()
  const titleRowRef = useRef<HTMLDivElement>(null)
  const nameRef = useRef<HTMLDivElement>(null)
  const descriptionMeasureRef = useRef<HTMLSpanElement>(null)
  const descriptionBeside = useFitsBeside(
    titleRowRef,
    nameRef,
    descriptionMeasureRef,
  )

  // Declared here, ahead of its comment below, so the poll can read it.
  const [activeRuns, setActiveRuns] = useState<
    (DeploymentRunStarted & { startedMs: number })[]
  >([])
  const { data: currentReleases = [], isPending: releasesPending } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) => listCurrentReleases(orgSlug, project.id, signal),
    queryKey: ['currentReleases', orgSlug, project.id],
    // Poll while a deploy runs, so the banner and the disabled deploy
    // buttons clear when it settles, also after a reload with no watcher.
    // Poll slowly while idle, so a deploy started elsewhere shows up.
    // A run this page dispatched counts too: its attempt can be missing
    // from the first responses, until it hits DEPLOY_STUCK_MS.
    refetchInterval: (q) =>
      activeRuns.some(
        (r) =>
          r.originProjectId === project.id &&
          Date.now() < r.startedMs + DEPLOY_STUCK_MS,
      ) || q.state.data?.some((row) => isDeployInFlight(row.latest_deployment))
        ? 6000
        : 30000,
  })

  const deploymentStatus: Record<
    string,
    {
      ciStatus: 'fail' | 'pass' | 'warn' | null
      // Null when the environment has no serving release yet: its
      // first-ever deployment is still in flight, or it failed.
      committish: null | string
      latest: LatestDeployment | null
      notes: null | string
      performedBy: null | string
      performedByEmail: null | string
      runUrl: null | string
      status: string
      tag: null | string
      updated: null | string
    }
    // fallow-ignore-next-line complexity
  > = useMemo(() => {
    const out: Record<
      string,
      {
        ciStatus: 'fail' | 'pass' | 'warn' | null
        committish: null | string
        latest: LatestDeployment | null
        notes: null | string
        performedBy: null | string
        performedByEmail: null | string
        runUrl: null | string
        status: string
        tag: null | string
        updated: null | string
      }
    > = {}
    for (const row of currentReleases) {
      // A serving release is not required: an environment whose
      // first-ever deployment is in flight or failed has no current
      // release, and dropping it here rendered nothing at all for it
      // while the projects list showed the attempt.
      const serving = row.release && row.last_event_at ? row.release : null
      if (!serving && !row.latest_deployment) continue
      // ``ci_status === 'unknown'`` is the API's null-equivalent;
      // collapse it so we don't render a useless gray dot.
      const ci =
        row.ci_status && row.ci_status !== 'unknown' ? row.ci_status : null
      out[row.environment.slug] = {
        ciStatus: ci,
        committish: serving?.committish ?? null,
        latest: row.latest_deployment ?? null,
        notes: serving?.description ?? null,
        performedBy: row.performed_by ?? null,
        performedByEmail: row.performed_by_email ?? null,
        runUrl: row.external_run_url,
        // Only the serving release's status: an environment with only an
        // attempt has no release lifecycle state to show, and the
        // attempt carries its own badge.
        status: serving ? (row.current_status ?? '') : '',
        tag: serving?.tag ?? null,
        updated:
          serving && row.last_event_at
            ? formatDistanceToNow(new Date(row.last_event_at), {
                addSuffix: true,
              })
            : null,
      }
    }
    return out
  }, [currentReleases])

  // Redirect to clean URL when the tab slug is invalid.
  useEffect(() => {
    if (initialTab && initialTab in TAB_ALIASES) {
      navigate(
        {
          pathname: `${projectBase}/${TAB_ALIASES[initialTab]}`,
          search,
        },
        { replace: true },
      )
      return
    }
    if (initialTab && !VALID_TAB_SET.has(initialTab)) {
      navigate(projectBase, { replace: true })
    }
  }, [initialTab, navigate, projectBase, search])

  const { data: linkDefs = [], isPending: linkDefsPending } = useQuery({
    enabled: !!orgSlug,
    queryFn: ({ signal }) => listLinkDefinitions(orgSlug, signal),
    queryKey: ['linkDefinitions', orgSlug],
  })

  // Org integrations supply the name/icon for integration dashboard links in
  // the header bar; shares IntegrationsCard's cache key.
  const { data: orgIntegrations = [], isPending: orgIntegrationsPending } =
    useQuery({
      enabled: !!orgSlug,
      queryFn: ({ signal }) => listIntegrations(orgSlug, signal),
      queryKey: ['integrations', orgSlug],
      staleTime: 60 * 1000,
    })

  // Overview-tab-only queries: skip when the user lands on a deeper tab
  // (e.g. /projects/:id/logs via deep link) — the overview cards that
  // consume these aren't mounted in that case.
  const { data: scoreTrend, isPending: scoreTrendPending } = useQuery({
    enabled: !!orgSlug && !!project.id && activeTab === 'overview',
    queryFn: ({ signal }) => getScoreTrend(orgSlug, project.id, 30, signal),
    queryKey: ['scoreTrend', orgSlug, project.id],
    staleTime: 5 * 60 * 1000,
  })

  const { data: projectWithBreakdown, isLoading: breakdownLoading } = useQuery({
    enabled:
      !!orgSlug &&
      !!project.id &&
      project.score != null &&
      activeTab === 'overview',
    queryFn: ({ signal }) => getProjectBreakdown(orgSlug, project.id, signal),
    queryKey: ['projectBreakdown', orgSlug, project.id],
    staleTime: 5 * 60 * 1000,
  })
  const scoreBreakdown = projectWithBreakdown?.breakdown
  // The policies give "Update to X" text where a policy has no hint.
  // Only some roles can read them; the card works without them.
  const canReadPolicies = useHasPermission('scoring_policy:read', orgSlug)
  const canReadTickets = useHasPermission('ticket:read', orgSlug)
  const canReadErrors = useHasPermission('error:read', orgSlug)
  const canReadMemory = useHasPermission('memory:read', orgSlug)
  const { data: scoringPolicies } = useQuery({
    enabled: canReadPolicies && activeTab === 'overview',
    queryFn: ({ signal }) => listScoringPolicies(signal),
    queryKey: ['scoringPolicies'],
    staleTime: 5 * 60 * 1000,
  })
  const policiesHref = canReadPolicies
    ? settingsPath('scoring-policies')
    : undefined
  const policyBySlug = useMemo(
    () => new Map((scoringPolicies ?? []).map((p) => [p.slug, p])),
    [scoringPolicies],
  )
  // Two policies can score one field: the field shows their sum.
  const fieldScores = useMemo(() => {
    const byField = new Map<string, ScoredContribution>()
    for (const sc of scoreContributions(
      scoreBreakdown?.attribute_contributions ?? [],
    )) {
      const name = sc.contribution.attribute_name
      if (!name) continue
      const prev = byField.get(name)
      byField.set(
        name,
        prev
          ? {
              ...prev,
              atMax: prev.atMax && sc.atMax,
              earned: prev.earned + sc.earned,
              full: prev.full + sc.full,
              gain: prev.gain + sc.gain,
            }
          : sc,
      )
    }
    return byField
  }, [scoreBreakdown])
  const showScoredField = (c: AttributeContribution) => {
    // Without its data (still loading, or failed) the target row is not
    // drawn, so whether it exists is unknown: do nothing.
    const unknown = c.link_slug
      ? linkDefsPending || orgIntegrationsPending
      : !projectSchema
    if (unknown) return
    // A link that is not shown, or a field with no row here (url,
    // description): open Settings, where it can be set. An integration's
    // dashboard link is keyed ``service:<slug>``.
    const el = c.link_slug
      ? externalLinks.some(
          (l) => l.key === c.link_slug || l.key === `service:${c.link_slug}`,
        )
        ? document.getElementById('project-links')
        : null
      : document.getElementById(`field-${c.attribute_name}`)
    if (!el) {
      handleTabChange('settings')
      return
    }
    el.scrollIntoView({ behavior: 'smooth', block: 'center' })
    // Flash the row: when it is already on screen, the scroll alone
    // shows nothing.
    if (window.matchMedia('(prefers-reduced-motion: reduce)').matches) return
    el.animate(
      [
        { backgroundColor: 'var(--background-color-amber-bg)' },
        { backgroundColor: 'transparent' },
      ],
      { duration: 1600, easing: 'ease-out' },
    )
  }

  // Drives the Doctor tab icon color. A 404 from the API means no
  // report has been generated yet — render that as null instead of
  // throwing.
  const { data: doctorReport } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) =>
      treatNotFoundAsNull(() =>
        getProjectAnalysis(orgSlug, project.id, signal),
      ),
    queryKey: ['projectAnalysis', orgSlug, project.id],
    staleTime: 60 * 1000,
  })
  const doctorOverallStatus: AnalysisResultStatus | null =
    doctorReport?.overall_status ?? null
  const doctorIconClass =
    doctorOverallStatus === 'fail'
      ? 'text-danger'
      : doctorOverallStatus === 'warn'
        ? 'text-warning'
        : doctorOverallStatus === 'pass'
          ? 'text-success'
          : 'text-tertiary'
  // Capture the score present at page load so intra-session changes are visible
  // even when the 30d baseline equals the current live score.
  const sessionBaseScore = useRef<null | number>(project.score ?? null)

  // Active deployment runs (one watcher per entry).  Pushed by the
  // Deployments tab's onRunStarted callback; the watcher itself
  // calls back to remove its entry once the run reaches a terminal
  // state.  Refreshes the release-train view too so the freshly
  // recorded ``DeploymentEvent.status`` flips out of ``in_progress``.
  const queryClient = useQueryClient()
  const handleRunStarted = useCallback((run: DeploymentRunStarted) => {
    setActiveRuns((prev) =>
      prev.some((r) => r.runId === run.runId)
        ? prev
        : [...prev, { ...run, startedMs: Date.now() }],
    )
  }, [])
  const [isRefreshing, setIsRefreshing] = useState(false)
  const handleRefresh = useCallback(async () => {
    setIsRefreshing(true)
    try {
      // Reload everything scoped to this project (detail, releases,
      // events, score trends/breakdown, plugins, schema, …) — every
      // query whose key carries this project id. Org-level lookups
      // (link defs, scoring policies, identity plugins) are left alone.
      // The Tickets tab keys its queries by the org, with the project id
      // inside the params, so the org's ticket lists reload too, and so
      // do its ticket details: a closed ticket's detail does not poll.
      // Memory keys carry the project folder path, not the project id.
      const memoryFolder = `projects/${project.slug}/`
      await Promise.all([
        queryClient.invalidateQueries({
          predicate: (q) =>
            q.queryKey.includes(project.id) ||
            (q.queryKey[0] === 'memory' &&
              String(q.queryKey[3]).startsWith(memoryFolder)),
        }),
        queryClient.invalidateQueries({ queryKey: queryKeys.tickets(orgSlug) }),
        queryClient.invalidateQueries({ queryKey: queryKeys.ticket(orgSlug) }),
      ])
    } finally {
      setIsRefreshing(false)
    }
  }, [queryClient, orgSlug, project.id, project.slug])
  const handleRunTerminal = useCallback(
    (runId: string) => {
      // Invalidate the originating project's release cache rather than
      // the currently-mounted project, so promotions trigger from one
      // project but settle while viewing another still refresh
      // correctly.
      setActiveRuns((prev) => {
        const settled = prev.find((r) => r.runId === runId)
        if (settled) {
          void queryClient.invalidateQueries({
            queryKey: [
              'currentReleases',
              settled.originOrgSlug,
              settled.originProjectId,
            ],
          })
        }
        return prev.filter((r) => r.runId !== runId)
      })
    },
    [queryClient],
  )
  // In-flight dispatch-driven promotes (one ReleaseBuildWatcher each).
  // Keyed on the toast id rather than a run id: the build phase has no
  // Deployment, and the workflow run id can be absent on appliances
  // whose dispatch answers without one.
  const [activeBuilds, setActiveBuilds] = useState<ReleaseBuildStarted[]>([])
  const handleBuildStarted = useCallback((build: ReleaseBuildStarted) => {
    setActiveBuilds((prev) =>
      prev.some((b) => b.toastId === build.toastId) ? prev : [...prev, build],
    )
  }, [])
  const handleBuildTerminal = useCallback(
    (toastId: number | string) => {
      setActiveBuilds((prev) => {
        const settled = prev.find((b) => b.toastId === toastId)
        if (settled) {
          // A finished promote moved the release *and* the deployment,
          // so refresh both the release train and the project's own
          // views for whichever project triggered it.
          void queryClient.invalidateQueries({
            queryKey: [
              'currentReleases',
              settled.originOrgSlug,
              settled.originProjectId,
            ],
          })
          void queryClient.invalidateQueries({
            predicate: (q) => q.queryKey.includes(settled.originProjectId),
          })
        }
        return prev.filter((b) => b.toastId !== toastId)
      })
    },
    [queryClient],
  )
  // `promote-status` reports the environment as a slug; the toast wants
  // the name the rest of the UI shows.
  const envNameForSlug = useCallback(
    (slug: null | string) =>
      slug
        ? (sortedEnvironments.find((env) => env.slug === slug)?.name ?? slug)
        : null,
    [sortedEnvironments],
  )
  // A promote this page is already following, either from the click that
  // dispatched it or from the mount-time adopt below.
  const watchingBuild = activeBuilds.some(
    (b) => b.originProjectId === project.id,
  )
  // A promote outlives the page that started it, so ask on mount whether
  // one is already running rather than only learning about it from the
  // click that dispatched it. Without this a reload mid-promote loses
  // the watcher for good.
  useAdoptInFlightPromote({
    enabled: !!orgSlug && !!project.id,
    envName: envNameForSlug,
    hasActiveBuild: watchingBuild,
    onBuildStarted: handleBuildStarted,
    orgSlug,
    projectId: project.id,
  })

  // One derived answer to "is a release running right now?", handed to
  // every affordance that could start another. Until this landed the only
  // trace of a dispatched promote was a toast, so the release form
  // re-enabled seconds after a cut -- over the same drift and the same
  // suggested tag -- and a second click cut the tag twice.
  //
  // Passed down rather than published through context: the release form
  // that reads it is one hop away (ReleasesTab already takes its props
  // from here), and the deployments cards take it folded into the
  // `canTrigger` they already have.
  const releaseInFlight = useReleaseInFlightState({
    enabled: !!orgSlug && !!project.id,
    envName: envNameForSlug,
    orgSlug,
    projectId: project.id,
    // A cut dispatched from this page has to reach the banner without a
    // reload: an idle status turns the poll off, so the watcher's own
    // knowledge that something is running is what turns it back on.
    watching: watchingBuild,
  })
  // A plain deploy (not a promote) in flight. `promote-status` above
  // does not see it, so it comes from a run this page dispatched or an
  // attempt the server still reports as unsettled. Both sources expire
  // at DEPLOY_STUCK_MS; `now` ticks at the next expiry so the gate
  // clears without a reload.
  const [now, setNow] = useState(() => Date.now())
  const deployDeadlines = useMemo(
    () => [
      ...activeRuns
        .filter((r) => r.originProjectId === project.id)
        .map((r) => r.startedMs + DEPLOY_STUCK_MS),
      ...currentReleases.map((r) => deployDeadline(r.latest_deployment)),
    ],
    [activeRuns, currentReleases, project.id],
  )
  useEffect(() => {
    const next = Math.min(
      ...deployDeadlines.filter((d): d is number => d !== null && d > now),
    )
    if (!Number.isFinite(next)) return
    const timer = setTimeout(() => setNow(Date.now()), next - Date.now())
    return () => clearTimeout(timer)
  }, [deployDeadlines, now])
  const promoteDeploying = releaseInFlight.phase === 'deploying'
  const deployInFlight = useMemo<null | ReleaseInFlightState>(() => {
    // A promote's own Deployment also shows in `latest_deployment`; the
    // promote banner already covers it, so show one banner, not two.
    if (promoteDeploying) return null
    const run = activeRuns.find(
      (r) =>
        r.originProjectId === project.id && now < r.startedMs + DEPLOY_STUCK_MS,
    )
    // With a local run, take only the row for the same environment. The
    // row has no attempt identity, so it can be another concurrent
    // attempt. With a local run, the start time comes from the run and
    // the banner shows no tag.
    const row = currentReleases.find(
      (r) =>
        isDeployInFlight(r.latest_deployment, now) &&
        (!run || r.environment.name === run.envName),
    )
    if (!run && !row) return null
    const latest = row?.latest_deployment
    const runUrl = sanitizeHttpUrl(run?.runUrl)
    const latestUrl = sanitizeHttpUrl(latest?.run_url)
    // Show the details of the attempt that the link opens. A local run
    // without a URL gives way to the row, which can be another attempt.
    const shown = run && (runUrl || !latestUrl) ? run : undefined
    return {
      ...RELEASE_IDLE,
      blocked: true,
      envName: row?.environment.name ?? run?.envName ?? null,
      phase: 'deploying',
      runUrl: shown ? runUrl : latestUrl,
      startedAt: shown
        ? new Date(shown.startedMs).toISOString()
        : (latest?.started_at ?? latest?.deployed_at ?? null),
      tag: shown
        ? null
        : (latest?.tag ?? latest?.committish?.slice(0, 7) ?? null),
    }
  }, [activeRuns, currentReleases, now, project.id, promoteDeploying])

  const { isPending: unblockPending, unblock } = useReleaseBlockMutation({
    // The banner's `build_failed` comes from `promote-status`, which the
    // unblock does not rewrite — dismiss it so the page stops claiming
    // the tag is blocked after the operator just unblocked it.
    onUnblocked: releaseInFlight.dismiss,
    orgSlug,
    projectId: project.id,
  })

  // Overview-only: feeds ProjectAttributesSection inside <TabsContent
  // value="overview">. The other tabs render their own components.
  const { data: projectSchema, isPending: projectSchemaPending } = useQuery({
    enabled: !!orgSlug && !!project.id && activeTab === 'overview',
    queryFn: ({ signal }) => getProjectSchema(orgSlug, project.id, signal),
    queryKey: ['projectSchema', orgSlug, project.id],
  })

  const { data: teams = [] } = useTeams(orgSlug)
  const { data: projectTypes = [] } = useProjectTypes(orgSlug)
  const { data: projectDocuments = [] } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) =>
      listProjectDocuments(orgSlug, project.id, undefined, signal),
    queryKey: ['projectDocuments', orgSlug, project.id],
  })
  // Drives whether the Configuration / Logs tabs are surfaced. Only
  // treat the absence of a plugin as authoritative once the assignments
  // lookup has actually succeeded — a still-loading or errored query
  // must not render the tab as "no plugin", because that would silently
  // strip an existing tab and leave a deep-link landing on a blank
  // pane. While the query is unresolved or failed, we hold both flags
  // back; the redirect effect already waits on success before rerouting.
  // `select` derives the tab-presence flags + deployment plugin once per
  // payload change, instead of recomputing them on every render (the
  // previous code walked `projectPlugins` four times per render via
  // .some/.find).
  const {
    data: projectPluginsView,
    isFetched: projectPluginsFetched,
    isSuccess: projectPluginsSuccess,
  } = useQuery({
    enabled: !!orgSlug && !!project.id,
    queryFn: ({ signal }) => listProjectPlugins(orgSlug, project.id, signal),
    queryKey: ['project-plugins', orgSlug, project.id],
    select: (plugins) => ({
      deploymentPlugin: plugins.find((a) => a.plugin_type === 'deployment'),
      hasConfigurationPlugin: plugins.some(
        (a) => a.plugin_type === 'configuration',
      ),
      hasIncidentsPlugin: plugins.some((a) => a.plugin_type === 'incidents'),
      hasLifecyclePlugin: plugins.some((a) => a.plugin_type === 'lifecycle'),
      hasLogsPlugin: plugins.some((a) => a.plugin_type === 'logs'),
    }),
    staleTime: 5 * 60 * 1000,
  })
  const hasConfigurationPlugin =
    projectPluginsSuccess &&
    (projectPluginsView?.hasConfigurationPlugin ?? false)
  const hasLogsPlugin =
    projectPluginsSuccess && (projectPluginsView?.hasLogsPlugin ?? false)
  const hasIncidentsPlugin =
    projectPluginsSuccess && (projectPluginsView?.hasIncidentsPlugin ?? false)
  const hasLifecyclePlugin =
    projectPluginsSuccess && (projectPluginsView?.hasLifecyclePlugin ?? false)
  const deploymentPlugin = projectPluginsSuccess
    ? projectPluginsView?.deploymentPlugin
    : undefined
  const deploymentIdentityPluginId =
    deploymentPlugin?.identity_plugin_id ?? null

  // Build-and-release-only projects: a deployment plugin is assigned, the
  // project is ``releasable`` (library / image — published via tag + GitHub
  // release with no deploy step) and not ``deployable``, so the "Releases"
  // tab shows. The flags come from the project types unless the project's
  // ``delivery_mode`` setting overrides them; ``disabled`` clears both,
  // which hides both panes. A project that carries both kinds of type is
  // deployable, which matches the API (``_project_is_deployable``) and the
  // Doctor tab.
  const { deployable: isDeployable, releasable: isReleasable } =
    resolveDelivery(project)
  const isReleaseOnly = !!deploymentPlugin && isReleasable && !isDeployable

  // Per-user identity connections — used to gate deploy/promote on the
  // current user actually having an active connection to the deployment
  // provider. Without this, chips render as buttons that 401 on click.
  // Fetch any time a deployment plugin exists so we can also surface the
  // identity-plugin label in the "connect to ..." banner even when the
  // assignment lacks an explicit identity_plugin_id.
  const {
    data: myIdentities,
    isError: myIdentitiesError,
    isLoading: myIdentitiesLoading,
    isSuccess: myIdentitiesSuccess,
  } = useQuery({
    enabled: !!deploymentPlugin,
    queryFn: ({ signal }) => getMyIdentities(signal),
    queryKey: ['my-identities'],
    staleTime: 5 * 60 * 1000,
  })
  // Look up the identity plugin's display label so the banner names the
  // provider the user actually has to authenticate against (e.g.
  // "GitHub Enterprise Cloud") rather than the deployment plugin label.
  // Fetch whenever a deployment plugin is present so the catalog is
  // available — we may need it even before ``deploymentIdentityPluginId``
  // resolves on the first render.
  const {
    data: identityPlugins,
    isError: identityPluginsError,
    isLoading: identityPluginsLoading,
  } = useQuery({
    enabled: !!orgSlug && !!deploymentPlugin,
    queryFn: ({ signal }) => listIdentityPlugins(orgSlug, signal),
    queryKey: ['identity-plugins', orgSlug],
    staleTime: 5 * 60 * 1000,
  })

  // Resolve the identity plugin we expect the user to authenticate
  // against. Prefer the explicit binding on the merged assignment; fall
  // back to a sibling identity plugin whose slug shares a prefix with
  // the deployment plugin's slug (e.g. ``github-enterprise-cloud`` ↔
  // ``github-deployment-ec``). The fallback covers the case where the
  // project-type assignment didn't bind an identity plugin but a
  // matching one exists in the org's plugin catalog.
  // fallow-ignore-next-line complexity
  const resolvedIdentityPlugin = useMemo(() => {
    if (!deploymentPlugin) return null
    const catalog = identityPlugins ?? []
    if (deploymentIdentityPluginId) {
      const match = catalog.find(
        (p) => p.plugin_id === deploymentIdentityPluginId,
      )
      if (match) return match
    }
    if (catalog.length === 0) return null
    const dSlug = deploymentPlugin.plugin_slug
    const dHead = dSlug.split('-')[0] ?? ''
    return (
      catalog.find((p) => dSlug.startsWith(p.plugin_slug)) ??
      catalog.find((p) => p.plugin_slug.startsWith(dHead)) ??
      null
    )
  }, [deploymentPlugin, deploymentIdentityPluginId, identityPlugins])

  // A deployment plugin ALWAYS needs an identity connection — without an
  // active connection to the resolved identity plugin we keep the chips
  // non-interactive (the API would 401 anyway). Distinguish the three
  // not-ready states so the banner doesn't tell already-connected users
  // to "connect" while queries are still in flight or failing.
  const isUserConnectedToDeployment =
    !!resolvedIdentityPlugin &&
    myIdentitiesSuccess &&
    (myIdentities ?? []).some(
      (i) =>
        i.plugin === resolvedIdentityPlugin.plugin_slug &&
        i.status === 'active',
    )
  const deploymentReadiness:
    | 'connected'
    | 'disconnected'
    | 'error'
    | 'loading' = !deploymentPlugin
    ? 'disconnected'
    : myIdentitiesLoading || identityPluginsLoading
      ? 'loading'
      : myIdentitiesError || identityPluginsError
        ? 'error'
        : isUserConnectedToDeployment
          ? 'connected'
          : 'disconnected'
  const canTriggerDeployments =
    isDeployable && !!deploymentPlugin && deploymentReadiness === 'connected'
  // Deployable projects with a pipeline get the Deployments tab — the
  // counterpart of the release-only "Releases" tab above.
  const hasDeploymentsTab =
    isDeployable && !!deploymentPlugin && sortedEnvironments.length > 0
  // Both panes live under one tab slug (see TAB_ALIASES).
  const hasShipTab = isReleaseOnly || hasDeploymentsTab
  // Plugin-backed tabs: shown disabled while the project lacks the plugin.
  const tabDisabled: Partial<Record<TabType, boolean>> = {
    configuration: !hasConfigurationPlugin,
    deployments: !hasShipTab,
    errors: !canReadErrors,
    incidents: !hasIncidentsPlugin,
    logs: !hasLogsPlugin,
    memory: !canReadMemory,
    'pull-requests': !hasLifecyclePlugin,
    tickets: !canReadTickets,
  }
  const activeTabDisabled = tabDisabled[activeTab] ?? false

  // fallow-ignore-next-line complexity
  const deploymentConnectLabel = (() => {
    if (resolvedIdentityPlugin?.label) return resolvedIdentityPlugin.label
    if (deploymentIdentityPluginId) {
      const match = (identityPlugins ?? []).find(
        (p) => p.plugin_id === deploymentIdentityPluginId,
      )
      if (match?.label) return match.label
    }
    if (deploymentPlugin?.label) return deploymentPlugin.label
    return 'the identity provider'
  })()

  const { data: openPrCountData } = useQuery({
    enabled: hasLifecyclePlugin && !!orgSlug && !!project.id,
    queryFn: ({ signal }) =>
      getProjectPullRequests(
        orgSlug,
        project.id,
        { limit: 1, state: 'open' },
        signal,
      ),
    queryKey: ['project-prs-count', orgSlug, project.id],
    staleTime: 60_000,
  })
  const openPrCount = openPrCountData?.total ?? 0

  // Drift marks the tab with a rocket: something is ready to ship. The
  // verdict is the projects list's, so the tab and the list agree.
  const driftVerdicts = useProjectDriftVerdicts(orgSlug, project.id)
  const hasReleaseDrift = !!driftVerdicts?.release_drifted
  const hasDeploymentDrift = !!driftVerdicts?.drift_pairs.length
  // The verdict is not polled. Refresh it when the polled deployment
  // state shows a different serving release in any environment.
  const servingKey = releasesPending
    ? null
    : currentReleases
        .map((r) => `${r.environment.slug}:${r.release?.committish ?? ''}`)
        .join(',')
  const lastServingKey = useRef<null | string>(null)
  useEffect(() => {
    if (servingKey === null) return
    if (
      lastServingKey.current !== null &&
      lastServingKey.current !== servingKey
    )
      void queryClient.invalidateQueries({
        queryKey: ['releaseDrift', orgSlug, project.id, 'verdicts'],
      })
    lastServingKey.current = servingKey
  }, [orgSlug, project.id, queryClient, servingKey])

  // Redirect to overview when a deep-link points at a tab that no
  // longer surfaces (e.g. /configuration on a project type with no
  // configuration plugin assigned). Wait for the assignments query to
  // resolve successfully before deciding — otherwise the empty default
  // during the initial fetch redirects every direct navigation to
  // /logs or /configuration.
  useEffect(() => {
    if (!projectPluginsFetched || !projectPluginsSuccess) return
    if (activeTabDisabled) navigate(projectBase, { replace: true })
  }, [
    activeTabDisabled,
    navigate,
    projectBase,
    projectPluginsFetched,
    projectPluginsSuccess,
  ])

  // Bumps when an icon-set chunk finishes loading; include in useMemo deps
  // where icons are resolved so they refresh once available.
  const iconRegistryVersion = useIconRegistryVersion()

  // Environments card resolves once its deployment-status (currentReleases)
  // and schema-driven edge attributes (projectSchema) land; the env list
  // itself is already on `project`.
  const envCardReady = !releasesPending && !projectSchemaPending

  const linkDefMap = useMemo(
    () => Object.fromEntries(linkDefs.map((ld) => [ld.slug, ld])),
    [linkDefs],
  )

  const integrationMap = useMemo(
    () => Object.fromEntries(orgIntegrations.map((i) => [i.slug, i])),
    [orgIntegrations],
  )

  // Lets markdown anywhere on the page (release notes, ops-log notes,
  // editor previews) link ``#N`` references to this project's repo.
  const repoUrl = useMemo(
    () => projectRepoUrl(project, orgIntegrations),
    [project, orgIntegrations],
  )

  // The header bar merges two sources, sorted together alphabetically:
  //   1. project.links entries that resolve to an org link definition
  //      (name/icon from the definition). Keys without a definition are
  //      skipped — integration dashboard links live in links keyed by
  //      integration slug and are rendered from `services` below, and any
  //      other undefined key is an orphaned link we no longer surface.
  //   2. live integration dashboard links from project.services (edges only,
  //      so orphaned link entries never appear), name/icon from the
  //      integration.
  // An integration's dashboard is mirrored into project.links keyed by the
  // integration slug. When that slug also matches a link definition it would
  // otherwise render twice (once here, once from `services`), so skip any
  // links key that belongs to a connected integration and let `services`
  // own it.
  const externalLinks = useMemo(() => {
    const serviceSlugs = new Set(
      (project.services || []).map((svc) => svc.integration_slug),
    )
    const defLinks = Object.entries(project.links || {})
      .filter(([key]) => !serviceSlugs.has(key))
      .map(([key, url]) => {
        const def = linkDefMap[key]
        if (!def) return null
        const safeUrl = sanitizeHttpUrl(url)
        if (!safeUrl) return null
        return {
          Icon: getIcon(def.icon),
          key,
          label: def.name || key.replace(/_/g, ' '),
          url: safeUrl,
        }
      })
      .filter((link): link is NonNullable<typeof link> => link !== null)

    const serviceLinks = (project.services || [])
      .map((svc) => {
        const safeUrl = svc.dashboard_url
          ? sanitizeHttpUrl(svc.dashboard_url)
          : null
        if (!safeUrl) return null
        const integration = integrationMap[svc.integration_slug]
        return {
          Icon: getIcon(integration?.icon),
          key: `service:${svc.integration_slug}`,
          label: integrationLinkLabel(integration, svc),
          url: safeUrl,
        }
      })
      .filter((link): link is NonNullable<typeof link> => link !== null)

    return [...defLinks, ...serviceLinks].sort((a, b) =>
      a.label.localeCompare(b.label, undefined, { sensitivity: 'base' }),
    )
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [
    project.links,
    project.services,
    linkDefMap,
    integrationMap,
    iconRegistryVersion,
  ])

  const teamOptions = useMemo(
    () => teams.map((t) => ({ label: t.name, value: t.slug })),
    [teams],
  )

  const projectTypeOptions = useMemo(
    () => projectTypes.map((pt) => ({ label: pt.name, value: pt.slug })),
    [projectTypes],
  )

  const label = 'text-secondary'
  const value = 'text-primary'
  const divider = 'border-tertiary'

  const handleCommitName = useCallback(
    (v: null | string) => patch('/name', v ?? ''),
    [patch],
  )
  const handleCommitDescription = useCallback(
    (v: null | string) => patch('/description', v),
    [patch],
  )
  const handleCommitTeamSlug = useCallback(
    (v: string) => patch('/team_slug', v),
    [patch],
  )
  const handleCommitSlug = useCallback(
    (v: null | string) => patch('/slug', v ?? ''),
    [patch],
  )
  const handleCommitProjectTypeSlugs = useCallback(
    async (v: string[]) => {
      // No lifecycle plugin assigned → no remote can relocate; commit
      // directly and skip the preview round-trip.
      if (!hasLifecyclePlugin) {
        await patch('/project_type_slugs', v)
        return
      }
      const relocating = await previewRelocations(
        previewRequestRef,
        orgSlug,
        project.id,
        v,
      )
      // Superseded by a newer commit → that call owns the outcome; bail.
      if (relocating === null) return
      // Nothing would move → plain metadata change, no confirmation needed.
      if (relocating.length === 0) {
        await patch('/project_type_slugs', v)
        return
      }
      setRelocatePreview({ entries: relocating, slugs: v })
    },
    [hasLifecyclePlugin, orgSlug, project.id, patch],
  )
  const handleRelocateConfirm = useCallback(
    async (transfer: boolean) => {
      const decision = relocatePreview
      if (!decision) return
      // Keep the dialog mounted during the patch so it can render its
      // pending state, and so a failure preserves the user's preview and
      // transfer choice instead of silently dropping them.
      await patch('/project_type_slugs', decision.slugs, {
        transferRepository: transfer,
      })
      setRelocatePreview(null)
    },
    [relocatePreview, patch],
  )

  const renderNameValue = useCallback(
    (v: string) => <span className={value}>{v}</span>,
    [value],
  )
  const renderSlugValue = useCallback(
    (v: string) => <span className={`font-mono text-sm ${value}`}>{v}</span>,
    [value],
  )

  // Plugin-backed tabs always show (see ``tabDisabled``), so the tab row
  // does not shift when the plugin query resolves.
  const tabs: {
    drift?: boolean
    id: TabType
    label: string
  }[] = [
    { id: 'overview', label: 'Overview' },
    { id: 'configuration', label: 'Configuration' },
    { id: 'dependencies', label: 'Dependencies' },
    {
      drift:
        hasShipTab && (isReleaseOnly ? hasReleaseDrift : hasDeploymentDrift),
      id: 'deployments',
      label: isReleaseOnly ? 'Releases' : 'Deployments',
    },
    {
      id: 'documents',
      label:
        projectDocuments.length > 0
          ? `Documents (${projectDocuments.length})`
          : 'Documents',
    },
    { id: 'errors', label: 'Errors' },
    { id: 'incidents', label: 'Incidents' },
    { id: 'logs', label: 'Logs' },
    { id: 'memory', label: 'Memory' },
    { id: 'operations-log', label: 'Operations log' },
    {
      id: 'pull-requests',
      label:
        openPrCount > 0 ? `Pull Requests (${openPrCount})` : 'Pull Requests',
    },
    {
      id: 'relationships',
      // fallow-ignore-next-line complexity
      label: (() => {
        const rel = project.relationships
        const total = (rel?.inbound_count ?? 0) + (rel?.outbound_count ?? 0)
        return `Relationships (${total})`
      })(),
    },
    { id: 'score-history', label: 'Score history' },
    { id: 'doctor', label: 'Doctor' },
    { id: 'tickets', label: 'Tickets' },
  ]
  const byId = new Map(
    tabs.map((t) => [t.id, { ...t, disabled: tabDisabled[t.id] }]),
  )
  const tabGroups = TAB_GROUPS.map((g) => {
    const groupTabs = g.tabs
      .flatMap((id) => byId.get(id) ?? [])
      .sort((a, b) => a.label.localeCompare(b.label))
    return {
      // A group is disabled only when every tab in it is.
      disabled: groupTabs.every((t) => t.disabled),
      id: g.tabs[0],
      label: g.label ?? groupTabs[0].label,
      tabs: groupTabs,
    }
  })
    // Overview first, then A-Z.
    .sort((a, b) =>
      a.id === 'overview'
        ? -1
        : b.id === 'overview'
          ? 1
          : a.label.localeCompare(b.label),
    )
  const activeGroup =
    tabGroups.find((g) => g.tabs.some((t) => t.id === activeTab))?.tabs ?? []

  // Team, Slug, Project types and Created: first in the first group.
  const coreRows = (
    <>
      <div
        className={`flex items-center justify-between border-b py-2.5 ${divider}`}
      >
        <span className={`text-sm ${label}`}>Team</span>
        <InlineSelect
          onCommit={handleCommitTeamSlug}
          options={teamOptions}
          pending={pendingPaths.has('/team_slug')}
          value={project.team.slug}
        />
      </div>

      <div
        className={`flex items-center justify-between border-b py-2.5 ${divider}`}
      >
        <span className={`text-sm ${label}`}>Slug</span>
        <InlineText
          onCommit={handleCommitSlug}
          pending={pendingPaths.has('/slug')}
          renderValue={renderSlugValue}
          value={project.slug}
        />
      </div>

      <div
        className={`flex items-center justify-between border-b py-2.5 ${divider}`}
      >
        <span className={`text-sm ${label}`}>Project types</span>
        <InlineMultiSelect
          onCommit={handleCommitProjectTypeSlugs}
          options={projectTypeOptions}
          pending={pendingPaths.has('/project_type_slugs')}
          values={(project.project_types || []).map((pt) => pt.slug)}
        />
      </div>

      {project.created_at && (
        <div
          className={`flex items-center justify-between border-b py-2.5 ${divider}`}
        >
          <span className={`text-sm ${label}`}>Created</span>
          <TooltipProvider delayDuration={200}>
            <Tooltip>
              <TooltipTrigger asChild>
                <span
                  className={`text-sm ${value} cursor-help underline decoration-dotted`}
                >
                  {formatDistanceToNow(new Date(project.created_at), {
                    addSuffix: true,
                  })}
                </span>
              </TooltipTrigger>
              <TooltipContent>
                <p>{formatDateTime(project.created_at)}</p>
              </TooltipContent>
            </Tooltip>
          </TooltipProvider>
        </div>
      )}
    </>
  )

  const description = (
    <InlineTextarea
      onCommit={handleCommitDescription}
      pending={pendingPaths.has('/description')}
      placeholder="Add a description…"
      rows={2}
      value={project.description ?? null}
    />
  )

  const content = (
    <div className="px-6 py-8">
      {/* Project Header */}
      <div className="mb-6">
        <Breadcrumb entity={project.name} />
        <div className="flex items-center gap-4">
          {/* The description stays beside the name while it fits on one
              line; else it goes below, full width (useFitsBeside). */}
          <div
            className="relative flex min-w-0 flex-1 items-baseline gap-3"
            ref={titleRowRef}
          >
            <div
              className="ml-[-18px] flex shrink-0 items-center gap-3"
              ref={nameRef}
            >
              <h1 className="text-h1 m-0">
                <InlineText
                  onCommit={handleCommitName}
                  pending={pendingPaths.has('/name')}
                  renderValue={renderNameValue}
                  value={project.name}
                />
              </h1>
              <IconTooltip label="Copy project ID">
                <Button
                  aria-label="Copy project ID"
                  onClick={() => void copyProjectId(project.id)}
                  size="sm"
                  variant="ghost"
                >
                  {copiedProjectId ? (
                    <Check className="text-success size-4" />
                  ) : (
                    <Copy className="text-secondary size-4" />
                  )}
                </Button>
              </IconTooltip>
              {project.archived && (
                <span className="rounded border border-amber-300 bg-amber-50 px-2 py-0.5 text-xs font-medium tracking-wide text-amber-800 uppercase dark:bg-amber-950 dark:text-amber-200">
                  Archived
                </span>
              )}
            </div>
            {descriptionBeside && (
              <div className="text-secondary -ml-3 min-w-0 flex-1 text-sm">
                {description}
              </div>
            )}
            <span
              aria-hidden
              className="invisible absolute top-0 left-0 text-sm whitespace-nowrap"
              ref={descriptionMeasureRef}
            >
              {project.description || 'Add a description…'}
            </span>
          </div>
          <div className="flex shrink-0 items-center gap-2">
            <IconTooltip label="Refresh">
              <Button
                aria-label="Refresh"
                disabled={isRefreshing}
                onClick={() => void handleRefresh()}
                size="icon"
                variant="outline"
              >
                <RefreshCw
                  className={`size-4 ${isRefreshing ? 'animate-spin' : ''}`}
                />
              </Button>
            </IconTooltip>
            <IconTooltip label="Project settings">
              <Button
                aria-current={activeTab === 'settings' ? 'page' : undefined}
                aria-label="Project settings"
                onClick={() => handleTabChange('settings')}
                size="icon"
                variant="outline"
              >
                <SettingsIcon className="size-4" />
              </Button>
            </IconTooltip>
          </div>
        </div>
        {!descriptionBeside && (
          <div className="text-secondary mt-2 ml-[-18px] text-sm">
            {description}
          </div>
        )}
      </div>

      {/* External links. Not rendered when the project has none, so an
          empty row does not hold space above the tabs. */}
      {externalLinks.length > 0 && (
        <div className="mb-6 flex flex-wrap items-center gap-x-4 gap-y-2">
          <div className="flex min-h-9 min-w-0 flex-[1_1_600px] items-center">
            {/* Reveal once link definitions land so labels and icons
                resolve, rather than flashing raw keys first. */}
            <Swap
              ready={!linkDefsPending && !orgIntegrationsPending}
              skeleton={<LinksSkeleton count={externalLinks.length} />}
            >
              <nav
                aria-label="Project links"
                className="flex flex-wrap items-center gap-x-3.5 gap-y-2 text-sm font-medium"
                id="project-links"
              >
                {externalLinks.map(
                  ({ Icon, key, label: linkLabel, url }, index) => (
                    <span className="flex items-center gap-3.5" key={key}>
                      {index > 0 && (
                        <span aria-hidden="true" className="text-tertiary">
                          |
                        </span>
                      )}
                      <a
                        className="text-warning flex items-center gap-1.5 hover:underline"
                        href={url}
                        rel="noopener noreferrer"
                        target="_blank"
                      >
                        <Icon className="size-4" />
                        <span>{linkLabel}</span>
                      </a>
                    </span>
                  ),
                )}
              </nav>
            </Swap>
          </div>
        </div>
      )}

      {/* Tabs */}
      <Tabs onValueChange={handleTabChange} value={activeTab}>
        <TabsList
          // oxlint-disable-next-line plural/no-inline-plural -- spacing, not text
          className={activeGroup.length > 1 ? 'mb-3' : 'mb-6'}
        >
          {tabGroups.map((group) => (
            <TabsTrigger
              disabled={group.disabled}
              key={group.id}
              value={
                group.tabs.some((t) => t.id === activeTab)
                  ? activeTab
                  : (group.tabs.find((t) => !t.disabled) ?? group.tabs[0]).id
              }
            >
              {group.label}
              {group.tabs.some((t) => t.drift) ? (
                <Rocket
                  aria-label="Ready to ship"
                  className="text-action ml-1.5 size-3.5"
                />
              ) : null}
            </TabsTrigger>
          ))}
        </TabsList>
        {activeGroup.length > 1 && (
          <nav aria-label="Section" className="mb-6 flex flex-wrap gap-1">
            {activeGroup.map((tab) => (
              <Button
                aria-current={tab.id === activeTab ? 'page' : undefined}
                className={`h-auto gap-1.5 px-2.5 py-1 font-normal [&_svg]:size-3.5 ${
                  tab.id === activeTab
                    ? 'bg-amber-bg text-amber-text hover:bg-amber-bg hover:text-amber-text font-medium'
                    : ''
                }`}
                disabled={tab.disabled}
                key={tab.id}
                onClick={() => handleTabChange(tab.id)}
                variant="ghost"
              >
                {tab.id === 'doctor' && (
                  <DoctorIcon className={`size-3.5 ${doctorIconClass}`} />
                )}
                {tab.label}
              </Button>
            ))}
          </nav>
        )}

        {releaseInFlight.phase === 'idle' ? null : (
          <div className="mb-6">
            <ReleaseInFlightBanner
              kind={isReleaseOnly ? 'release' : 'promote'}
              onRedeploy={() => handleTabChange('deployments')}
              onUnblock={unblock}
              state={releaseInFlight}
              unblockPending={unblockPending}
            />
          </div>
        )}
        {deployInFlight ? (
          <div className="mb-6">
            <ReleaseInFlightBanner
              kind="deploy"
              onRedeploy={() => handleTabChange('deployments')}
              onUnblock={unblock}
              state={deployInFlight}
              unblockPending={unblockPending}
            />
          </div>
        ) : null}

        <TabsContent className="space-y-6" value="overview">
          <div className="grid grid-cols-1 gap-6 lg:grid-cols-[minmax(0,1fr)_360px] lg:items-start">
            {/* Left column: Details */}
            <div className="space-y-6">
              <Card ref={detailsRef}>
                <CardBar title="Project details" />
                <CardContent className="pt-2 pb-5">
                  <div className="space-y-0">
                    <Swap
                      ready={!projectSchemaPending}
                      skeleton={
                        <AttributesSkeleton
                          groups={selectedOrganization?.field_groups}
                          leading={coreRows}
                        />
                      }
                    >
                      <ProjectAttributesSection
                        groups={selectedOrganization?.field_groups}
                        leading={coreRows}
                        patch={patch}
                        pendingPaths={pendingPaths}
                        project={project}
                        projectSchema={projectSchema}
                        scores={fieldScores}
                      />
                    </Swap>
                  </div>
                </CardContent>
              </Card>

              {/* Environments — nests here when the right column is taller
                  than Project details; otherwise drops below (see envSpanFull).
                  Rendered even when empty so environments can be added. */}
              {!envSpanFull && (
                <Swap
                  ready={envCardReady}
                  skeleton={
                    <EnvironmentsSkeleton count={sortedEnvironments.length} />
                  }
                >
                  <ProjectEnvironmentsCard
                    deploymentStatus={deploymentStatus}
                    environments={sortedEnvironments}
                    orgSlug={orgSlug}
                    projectId={project.id}
                    projectSchema={projectSchema}
                  />
                </Swap>
              )}
            </div>

            {/* Right column: Health score + Activity. */}
            <div className="flex flex-col gap-6">
              <div ref={healthRef}>
                <Swap
                  ready={!breakdownLoading}
                  skeleton={<HealthCardSkeleton policiesHref={policiesHref} />}
                >
                  <HealthCard
                    contributions={scoreBreakdown?.attribute_contributions}
                    onShowField={showScoredField}
                    policies={policyBySlug}
                    policiesHref={policiesHref}
                    score={projectWithBreakdown?.score ?? project.score}
                    trend={
                      <Swap
                        ready={!scoreTrendPending}
                        skeleton={<Sk className="mt-1" h={12} w={90} />}
                      >
                        <ScoreTrendPill
                          liveScore={
                            projectWithBreakdown?.score ?? project.score
                          }
                          scoreTrend={scoreTrend}
                          sessionBaseScore={sessionBaseScore}
                        />
                      </Swap>
                    }
                  />
                </Swap>
              </div>

              <Card
                className="flex min-h-0 flex-col"
                style={{ maxHeight: `${activityMaxHeightPx}px` }}
              >
                <div ref={activityHeaderRef}>
                  <CardBar title="Recent activity">
                    <CardBarLink to={`${projectBase}/operations-log`}>
                      All activity
                    </CardBarLink>
                  </CardBar>
                </div>
                <CardContent className="min-h-0 flex-1 overflow-y-auto p-0">
                  <div ref={activityInnerRef}>
                    <ProjectActivityLog
                      orgSlug={project.team.organization.slug}
                      projectId={project.id}
                      projectSlug={project.slug}
                    />
                  </div>
                </CardContent>
              </Card>
            </div>
          </div>

          {/* Environments — full-width row below both columns when the right
              column is shorter than Project details. */}
          {envSpanFull && (
            <Swap
              ready={envCardReady}
              skeleton={
                <EnvironmentsSkeleton count={sortedEnvironments.length} />
              }
            >
              <ProjectEnvironmentsCard
                deploymentStatus={deploymentStatus}
                environments={sortedEnvironments}
                orgSlug={orgSlug}
                projectId={project.id}
                projectSchema={projectSchema}
              />
            </Swap>
          )}
        </TabsContent>

        {hasConfigurationPlugin && (
          <TabsContent value="configuration">
            <ConfigurationTab
              environments={sortedEnvironments}
              orgSlug={orgSlug}
              projectId={project.id}
            />
          </TabsContent>
        )}
        <TabsContent value="relationships">
          <ProjectRelationshipsTab
            orgSlug={project.team.organization.slug}
            project={project}
            projectId={project.id}
          />
        </TabsContent>
        <TabsContent value="dependencies">
          <DependenciesTab orgSlug={orgSlug} project={project} />
        </TabsContent>
        {hasLogsPlugin && (
          <TabsContent value="logs">
            <LogsTab
              environments={sortedEnvironments}
              orgSlug={orgSlug}
              projectId={project.id}
            />
          </TabsContent>
        )}
        {canReadErrors && (
          <TabsContent value="errors">
            <ProjectErrorsTab
              environments={sortedEnvironments}
              orgSlug={orgSlug}
              projectBase={projectBase}
              projectId={project.id}
              projectLinks={project.links}
              projectName={project.name}
              projectSlug={project.slug}
            />
          </TabsContent>
        )}
        {hasIncidentsPlugin && (
          <TabsContent value="incidents">
            <IncidentsTab orgSlug={orgSlug} projectId={project.id} />
          </TabsContent>
        )}
        <TabsContent value="documents">
          <ProjectDocumentsTab
            basePath={`${projectBase}/documents`}
            initialAction={
              activeTab === 'documents' ? initialSubAction : undefined
            }
            initialDocumentId={
              activeTab === 'documents' ? initialSubId : undefined
            }
            orgSlug={project.team.organization.slug}
            projectId={project.id}
            projectTypeSlugs={
              project.project_types && project.project_types.length > 0
                ? project.project_types.map((pt) => pt.slug)
                : project.project_type
                  ? [project.project_type.slug]
                  : []
            }
          />
        </TabsContent>
        {canReadMemory && (
          <TabsContent value="memory">
            <MemoryPanel folder={`projects/${project.slug}/`} />
          </TabsContent>
        )}
        {canReadTickets && (
          <TabsContent value="tickets">
            <ProjectTicketsTab
              basePath={`${projectBase}/tickets`}
              orgSlug={orgSlug}
              projectId={project.id}
              shortId={activeTab === 'tickets' ? initialSubId : undefined}
              tab={activeTab === 'tickets' ? initialSubAction : undefined}
            />
          </TabsContent>
        )}
        <TabsContent value="operations-log">
          <OperationsLog
            embedded
            projectSlug={project.slug}
            showHeader={false}
            showSummary={false}
          />
        </TabsContent>
        {hasShipTab && (
          <TabsContent value="deployments">
            {deploymentReadiness === 'disconnected' &&
              resolvedIdentityPlugin && (
                <div className="mb-4">
                  <ConnectIdentityPrompt
                    action={isReleaseOnly ? 'release' : 'deploy'}
                    label={deploymentConnectLabel}
                    onConnect={() =>
                      navigate(
                        `${settingsPath('connections')}?connect=${encodeURIComponent(resolvedIdentityPlugin.plugin_slug)}`,
                      )
                    }
                    onManage={() => navigate(settingsPath('connections'))}
                    serviceIcon={deploymentPlugin?.service_icon ?? null}
                  />
                </div>
              )}
            {isReleaseOnly ? (
              <ReleasesTab
                connectLabel={deploymentConnectLabel}
                onBuildStarted={handleBuildStarted}
                orgSlug={orgSlug}
                project={project}
                readiness={deploymentReadiness}
                releaseInFlight={releaseInFlight}
                serviceIcon={deploymentPlugin?.service_icon ?? null}
                serviceLabel={deploymentPlugin?.service_name ?? null}
              />
            ) : (
              <DeploymentsTab
                canTrigger={
                  canTriggerDeployments &&
                  !releaseInFlight.blocked &&
                  !deployInFlight
                }
                connectLabel={deploymentConnectLabel}
                environments={sortedEnvironments}
                onBuildStarted={handleBuildStarted}
                onRunStarted={handleRunStarted}
                orgSlug={orgSlug}
                projectId={project.id}
                readiness={deploymentReadiness}
                serviceIcon={deploymentPlugin?.service_icon ?? null}
                serviceLabel={deploymentPlugin?.service_name ?? null}
              />
            )}
          </TabsContent>
        )}
        {hasLifecyclePlugin && (
          <TabsContent value="pull-requests">
            <ProjectPullRequestsTab orgSlug={orgSlug} projectId={project.id} />
          </TabsContent>
        )}
        <TabsContent value="score-history">
          <ScoreHistoryTab orgSlug={orgSlug} projectId={project.id} />
        </TabsContent>
        <TabsContent value="doctor">
          <ProjectDoctorTab project={project} />
        </TabsContent>
        <TabsContent value="settings">
          <ProjectSettingsTab project={project} />
        </TabsContent>
      </Tabs>
      {activeRuns.map((run) => (
        // Bind each watcher to the org/project that triggered the run
        // so polling stays correct if the user navigates to another
        // project before the workflow settles.
        <DeploymentRunWatcher
          actionLabel={run.actionLabel}
          actionUrl={run.actionUrl}
          envName={run.envName}
          initialStatus={run.initialStatus}
          key={run.runId}
          onTerminal={handleRunTerminal}
          orgSlug={run.originOrgSlug}
          projectId={run.originProjectId}
          runId={run.runId}
          runUrl={run.runUrl}
          // This project's deploys are on screen in the banner.
          silent={run.originProjectId === project.id}
          toastId={run.toastId}
        />
      ))}
      {activeBuilds.map((build) => (
        // Bound to the org/project that dispatched the build, for the
        // same reason as the run watchers above.
        <ReleaseBuildWatcher
          envName={build.envName}
          key={build.toastId}
          onTerminal={() => handleBuildTerminal(build.toastId)}
          orgSlug={build.originOrgSlug}
          projectId={build.originProjectId}
          runUrl={build.runUrl}
          // This project's promotes are already on screen in the banner;
          // a promote for another project has no banner here, so it keeps
          // its toast.
          silent={build.originProjectId === project.id}
          tag={build.tag}
          toastId={build.toastId}
        />
      ))}
      <RelocatePreviewDialog
        entries={relocatePreview?.entries ?? []}
        onCancel={() => setRelocatePreview(null)}
        onConfirm={handleRelocateConfirm}
        open={relocatePreview !== null}
        pending={pendingPaths.has('/project_type_slugs')}
      />
    </div>
  )

  return <ProjectRepoProvider repoUrl={repoUrl}>{content}</ProjectRepoProvider>
}

/** Project details while the schema loads: the same groups and grid. */
function AttributesSkeleton({
  groups,
  leading,
}: {
  groups?: { label: string; slug: string }[]
  leading: ReactNode
}) {
  const rows = [60, 80, 70].map((w, i) => (
    <div
      className="border-tertiary flex items-center justify-between border-b py-2.5"
      key={i}
    >
      <Sk h={13} w={90} />
      <Sk className="max-w-40" h={13} w={`${w}%`} />
    </div>
  ))
  if (!groups?.length) {
    return (
      <>
        {leading}
        {rows}
      </>
    )
  }
  return (
    <div className="grid grid-cols-1 gap-x-10 gap-y-6 md:grid-cols-2">
      {withGeneral(groups).map((g) => (
        <section key={g.slug}>
          <h3 className="text-overline text-tertiary pt-3 pb-1 tracking-wide uppercase">
            {g.label}
          </h3>
          {g.slug === GENERAL.slug && leading}
          {rows}
        </section>
      ))}
    </div>
  )
}

// fallow-ignore-next-line complexity
/** When unsettled `latest` counts as stuck, or null if it is settled. */
function deployDeadline(latest: LatestDeployment | null | undefined) {
  if (latest?.status !== 'pending' && latest?.status !== 'in_progress') {
    return null
  }
  // Measure from the start: `deployed_at` moves on each status change.
  const at = Date.parse(latest.started_at ?? latest.deployed_at)
  return Number.isFinite(at) ? at + DEPLOY_STUCK_MS : null
}

function EnvironmentsSkeleton({ count }: { count: number }) {
  return (
    <Card>
      <CardBar
        className="py-3"
        title={
          <>
            Environments
            <EnvironmentCount count={count} />
          </>
        }
      >
        <Sk h={32} r={6} w={150} />
      </CardBar>
      <CardContent className="pt-1 pb-2">
        {Array.from({ length: count }).map((_, i) => (
          <div
            className="border-tertiary flex items-center gap-x-4 border-b py-3 last:border-0"
            key={i}
          >
            <Sk h={16} r={4} w={16} />
            <Sk h={28} r={6} w={96} />
            <Sk h={13} w={72} />
            <Sk h={13} w={56} />
            <Sk h={13} w={90} />
            <Sk className="ml-auto" h={13} w={220} />
          </div>
        ))}
      </CardContent>
    </Card>
  )
}

// Label for an integration dashboard link in the header bar: prefer the org
// integration's name, then the name carried on the service edge, then the raw
// slug as a last resort.
function integrationLinkLabel(
  integration: undefined | { name?: null | string },
  svc: { integration_name: null | string; integration_slug: string },
): string {
  return integration?.name || svc.integration_name || svc.integration_slug
}

/** True while `latest` is a deploy attempt that has not settled yet. */
function isDeployInFlight(
  latest: LatestDeployment | null | undefined,
  now = Date.now(),
) {
  const deadline = deployDeadline(latest)
  return deadline !== null && now < deadline
}

function LinksSkeleton({ count }: { count: number }) {
  return (
    <div className="flex flex-wrap items-center gap-3">
      {Array.from({ length: count }).map((_, i) => (
        <span className="flex items-center gap-1.5" key={i}>
          <Sk h={16} r={4} w={16} />
          <Sk h={13} w={72} />
        </span>
      ))}
    </div>
  )
}

// Run the lifecycle preview for a proposed project-type change and return the
// plugins that would relocate. Returns null when this request was superseded
// by a newer commit (its in-flight fetch is aborted so the slower response
// can't reopen the dialog with stale slugs); returns [] when the preview
// merely failed, so the caller falls back to a metadata-only change. The
// abort/supersede handling is irreducibly a few branches for correct request
// cancellation, hence the complexity suppression.
// fallow-ignore-next-line complexity
async function previewRelocations(
  requestRef: { current: AbortController | null },
  orgSlug: string,
  projectId: string,
  slugs: string[],
): Promise<LifecyclePreviewEntry[] | null> {
  requestRef.current?.abort()
  const controller = new AbortController()
  requestRef.current = controller
  try {
    const preview = await previewProjectLifecycle(
      orgSlug,
      projectId,
      slugs,
      controller.signal,
    )
    return preview.previews.filter((p) => p.would_relocate)
  } catch {
    if (controller.signal.aborted) return null
    return []
  }
}

// fallow-ignore-next-line complexity
function ScoreTrendPill({
  liveScore,
  scoreTrend,
  sessionBaseScore,
}: {
  liveScore: null | number | undefined
  scoreTrend: ScoreTrend | undefined
  sessionBaseScore: React.RefObject<null | number>
}) {
  if (liveScore == null) return null

  const sessionDelta =
    sessionBaseScore.current != null
      ? Math.round((liveScore - sessionBaseScore.current) * 100) / 100
      : null
  const showSession = sessionDelta != null && sessionDelta !== 0

  let delta: null | number
  let trendLabel: string
  if (showSession) {
    delta = sessionDelta
    trendLabel = 'session'
  } else if (scoreTrend?.previous != null) {
    delta = Math.round((liveScore - scoreTrend.previous) * 100) / 100
    trendLabel = `${scoreTrend.period_days}d`
  } else {
    return null
  }

  const pts = Math.abs(Math.round(delta))
  const when =
    trendLabel === 'session'
      ? 'since you opened the page'
      : `in the last ${trendLabel.replace('d', ' days')}`
  return (
    <p>
      {pts === 0
        ? `Unchanged ${when}`
        : `${delta > 0 ? 'Up' : 'Down'} ${pts} pts ${when}`}
    </p>
  )
}
