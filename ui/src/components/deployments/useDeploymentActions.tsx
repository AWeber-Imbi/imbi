// Dispatch mutations for the Deployments tab's inline cards, wired to the
// toast + run watchers.
import { useSearchParams } from 'react-router-dom'

import { useMutation, useQueryClient } from '@tanstack/react-query'
import { Loader2 } from 'lucide-react'
import { toast } from 'sonner'

import { ApiError } from '@/api/client'
import { deployApprovalRefusal } from '@/api/deployApprovals'
import { promoteDeployment, triggerDeployment } from '@/api/endpoints'
import { isReleasePeriodRefusal } from '@/api/releasePeriods'
import type { DeploymentRunStarted } from '@/components/deploy/DeploymentRunWatcher'
import { handleDispatchedBuild } from '@/components/deploy/releaseBuildHandoff'
import type { ReleaseBuildStarted } from '@/components/deploy/ReleaseBuildWatcher'
import { extractApiErrorDetail } from '@/lib/apiError'
import { queryKeys } from '@/lib/queryKeys'

export interface DeploymentActions {
  deploy: (req: DeployRequest) => void
  deployPending: boolean
  /** SHA of the deploy currently in flight (drives per-row spinners). */
  deployPendingSha: null | string
  promote: (req: PromoteRequest) => void
  promotePending: boolean
}

export interface DeployRequest {
  /**
   * Operator acknowledgement that `sha` has a failing CI run. Without it
   * the API refuses the deploy with a 409.
   *
   * Required, not optional-with-a-default, for the same reason as
   * {@link PromoteRequest.acknowledgeCiFailure}: a caller that renders the
   * warning and enables its button off local state but forgets to forward
   * the flag produces a request the API rightly refuses, and the operator
   * sees a 409 having just ticked the box.
   */
  acknowledgeCiFailure: boolean
  action: 'deploy' | 'redeploy'
  envName: string
  envSlug: string
  refLabel: null | string
  /** Changes the loading-toast verb; the request is still a deploy. */
  rollback?: boolean
  sha: string
}

export interface PromoteRequest {
  /**
   * Operator acknowledgement that `sha` has a failing CI run. Without it
   * the API refuses the promote with a 409.
   *
   * Required, not optional-with-a-default: a caller that renders the
   * warning and enables its submit button off local state, but forgets to
   * forward the flag, produces a request the API rightly refuses — and the
   * operator sees a 409 having just ticked the box. Making this mandatory
   * turns that into a type error.
   */
  acknowledgeCiFailure: boolean
  fromEnvironment: string
  notes: string
  sha: string
  tag: string
  toEnvironment: string
  toEnvName: string
}

interface UseDeploymentActionsOptions {
  /**
   * Called instead of `onRunStarted` when a promote dispatched a
   * release build rather than creating a Deployment.
   */
  onBuildStarted?: (build: ReleaseBuildStarted) => void
  onRunStarted?: (run: DeploymentRunStarted) => void
  orgSlug: string
  projectId: string
}

