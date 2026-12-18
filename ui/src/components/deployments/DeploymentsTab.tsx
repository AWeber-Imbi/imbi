import { useMemo } from 'react'

import { useSearchParams } from 'react-router-dom'

import { useQuery } from '@tanstack/react-query'

import { listCurrentReleases, listRecentCommits } from '@/api/endpoints'
import { getReleaseHistory } from '@/api/releases'
import type { DeploymentRunStarted } from '@/components/deploy/DeploymentRunWatcher'
import type { ReleaseBuildStarted } from '@/components/deploy/ReleaseBuildWatcher'
import { Sk, SkText } from '@/components/ui/skeleton'
import { useTheme } from '@/contexts/ThemeContext'
import { deriveChipColors } from '@/lib/chip-colors'
import type { Environment } from '@/types'

import { DeployApprovalCard } from './DeployApprovalCard'
import { EnvironmentDetail } from './EnvironmentDetail'
import { EnvironmentNav } from './EnvironmentNav'
import { buildPipeline, defaultStageSlug } from './pipeline'
import { useReleasePeriodStatus } from './ReleasePeriodNotice'
import { useDeploymentActions } from './useDeploymentActions'
import { useDeploymentSync } from './useDeploymentSync'

interface DeploymentsTabProps {
  canTrigger: boolean
  connectLabel: string
  /** Pipeline environments, already sorted ascending by sort_order. */
  environments: Environment[]
  onBuildStarted?: (build: ReleaseBuildStarted) => void
  onRunStarted?: (run: DeploymentRunStarted) => void
  orgSlug: string
  projectId: string
  readiness: 'connected' | 'disconnected' | 'error' | 'loading'
  /** Third-party service powering the deployment plugin. */
  serviceIcon: null | string
  serviceLabel: null | string
}

// Synced default-branch commits to consider; covers the realistic gap
// between the oldest deployed environment and the branch tip.
const COMMIT_WINDOW = 200

/**
 * Project-detail Deployments tab: an environment sidebar (descending
 * sort order) and a per-environment detail pane for deploying,
 * promoting, and rolling back.
 *
 * Reads exclusively from imbi's synced data (graph releases + the
 * ClickHouse commit/tag history) — never the live source host. The
 * sidebar's sync action refreshes commits, tags, and releases.
 */
