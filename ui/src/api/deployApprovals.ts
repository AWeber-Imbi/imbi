import { apiClient } from '@/api/client'
import { apiErrorDetail } from '@/lib/apiError'
import type { components } from '@/types/api-generated'

export type DeployApproval = components['schemas']['DeployApproval']

/** The detail of a deploy that an environment refused for no approval. */
export interface DeployApprovalRefusal {
  environment: string
  message: string
  sha: null | string
}

const base = (orgSlug: string, projectId: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/deploy-approvals`

export const approveDeploy = (
  orgSlug: string,
  projectId: string,
  body: { committish: string; environment: string; reason?: string },
) => apiClient.post<DeployApproval>(base(orgSlug, projectId), body)

/** The refusal of a deploy that needs an approval (J24), if `error` is one. */
export const deployApprovalRefusal = (error: unknown) =>
  apiErrorDetail<DeployApprovalRefusal>(error, 'deploy_approval_required')