export function useDeploymentActions({
  onBuildStarted,
  onRunStarted,
  orgSlug,
  projectId,
}: UseDeploymentActionsOptions): DeploymentActions {
  const queryClient = useQueryClient()
  const [searchParams, setSearchParams] = useSearchParams()
  const invalidate = () => {
    for (const key of [
      'currentReleases',
      'promotionOptions',
      'releaseHistory',
    ]) {
      void queryClient.invalidateQueries({
        queryKey: [key, orgSlug, projectId],
      })
    }
  }
  const onError = (err: unknown) => {
    // An environment that needs an approval for each deploy: open the
    // approval of the commit, a link that a person can also share.
    const refusal = deployApprovalRefusal(err)
    if (refusal) {
      const { environment, sha } = refusal
      toast.warning('This deploy needs an approval', {
        action: sha
          ? {
              label: 'Approve',
              onClick: () => {
                const next = new URLSearchParams(searchParams)
                next.set('env', environment)
                next.set('approve', sha)
                setSearchParams(next)
              },
            }
          : undefined,
        description: refusal.message,
        duration: 10_000,
      })
      return
    }
    // A period can start while the tab is open: show the hold, not a
    // generic failure.
    if (isReleasePeriodRefusal(err)) {
      void queryClient.invalidateQueries({
        queryKey: queryKeys.releasePeriodStatus(orgSlug, projectId),
      })
      toast.warning('Held by a sensitive release period', {
        description: extractApiErrorDetail(err),
        duration: 10_000,
      })
      return
    }
    toast.error(
      err instanceof ApiError
        ? (extractApiErrorDetail(err) ?? err.message)
        : (err as Error).message,
    )
  }

  const deployMutation = useMutation({
    mutationFn: (req: DeployRequest) =>
      triggerDeployment(orgSlug, projectId, {
        acknowledge_ci_failure: req.acknowledgeCiFailure,
        action: req.action,
        committish: req.sha,
        environment: req.envSlug,
        ref_label: req.refLabel,
      }),
    onError,
    // fallow-ignore-next-line complexity
    onSuccess: (data, req) => {
      invalidate()
      const url = data.run.run_url
      const label = req.refLabel ?? req.sha.slice(0, 7)
      const verb = req.rollback ? 'Rolling back' : 'Deploying'
      if (onRunStarted && data.run.run_id) {
        const toastId = toast.loading(
          req.rollback
            ? `${verb} ${req.envName} to ${label}…`
            : `${verb} ${label} to ${req.envName}…`,
          {
            action: url
              ? {
                  label: 'View run',
                  onClick: () => window.open(url, '_blank', 'noopener'),
                }
              : undefined,
            description: data.run.status
              ? `status: ${data.run.status}`
              : undefined,
            icon: <Loader2 className="size-4 animate-spin" />,
          },
        )
        onRunStarted({
          actionLabel: url ? 'View run' : undefined,
          actionUrl: url,
          envName: req.envName,
          initialStatus: data.run.status,
          originOrgSlug: orgSlug,
          originProjectId: projectId,
          runId: data.run.run_id,
          runUrl: url,
          toastId,
        })
      } else {
        toast.success(
          `Workflow dispatched to ${req.envName}`,
          url
            ? {
                action: {
                  label: 'View run',
                  onClick: () => window.open(url, '_blank', 'noopener'),
                },
              }
            : undefined,
        )
      }
    },
  })

  const promoteMutation = useMutation({
    mutationFn: (req: PromoteRequest) =>
      promoteDeployment(orgSlug, projectId, {
        acknowledge_ci_failure: req.acknowledgeCiFailure,
        action: 'promote',
        from_committish: req.sha,
        from_environment: req.fromEnvironment,
        prerelease: false,
        release_name: req.tag,
        release_notes_markdown: req.notes,
        tag: req.tag,
        to_environment: req.toEnvironment,
      }),
    onError,
    // fallow-ignore-next-line complexity
    onSuccess: (data, req) => {
      invalidate()
      // Dispatch-driven promote: the release build owns the tag and the
      // remote Release, and no Deployment exists yet — so ``run_id`` is
      // empty and the ``onRunStarted`` check below would fall straight
      // through to a terminal "Promoted!" toast, minutes before anything
      // ships. Hand off to the build watcher instead.
      if (
        handleDispatchedBuild(data, {
          envName: req.toEnvName,
          onBuildStarted,
          orgSlug,
          projectId,
          tagFallback: req.tag,
        })
      ) {
        return
      }
      const releaseUrl = data.release_url
      const runUrl = data.run.run_url
      const tagLabel = data.tag ?? req.tag
      // Prefer the run URL when present; fall back to the release URL so
      // the watcher's recreated toast still has a useful action.
      const actionUrl = runUrl ?? releaseUrl
      const actionLabel = runUrl
        ? 'View run'
        : releaseUrl
          ? 'View release'
          : undefined
      if (onRunStarted && data.run.run_id) {
        const toastId = toast.loading(
          `Promoting ${tagLabel} to ${req.toEnvName}…`,
          {
            action:
              actionUrl && actionLabel
                ? {
                    label: actionLabel,
                    onClick: () => window.open(actionUrl, '_blank', 'noopener'),
                  }
                : undefined,
            description: data.run.status
              ? `status: ${data.run.status}`
              : undefined,
            icon: <Loader2 className="size-4 animate-spin" />,
          },
        )
        onRunStarted({
          actionLabel,
          actionUrl,
          envName: req.toEnvName,
          initialStatus: data.run.status,
          originOrgSlug: orgSlug,
          originProjectId: projectId,
          runId: data.run.run_id,
          runUrl,
          toastId,
        })
      } else {
        const url = releaseUrl ?? runUrl
        toast.success(
          `Promoted ${tagLabel} to ${req.toEnvName}`,
          url
            ? {
                action: {
                  label: 'View',
                  onClick: () => window.open(url, '_blank', 'noopener'),
                },
              }
            : undefined,
        )
      }
      // Non-fatal partial success (e.g. the tag + release cut but the
      // GitHub Deployments POST failed) surfaces as an amber toast.
      if (data.warning) {
        toast.warning(`Promote to ${req.toEnvName} recorded with a warning`, {
          description: data.warning,
          duration: 10_000,
        })
      }
    },
  })

  return {
    deploy: (req) => deployMutation.mutate(req),
    deployPending: deployMutation.isPending,
    deployPendingSha: deployMutation.isPending
      ? (deployMutation.variables?.sha ?? null)
      : null,
    promote: (req) => promoteMutation.mutate(req),
    promotePending: promoteMutation.isPending,
  }
}
