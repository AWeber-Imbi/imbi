import { apiClient } from '@/api/client'
import type { components } from '@/types/api-generated'

export type ErrorBreadcrumb = Schemas['ErrorBreadcrumb']

export type ErrorDeployment = Schemas['ErrorDeployment']
export type ErrorDetail = Schemas['ProjectErrorDetail']
export type ErrorEvent = Schemas['ErrorEvent']
export type ErrorFrame = Schemas['ErrorFrame']
/** The filters that the API sends on to the provider. */
export interface ErrorListParams {
  direction?: 'asc' | 'desc'
  environment?: string
  q?: string
  range: ErrorRange
  sort?: 'events' | 'first_seen' | 'last_seen' | 'users'
  source?: string
  status: string
}
export type ErrorRange = '7d' | '14d' | '24h' | '30d'
/** One error: the path of its routes. `environment` is `all` for no split. */
export interface ErrorRef {
  environment: string
  errorId: string
  orgSlug: string
  projectId: string
  source: string
}
export type ErrorRow = Schemas['ErrorRow']
export type FailedProject = Schemas['FailedProject']
export type OrgErrorProject = Schemas['OrgErrorProject']

export type OrgErrorRow = Schemas['OrgErrorRow']
export type OrgErrorsData = Schemas['OrgErrorsResponse']

type Schemas = components['schemas']

const projectErrors = (orgSlug: string, projectId: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/errors`

const errorPath = (r: ErrorRef) =>
  `${projectErrors(r.orgSlug, r.projectId)}/${encodeURIComponent(r.source)}/${encodeURIComponent(r.environment)}/${encodeURIComponent(r.errorId)}`

export const listProjectErrors = (
  orgSlug: string,
  projectId: string,
  params: ErrorListParams,
  signal?: AbortSignal,
) =>
  apiClient.get<Schemas['ProjectErrorsResponse']>(
    `${projectErrors(orgSlug, projectId)}/`,
    { ...params },
    signal,
  )

export const getProjectError = (
  ref: ErrorRef,
  range: ErrorRange,
  signal?: AbortSignal,
) =>
  apiClient.get<Schemas['ProjectErrorResponse']>(
    errorPath(ref),
    { range },
    signal,
  )

export const getProjectErrorEvent = (
  ref: ErrorRef,
  selector: string,
  signal?: AbortSignal,
) => apiClient.get<ErrorEvent>(`${errorPath(ref)}/event`, { selector }, signal)

export const linkProjectErrorTicket = (ref: ErrorRef, ticketId: string) =>
  apiClient.put<Schemas['ErrorTicket']>(`${errorPath(ref)}/ticket`, {
    ticket_id: ticketId,
  })

export const listOrgErrors = (
  orgSlug: string,
  params: ErrorListParams,
  signal?: AbortSignal,
) =>
  apiClient.get<Schemas['OrgErrorsResponse']>(
    `/organizations/${encodeURIComponent(orgSlug)}/errors/`,
    { ...params },
    signal,
  )

export const listErrorProviderProjects = (
  orgSlug: string,
  projectId: string,
  source: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Schemas['ProviderProject'][]>(
    `${projectErrors(orgSlug, projectId)}/provider-projects`,
    { source },
    signal,
  )