// fallow-ignore-next-line complexity
export function DeploymentsTab({
  canTrigger,
  connectLabel,
  environments,
  onBuildStarted,
  onRunStarted,
  orgSlug,
  projectId,
  readiness,
  serviceIcon,
  serviceLabel,
}: DeploymentsTabProps) {
  const { isDarkMode } = useTheme()
  const enabled = !!orgSlug && !!projectId

  const {
    data: currentReleases = [],
    error: currentError,
    isLoading: currentLoading,
  } = useQuery({
    enabled,
    queryFn: ({ signal }) => listCurrentReleases(orgSlug, projectId, signal),
    queryKey: ['currentReleases', orgSlug, projectId],
  })
  const {
    data: history = [],
    error: historyError,
    isLoading: historyLoading,
  } = useQuery({
    enabled,
    queryFn: ({ signal }) => getReleaseHistory(orgSlug, projectId, signal),
    queryKey: ['releaseHistory', orgSlug, projectId],
  })
  const {
    data: recentCommits = [],
    error: commitsError,
    isLoading: commitsLoading,
  } = useQuery({
    enabled,
    queryFn: ({ signal }) =>
      listRecentCommits(orgSlug, projectId, { limit: COMMIT_WINDOW }, signal),
    queryKey: ['recentCommits', orgSlug, projectId],
  })

  const stages = useMemo(
    () => buildPipeline(environments, currentReleases, history, recentCommits),
    [environments, currentReleases, history, recentCommits],
  )

  // `?env=<slug>` deep-links a specific stage (e.g. from the projects
  // list's drift badges); an in-tab selection takes over from there.
  const [searchParams, setSearchParams] = useSearchParams()
  const requestedSlug = searchParams.get('env')
  const effectiveSlug =
    requestedSlug && stages.some((s) => s.env.slug === requestedSlug)
      ? requestedSlug
      : defaultStageSlug(stages)
  const selectStage = (slug: string) => {
    const next = new URLSearchParams(searchParams)
    next.set('env', slug)
    next.delete('approve')
    setSearchParams(next, { replace: true })
  }
  const selectedStage = stages.find((s) => s.env.slug === effectiveSlug) ?? null
  // `&approve=<sha>`: the approval of a deploy of the selected stage.
  const approveSha = searchParams.get('approve')
  // Close only the approval of `sha`: the URL can show another by now.
  const closeApproval = (sha: string) =>
    setSearchParams(
      (prev) => {
        if (prev.get('approve') !== sha) return prev
        const next = new URLSearchParams(prev)
        next.delete('approve')
        return next
      },
      { replace: true },
    )

  const actions = useDeploymentActions({
    onBuildStarted,
    onRunStarted,
    orgSlug,
    projectId,
  })
  const { isSyncing, sync } = useDeploymentSync(orgSlug, projectId)
  const holds = useReleasePeriodStatus(orgSlug, projectId)

  if (currentLoading || historyLoading || commitsLoading) {
    return <DeploymentsTabSkeleton />
  }
  if (currentError || historyError || commitsError) {
    return (
      <div className="border-tertiary text-tertiary rounded-lg border p-6 text-center text-sm">
        Could not load deployment data for this project.
      </div>
    )
  }
  if (stages.length === 0) {
    return (
      <div className="border-tertiary text-tertiary rounded-lg border p-6 text-center text-sm">
        No environments are configured for this project.
      </div>
    )
  }

  return (
    <div className="grid items-start gap-5 md:grid-cols-[240px_minmax(0,1fr)]">
      <EnvironmentNav
        connectLabel={connectLabel}
        holds={holds}
        isDarkMode={isDarkMode}
        isSyncing={isSyncing}
        onSelect={selectStage}
        onSync={sync}
        readiness={readiness}
        selectedSlug={effectiveSlug}
        serviceIcon={serviceIcon}
        serviceLabel={serviceLabel}
        stages={stages}
      />
      {selectedStage ? (
        <div className="flex min-w-0 flex-col gap-4">
          {approveSha && searchParams.get('env') === selectedStage.env.slug && (
            <DeployApprovalCard
              environment={selectedStage.env.slug}
              key={approveSha}
              onDone={closeApproval}
              orgSlug={orgSlug}
              projectId={projectId}
              sha={approveSha}
            />
          )}
          <EnvironmentDetail
            accent={
              selectedStage.env.label_color
                ? deriveChipColors(selectedStage.env.label_color, isDarkMode)
                : null
            }
            actions={actions}
            canTrigger={canTrigger}
            hold={holds?.find((h) => h.environment === selectedStage.env.slug)}
            orgSlug={orgSlug}
            projectId={projectId}
            recentCommits={recentCommits}
            stage={selectedStage}
          />
        </div>
      ) : null}
    </div>
  )
}

/**
 * Footprint skeleton for the Deployments tab: the env pipeline rail
 * (240px) beside the detail pane's hero + currently-running cards.
 * Purely presentational.
 */
function DeploymentsTabSkeleton() {
  return (
    <div className="grid items-start gap-5 md:grid-cols-[240px_minmax(0,1fr)]">
      <nav
        aria-busy
        className="border-tertiary sticky top-4 self-start rounded-lg border p-2.5"
      >
        <Sk className="mx-2 mt-1 mb-2" w={56} />
        {Array.from({ length: 4 }, (_, i) => (
          <div className="mb-0.5 flex items-center gap-3 px-2.5 py-2" key={i}>
            <div className="flex min-w-0 flex-1 flex-col gap-1.5">
              <Sk line w="60%" />
              <Sk line w="40%" />
            </div>
            <Sk circle h={18} w={18} />
          </div>
        ))}
      </nav>
      <div aria-busy className="flex min-w-0 flex-col gap-4">
        <div className="border-tertiary flex flex-col gap-3 rounded-lg border p-4">
          <Sk h={16} w="35%" />
          <SkText widths={['100%', '85%']} />
          <Sk h={28} r={6} w={120} />
        </div>
        <div className="border-tertiary flex flex-col gap-3 rounded-lg border p-4">
          <Sk h={14} w="25%" />
          <SkText widths={['90%', '60%']} />
        </div>
      </div>
    </div>
  )
}
