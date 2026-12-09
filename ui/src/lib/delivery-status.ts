import type { ProjectListItem } from '@/api/endpoints'

export type DeliveryStatus = 'deploying' | 'failed' | 'held' | 'ready'

// The slim list item with the environments that a pending release
// approval holds (D7). The hand-written ProjectListItem does not have it.
export type PipelineProject = ProjectListItem & {
  held_environments?: string[]
}

/**
 * The statuses of a project on Work › Deployments. A project can have
 * more than one: deploying to production and ready for staging.
 */
export function deliveryStatuses(project: PipelineProject): DeliveryStatus[] {
  const latest = Object.values(project.latest_deployments ?? {})
  const result: DeliveryStatus[] = []
  if (project.drift_pairs.length > 0 || project.release_drifted) {
    result.push('ready')
  }
  if (
    latest.some((d) => d.status === 'pending' || d.status === 'in_progress')
  ) {
    result.push('deploying')
  }
  if (latest.some((d) => d.status === 'failed' || d.status === 'rolled_back')) {
    result.push('failed')
  }
  if ((project.held_environments ?? []).length > 0) result.push('held')
  return result
}

/**
 * The newest deploy to a terminal environment (`terminals` are slugs),
 * and whether one is in flight there now.
 */
export function lastTerminalDeploy(
  project: PipelineProject,
  terminals: string[],
): { at: null | string; inProgress: boolean } {
  let at: null | string = null
  let inProgress = false
  for (const slug of terminals) {
    const release = project.current_releases?.[slug]
    if (release && (at === null || release.deployed_at > at)) {
      at = release.deployed_at
    }
    const status = project.latest_deployments?.[slug]?.status
    if (status === 'pending' || status === 'in_progress') inProgress = true
  }
  return { at, inProgress }
}
