import type {
  IdentitySourceType,
  SecretAuditEvent,
  SecretBinding,
  SecretBindingCreate,
  SecretBindingPatch,
  SecretBindingValidation,
  SecretGrant,
  SecretGrantCreate,
  SecretGrantPatch,
  SecretProvider,
  SecretProviderCreate,
  SecretProviderPatch,
  SecretProviderTest,
  SecretProviderType,
  SecretResolution,
  TokenExchangerType,
  WorkloadIdentity,
  WorkloadIdentityPut,
} from '@/components/admin/secrets/types'
import type {
  ProjectRun,
  RunStart,
  Selection,
  Swarm,
  SwarmCreate,
  SwarmRun,
  SwarmSlack,
  SwarmVersion,
  SwarmVersionDetail,
  SwarmWrite,
} from '@/components/swarms/types'
import type {
  Choice,
  ChoicesRequest,
  OrgRun,
  OrgRunCount,
  ScriptPreviewRequest,
  ScriptPreviewResult,
  SideEffectResolve,
  StaleSideEffect,
  StepType,
  TestRunResult,
  ValidationResult,
  Workflow,
  WorkflowRun,
  WorkflowRunDetail,
  WorkflowSummary,
  WorkflowVersion,
  WorkflowWrite,
} from '@/components/workflows/types'
import {
  ENVIRONMENT_BASE_FIELDS,
  PROJECT_TYPE_BASE_FIELDS,
  TEAM_BASE_FIELDS,
} from '@/lib/constants'
import type { DeliveryMode } from '@/lib/delivery'
import { treatNotFoundAsNull } from '@/lib/queryHelpers'
import { slugify } from '@/lib/utils'
import type {
  AdminSettings,
  AdminUser,
  AdminUserCreate,
  Advisory,
  Agent,
  AgentCreate,
  AgentMarketplace,
  AgentPlatformConfig,
  AgentPlatformConfigResponse,
  AgentToolCatalog,
  AgentUpdate,
  AgentUsage,
  AgentVersion,
  AIDiscoveryResponse,
  AIModel,
  AIModelCreate,
  AIModelImportRequest,
  AIModelImportResult,
  AIPriceSyncApplyRequest,
  AIPriceSyncApplyResult,
  AIPriceSyncPreview,
  AIProvider,
  AIProviderCreate,
  AIProviderDriver,
  ApiKey,
  ApiKeyCreated,
  ArchiveProjectResponse,
  AuthProvider,
  Blueprint,
  BlueprintCreate,
  CapabilityAssignment,
  CapabilityAssignmentsUpdate,
  CapabilityKind,
  ClientCredential,
  ClientCredentialCreate,
  ClientCredentialCreated,
  CommitCheckStatus,
  ComponentNote,
  ComponentSearchResponse,
  ComponentStatus,
  ComponentStatusResponse,
  ComponentUsage,
  ConfigKeyResponse,
  ConfigKeyValueResponse,
  ConfigPrefixResponse,
  ConfigVersionResponse,
  CurrentReleaseEnvironment,
  DashboardMetrics,
  DashboardStatus,
  DefaultAIModel,
  DeploymentCompareResult,
  DeploymentMetrics,
  DeploymentPromoteRequest,
  DeploymentRun,
  DeploymentTriggerRequest,
  DeploymentTriggerResponse,
  Document,
  DocumentAnalytics,
  DocumentAttachment,
  DocumentCreate,
  DocumentEditorsResponse,
  DocumentLiker,
  DocumentLikerListResponse,
  DocumentLikeState,
  DocumentListResponse,
  DocumentReader,
  DocumentReaderListResponse,
  DocumentReadEvent,
  DocumentReadSummary,
  DocumentReadSummaryResponse,
  DocumentTemplate,
  DocumentTemplateCreate,
  DocumentVersion,
  DocumentVersionListResponse,
  DraftReleaseNotesRequest,
  DraftReleaseNotesResponse,
  EgressDestination,
  EgressDestinationChange,
  EgressDestinationCreate,
  EgressDestinationUpdate,
  EgressSyncStatus,
  Environment,
  EnvironmentCreate,
  GraphQueryResult,
  GraphSchema,
  HarnessPool,
  IdentityConnectionPollResponse,
  IdentityConnectionResponse,
  IdentityConnectionStartRequest,
  IdentityConnectionStartResponse,
  IggyTopics,
  IncidentResult,
  Initiative,
  InitiativeCoverage,
  InitiativeEvent,
  InitiativeNumbers,
  InitiativeProposal,
  InitiativeWrite,
  Integration,
  IntegrationCreate,
  IntegrationUpdate,
  InviteResult,
  LatestDeployment,
  LifecyclePreviewResponse,
  LinkDefinition,
  LinkDefinitionCreate,
  ListedTicketLink,
  LocalAuthConfig,
  LogHistogramBucket,
  LoginRequest,
  LogResultResponse,
  LogSourceResponse,
  MCPServer,
  MCPServerCreate,
  MCPServerTestConfig,
  MCPServerTestResult,
  MCPServerUpdate,
  MemberInvite,
  MergeCheck,
  MfaSetup,
  MfaStatus,
  OperationsLogFilters,
  OperationsLogRecord,
  Organization,
  OrganizationCreate,
  OrganizationMember,
  PatchOperation,
  PendingDeployResponse,
  PluginAssignmentResponse,
  PluginEdge,
  PluginEdgePut,
  PluginEntity,
  PluginEntityCreate,
  PluginPackage,
  PMAgent,
  PMMessage,
  PoolShares,
  ProblemPackagesResponse,
  Project,
  ProjectCreate,
  ProjectDeletedResponse,
  ProjectGraphResponse,
  ProjectIntegrationAssignment,
  ProjectIntegrationsUpdate,
  ProjectMutationResponse,
  ProjectRelationshipsResponse,
  ProjectServiceEdge,
  ProjectServiceEdgeCreate,
  ProjectType,
  ProjectTypeCreate,
  Prompt,
  PromptCreate,
  PromptResolution,
  PromptRunRequest,
  PromptRunResponse,
  PromptVersion,
  PromptVersionCreate,
  ProposalCounts,
  ProposalFilters,
  PullRequestListResponse,
  RecentCommit,
  Release,
  ReleaseDependenciesResponse,
  Role,
  RoleCreate,
  RoleDetail,
  RoleUser,
  ScoringPolicy,
  ScoringPolicyCategory,
  ScoringPolicyCreate,
  ServiceAccount,
  ServiceAccountCreate,
  Tag,
  TagFormat,
  Team,
  TeamCreate,
  TeamKey,
  TeamMember,
  TeamReviewQueue,
  Ticket,
  TicketAttachment,
  TicketCounts,
  TicketCreate,
  TicketDecision,
  TicketDetail,
  TicketEvent,
  TicketFilterable,
  TicketHandOff,
  TicketLabel,
  TicketLink,
  TicketLinkSet,
  TicketListItem,
  TicketOverride,
  TicketPosition,
  TicketProject,
  TicketRelations,
  TicketReopen,
  TicketResolve,
  TicketRetry,
  TicketsMoved,
  TicketStatus,
  TicketStatusSet,
  TicketSubject,
  TicketTodo,
  TicketUpdate,
  TicketWaiting,
  TokenResponse,
  Upload,
  UserResponse,
  Webhook,
  WebhookCreate,
  WorkNext,
} from '@/types'
import type { components } from '@/types/api-generated'
import type {
  AddReplyBody,
  Comment,
  CommentThread,
  CreateThreadBody,
} from '@/types/comments'

import { apiClient, ApiError, apiUrl, refreshAccessToken } from './client'

// Re-export for backward compatibility with modules that import from here.
export type { PatchOperation }

export const executeGraphQuery = (
  body: { params?: Record<string, unknown>; query: string },
  signal?: AbortSignal,
) => apiClient.post<GraphQueryResult>('/admin/graph/query', body, signal)

export const getGraphSchema = (signal?: AbortSignal) =>
  apiClient.get<GraphSchema>('/admin/graph/schema', undefined, signal)

export const getAuthProviders = (signal?: AbortSignal) =>
  apiClient.get<{ default_redirect: string; providers: AuthProvider[] }>(
    '/auth/providers',
    undefined,
    signal,
  )

export const loginWithPassword = (credentials: LoginRequest) =>
  apiClient.post<TokenResponse>('/auth/login', credentials)

export const confirmPasswordReset = (token: string, password: string) =>
  apiClient.post<void>('/auth/password-reset/confirm', { password, token })

// The API answers a password login for an MFA user that sent no code with
// 401 "MFA code required". ApiError does not keep the X-MFA-Required
// header, so match the detail instead.
export const isMfaRequiredError = (error: unknown): boolean =>
  error instanceof ApiError &&
  error.status === 401 &&
  (error.data as undefined | { detail?: unknown })?.detail ===
    'MFA code required'

export const getMfaStatus = (signal?: AbortSignal) =>
  apiClient.get<MfaStatus>('/mfa/status', undefined, signal)

export const setupMfa = () => apiClient.post<MfaSetup>('/mfa/setup')

export const verifyMfa = (code: string) =>
  apiClient.post<void>('/mfa/verify', { code })

// Password users confirm with their password; OAuth-only users with a code.
export const disableMfa = (
  body: { current_password: string } | { mfa_code: string },
) => apiClient.delete<void>('/mfa/disable', undefined, body)

// The refresh token is sent as an HttpOnly cookie (C2), not in the body.
// Use the shared refresh so that two callers (or two tabs) never send the
// same cookie twice, which the API treats as token reuse.
export const refreshToken = async (): Promise<
  Pick<TokenResponse, 'access_token'>
> => ({ access_token: await refreshAccessToken() })

export const logoutAuth = () => apiClient.post<void>('/auth/logout', {})

// GET /users/me resolves the caller from their token and, unlike
// /users/{email}, includes the effective `permissions` set the UI gates on.
export const getCurrentUser = (signal?: AbortSignal) =>
  apiClient.get<UserResponse>('/users/me', undefined, signal)

// PATCH /users/me changes only the caller's own display name.
export const updateCurrentUserDisplayName = (displayName: string) =>
  apiClient.patch<void>('/users/me', [
    { op: 'replace', path: '/display_name', value: displayName },
  ])

export const getProjects = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Project[]> => {
  const response = await apiClient.get<Project[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

// Slim variant: returns a trimmed ``ProjectListItem`` payload (just
// the fields the projects-list view reads). Used by the projects
// page to keep the cached array compact in memory; other callers
// can opt in once their consumers are audited.
export interface ProjectListItem {
  archived: boolean
  closed_pr_count: number
  current_releases: Record<
    string,
    {
      committish?: null | string
      deployed_at: string
      performed_by?: null | string
      tag?: null | string
    }
  >
  delivery_mode?: DeliveryMode
  description: null | string
  // The promotion steps that need action, as the server judged them.
  drift_pairs: {
    base: ProjectListItem['environments'][number]
    head: ProjectListItem['environments'][number]
    oldest: null | string
  }[]
  // `"<base>..<head>"` -> whether CI flagged any commit in that range.
  // Keyed by the two committishes of one promotion step; a step with no
  // entry was never evaluated.
  drift_ranges?: Record<string, boolean>
  environments: {
    label_color?: null | string
    name: string
    slug: string
    sort_order: number
  }[]
  // A deployment plugin serves the project, so its Deployments tab
  // exists. Without one, the list shows no links to that tab.
  has_deployment_plugin: boolean
  id: string
  // Newer attempt than `current_releases` in the same environment, when
  // one exists; see `LatestDeployment`.
  latest_deployments?: Record<string, LatestDeployment>
  name: string
  open_pr_count: number
  project_types: {
    deployable: boolean
    name: string
    releasable: boolean
    slug: string
  }[]
  // Commits past the latest tag need a release (releasable projects).
  release_drifted: boolean
  release_summary: null | {
    commits_since_tag: number
    drift_answered?: number
    drift_detected?: boolean
    head_author: null | string
    head_author_login: null | string
    head_authored_at: null | string
    head_sha: null | string
    head_short_sha: null | string
    latest_tag: null | string
    latest_tag_at: null | string
    latest_tag_author: null | string
    latest_tag_sha: null | string
    oldest_actionable_at?: null | string
  }
  score: null | number
  slug: string
  // The caller starred the project.
  starred: boolean
  team: { name: string; slug: string }
  viewer_closed_pr_count: number
  viewer_open_pr_count: number
}

export const getProjectsSlim = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<ProjectListItem[]> => {
  const response = await apiClient.get<ProjectListItem[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/?slim=true`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

// Per-user project stars. Both calls are idempotent and return 204.
const projectStarPath = (orgSlug: string, projectId: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/star`

export const starProject = (orgSlug: string, projectId: string) =>
  apiClient.put<void>(projectStarPath(orgSlug, projectId))

export const unstarProject = (orgSlug: string, projectId: string) =>
  apiClient.delete<void>(projectStarPath(orgSlug, projectId))

// The slim list entry of one project, for the fields only the list
// carries (`drift_ranges`, `release_summary`). Null when not found.
export const getProjectListItem = async (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<null | ProjectListItem> => {
  const response = await apiClient.get<ProjectListItem[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/`,
    { include_archived: true, project_id: projectId, slim: true },
    signal,
  )
  return Array.isArray(response) ? (response[0] ?? null) : null
}

export const getProject = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Project>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}`,
    undefined,
    signal,
  )

export interface AttributeContribution {
  attribute_name: string
  category?: ScoringPolicyCategory
  condition_result?: boolean | null
  /** A short fix hint set on the policy. */
  hint?: null | string
  link_slug?: null | string
  mapped_score: number
  matched_neighbours?: MatchedNeighbour[]
  /** The best mapped score the policy can give. */
  max_score: number
  policy_slug: string
  value: unknown
  weight: number
  weighted_contribution: number
}

export interface MatchedNeighbour {
  id: string
  name?: null | string
  slug?: null | string
}

interface ScoreBreakdown {
  attribute_contributions: AttributeContribution[]
  base_score: number
  unfloored_total: number
}

export const getProjectBreakdown = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Project & { breakdown?: ScoreBreakdown }>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}`,
    { breakdown: true },
    signal,
  )

export interface ProjectSchemaResponse {
  sections: ProjectSchemaSection[]
}

export interface ProjectSchemaSection {
  description?: null | string
  name: string
  properties: Record<string, ProjectSchemaSectionProperty>
  required?: string[]
  // `environment` for relationship (DEPLOYED_IN) blueprints whose properties
  // describe per-environment edge attributes; `project` (default) for node
  // blueprints describing project-level attributes.
  scope?: 'environment' | 'project'
  slug: string
}

export interface ProjectSchemaSectionProperty {
  /** `text/markdown` renders a string as Markdown. */
  contentMediaType?: null | string
  default?: unknown
  description?: null | string
  enum?: null | string[]
  format?: null | string
  items?: null | {
    enum?: null | string[]
    format?: null | string
    maxLength?: null | number
    minLength?: null | number
    multipleOf?: null | number
    pattern?: null | string
    type?: null | string
  }
  maximum?: null | number
  maxLength?: null | number
  minimum?: null | number
  minLength?: null | number
  multipleOf?: null | number
  pattern?: null | string
  title?: null | string
  type?: null | string
  // Optional value-display transform applied to the rendered string
  // (independent of `x-ui` color/icon resolution, which keys off the raw
  // value). `format: "humanize"` → underscores/hyphens to spaces + Title Case.
  'x-display'?: null | {
    format?: null | string
  }
  'x-ui'?: null | {
    'color-age'?: Record<string, string>
    'color-map'?: Record<string, string>
    'color-range'?: Record<string, string>
    editable?: boolean
    /** The slug of an organization field group. */
    group?: string
    'icon-age'?: Record<string, string>
    'icon-map'?: Record<string, string>
    'icon-range'?: Record<string, string>
    /** The position of the field in its group; A to Z after these. */
    order?: number
    /** A ticket custom field whose value shows on ticket rows. */
    summary?: boolean
  }
}

export const getProjectSchema = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ProjectSchemaResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/schema`,
    undefined,
    signal,
  )

// Schema for a project that does not exist yet, matched on the given
// project types and environments (used by the New Project dialog).
export const getNewProjectSchema = (
  orgSlug: string,
  projectTypeSlugs: string[],
  environmentSlugs: string[],
  signal?: AbortSignal,
) =>
  apiClient.get<ProjectSchemaResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/schema`,
    { environment: environmentSlugs, project_type: projectTypeSlugs },
    signal,
  )

export const getProjectRelationships = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ProjectRelationshipsResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/relationships`,
    undefined,
    signal,
  )

export const getProjectsGraph = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<ProjectGraphResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/graph`,
    undefined,
    signal,
  )

export const addProjectRelationship = (
  orgSlug: string,
  projectId: string,
  targetId: string,
) =>
  apiClient.post<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/relationships/${encodeURIComponent(targetId)}`,
  )

export const removeProjectRelationship = (
  orgSlug: string,
  projectId: string,
  targetId: string,
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/relationships/${encodeURIComponent(targetId)}`,
  )

export const createProject = (orgSlug: string, project: ProjectCreate) =>
  apiClient.post<Project>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/`,
    project,
  )

// Targeted update of a project's DEPLOYED_IN edge attributes for one
// environment (per-key set; a `null` value removes the property). Unlike a
// project PATCH this touches only that one edge, so it's safe for inline
// edits. Returns the updated edge properties.
export const patchEnvironmentEdge = (
  orgSlug: string,
  projectId: string,
  envSlug: string,
  updates: Record<string, unknown>,
) =>
  apiClient.patch<Record<string, unknown>>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/environments/${encodeURIComponent(envSlug)}`,
    updates,
  )

export const patchProject = (
  orgSlug: string,
  projectId: string,
  operations: PatchOperation[],
  options?: { transferRepository?: boolean },
) => {
  // ``transfer_repository`` is the opt-in for the relocate dispatch
  // (lifecycle plugins moving the backing remote when project types
  // change).  Default is ``false`` so the URL only carries the param
  // when a caller explicitly opted in.
  const query =
    options?.transferRepository === true ? '?transfer_repository=true' : ''
  return apiClient.patch<ProjectMutationResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}${query}`,
    operations,
  )
}

export const deleteProject = (
  orgSlug: string,
  projectId: string,
  options?: { deleteRepository?: boolean },
) => {
  // ``delete_repository`` defaults server-side to ``true`` so the
  // common case (delete project + remote together) needs no flag.
  // Only emit the param when the operator explicitly opted *out*.
  const query =
    options?.deleteRepository === false ? '?delete_repository=false' : ''
  return apiClient.delete<ProjectDeletedResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}${query}`,
  )
}

export const previewProjectLifecycle = (
  orgSlug: string,
  projectId: string,
  projectTypeSlugs: string[],
  signal?: AbortSignal,
) => {
  const params = new URLSearchParams()
  for (const slug of projectTypeSlugs) {
    params.append('project_type_slugs', slug)
  }
  return apiClient.get<LifecyclePreviewResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/lifecycle/preview?${params.toString()}`,
    undefined,
    signal,
  )
}

export const archiveProject = (orgSlug: string, projectId: string) =>
  apiClient.post<ArchiveProjectResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/archive`,
  )

export const unarchiveProject = (orgSlug: string, projectId: string) =>
  apiClient.post<ArchiveProjectResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/unarchive`,
  )

// Link Definitions (org-scoped)
export const listLinkDefinitions = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<LinkDefinition[]> => {
  const response = await apiClient.get<LinkDefinition[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/link-definitions/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createLinkDefinition = (
  orgSlug: string,
  data: LinkDefinitionCreate,
) =>
  apiClient.post<LinkDefinition>(
    `/organizations/${encodeURIComponent(orgSlug)}/link-definitions/`,
    data,
  )

export const updateLinkDefinition = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<LinkDefinition>(
    `/organizations/${encodeURIComponent(orgSlug)}/link-definitions/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteLinkDefinition = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/link-definitions/${encodeURIComponent(slug)}`,
  )

// Document Templates (org-scoped). `context` keeps only templates whose
// type matches the attachment context (or is 'global').
export const listDocumentTemplates = async (
  orgSlug: string,
  signal?: AbortSignal,
  context?: DocumentAttachment['kind'],
): Promise<DocumentTemplate[]> => {
  const response = await apiClient.get<DocumentTemplate[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/document-templates/`,
    context ? { context } : undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createDocumentTemplate = (
  orgSlug: string,
  data: DocumentTemplateCreate,
) =>
  apiClient.post<DocumentTemplate>(
    `/organizations/${encodeURIComponent(orgSlug)}/document-templates/`,
    data,
  )

export const updateDocumentTemplate = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<DocumentTemplate>(
    `/organizations/${encodeURIComponent(orgSlug)}/document-templates/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteDocumentTemplate = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/document-templates/${encodeURIComponent(slug)}`,
  )

export interface OperationsLogMetrics {
  deploys: number
  deploys_by_environment: Record<string, number>
  environments: number
  event_count: number
  projects: number
  team_members: number
}

export interface OperationsLogPage {
  entries: OperationsLogRecord[]
  metrics?: OperationsLogMetrics
  nextCursor?: string
}

interface OperationsLogEnvelope {
  data: OperationsLogRecord[]
  metrics: null | OperationsLogMetrics
}

function parseNextCursor(headers: Headers): string | undefined {
  const link = headers.get('link')
  if (!link) return undefined
  const match = link.match(/<([^>]+)>;\s*rel="next"/)
  if (!match) return undefined
  try {
    const url = new URL(match[1], window.location.origin)
    return url.searchParams.get('cursor') || undefined
  } catch {
    return undefined
  }
}

// fallow-ignore-next-line complexity
export const listOperationsLog = async (
  orgSlug: string,
  params: {
    cursor?: string
    filters?: OperationsLogFilters
    limit?: number
    // The metrics are aggregates over every matching entry, so the server
    // computes them only when a caller asks (#1297).
    metrics?: boolean
  },
  signal?: AbortSignal,
): Promise<OperationsLogPage> => {
  const query: Record<string, unknown> = { limit: params.limit ?? 50 }
  if (params.cursor) query.cursor = params.cursor
  if (!params.metrics) query.include_metrics = false
  if (params.filters) {
    for (const [k, v] of Object.entries(params.filters)) {
      if (v) query[k] = v
    }
  }
  const { data, headers } =
    await apiClient.getWithHeaders<OperationsLogEnvelope>(
      `/organizations/${encodeURIComponent(orgSlug)}/operations-log/`,
      query,
      signal,
    )
  return {
    entries: Array.isArray(data?.data) ? data.data : [],
    metrics: data?.metrics ?? undefined,
    nextCursor: parseNextCursor(headers),
  }
}

export const getOperationsLogEntry = (
  orgSlug: string,
  entryId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<OperationsLogRecord>(
    `/organizations/${encodeURIComponent(orgSlug)}/operations-log/${encodeURIComponent(entryId)}`,
    undefined,
    signal,
  )

/** Deploys per day and environment over the last `days` days in `tz`. */
export const getDeploymentMetrics = (
  orgSlug: string,
  params: { days?: number; tz: string },
  signal?: AbortSignal,
) =>
  apiClient.get<DeploymentMetrics>(
    `/organizations/${encodeURIComponent(orgSlug)}/operations-log/deployment-metrics`,
    params,
    signal,
  )

export interface OperationsLogCreate {
  completed_at?: null | string
  description: string
  entry_type: string
  environment_slug: string
  link?: null | string
  notes?: null | string
  occurred_at?: null | string
  performed_by?: null | string
  project_id: string
  project_slug: string
  ticket_slug?: null | string
  version?: null | string
}

export const createOperationsLogEntry = (
  orgSlug: string,
  body: OperationsLogCreate,
) =>
  apiClient.post<OperationsLogRecord>(
    `/organizations/${encodeURIComponent(orgSlug)}/operations-log/`,
    body,
  )

export interface OpsLogTemplate {
  label: string
  summary?: null | string
}

export interface PluginOpsLogTemplates {
  name: string
  slug: string
  templates: Record<string, OpsLogTemplate>
}

interface PluginOpsLogTemplatesEnvelope {
  plugins: PluginOpsLogTemplates[]
}

export const listPluginOpsLogTemplates = async (
  signal?: AbortSignal,
): Promise<PluginOpsLogTemplates[]> => {
  const data = await apiClient.get<PluginOpsLogTemplatesEnvelope>(
    '/operations-log/plugin-templates',
    undefined,
    signal,
  )
  return Array.isArray(data?.plugins) ? data.plugins : []
}

// Events

export interface AdminEventsFilters {
  attributed_to?: string
  /** Filters on `metadata.event_type` (e.g. `'pull_request'`) — the
   *  per-source label the gateway resolved from the webhook's
   *  configured selector. Used together with `type='webhook'` to
   *  narrow within the webhook category. */
  event_type?: string
  project_id?: string
  since?: string
  /** Event *category*. `'webhook'` for inbound webhook deliveries.
   *  Wider categories (e.g. system-generated events) may land in
   *  the same table later. */
  type?: string
  until?: string
  /** Filters on `metadata.webhook_id`: the deliveries of one webhook. */
  webhook_id?: string
}

/**
 * Per-handler dispatch outcome attached to webhook events by the
 * gateway's phase-2 metadata write. `status` may be 'succeeded',
 * 'failed', or 'skipped'; `error` and `duration_ms` are optional.
 */
export interface EventHandlerOutcome {
  duration_ms?: number
  error?: string
  handler: string
  status: string
}

export interface EventRecord {
  attributed_to: string
  id: string
  integration: string
  metadata: Record<string, unknown>
  payload: Record<string, unknown>
  project_id: string
  recorded_at: string
  type: string
  /** Increments with each phase of the gateway's two-phase recording.
   *  0 = phase-1 (initial record), 1 = phase-2 (dispatch outcome). */
  version?: number
}

export interface EventsPage {
  entries: EventRecord[]
  nextCursor?: string
}

interface EventsEnvelope {
  data: EventRecord[]
}

export const listAdminEvents = async (
  params: {
    cursor?: string
    filters?: AdminEventsFilters
    limit?: number
    orgSlug: string
  },
  signal?: AbortSignal,
): Promise<EventsPage> => {
  const query: Record<string, unknown> = { limit: params.limit ?? 100 }
  if (params.cursor) query.cursor = params.cursor
  if (params.filters) {
    for (const [k, v] of Object.entries(params.filters)) {
      if (v) query[k] = v
    }
  }
  const { data, headers } = await apiClient.getWithHeaders<EventsEnvelope>(
    `/organizations/${encodeURIComponent(params.orgSlug)}/events/`,
    query,
    signal,
  )
  return {
    entries: Array.isArray(data?.data) ? data.data : [],
    nextCursor: parseNextCursor(headers),
  }
}

export const getEvent = (
  orgSlug: string,
  eventId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<EventRecord>(
    `/organizations/${encodeURIComponent(orgSlug)}/events/${encodeURIComponent(eventId)}`,
    undefined,
    signal,
  )

export const listProjectEvents = async (
  params: {
    cursor?: string
    limit?: number
    orgSlug: string
    projectId: string
    type?: string
  },
  signal?: AbortSignal,
): Promise<EventsPage> => {
  const query: Record<string, unknown> = { limit: params.limit ?? 50 }
  if (params.cursor) query.cursor = params.cursor
  if (params.type) query.type = params.type
  const { data, headers } = await apiClient.getWithHeaders<EventsEnvelope>(
    `/organizations/${encodeURIComponent(params.orgSlug)}/projects/${encodeURIComponent(params.projectId)}/events/`,
    query,
    signal,
  )
  return {
    entries: Array.isArray(data?.data) ? data.data : [],
    nextCursor: parseNextCursor(headers),
  }
}

export const listEnvironments = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Environment[]> => {
  const response = await apiClient.get<Environment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/environments/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createEnvironment = (orgSlug: string, env: EnvironmentCreate) =>
  apiClient.post<Environment>(
    `/organizations/${encodeURIComponent(orgSlug)}/environments/`,
    env,
  )

export const updateEnvironment = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Environment>(
    `/organizations/${encodeURIComponent(orgSlug)}/environments/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteEnvironment = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/environments/${encodeURIComponent(slug)}`,
  )

export const getEnvironmentSchema = (signal?: AbortSignal) =>
  getDynamicSchema('EnvironmentRequest', ENVIRONMENT_BASE_FIELDS, signal)

// Admin - Project Types
export const listProjectTypes = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<ProjectType[]> => {
  const response = await apiClient.get<ProjectType[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/project-types/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createProjectType = (orgSlug: string, pt: ProjectTypeCreate) =>
  apiClient.post<ProjectType>(
    `/organizations/${encodeURIComponent(orgSlug)}/project-types/`,
    pt,
  )

export const updateProjectType = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<ProjectType>(
    `/organizations/${encodeURIComponent(orgSlug)}/project-types/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteProjectType = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/project-types/${encodeURIComponent(slug)}`,
  )

export const getProjectTypeSchema = (signal?: AbortSignal) =>
  getDynamicSchema('ProjectTypeRequest', PROJECT_TYPE_BASE_FIELDS, signal)

// Admin - User Management
export const listAdminUsers = async (
  params?: {
    is_active?: boolean
    is_admin?: boolean
  },
  signal?: AbortSignal,
): Promise<AdminUser[]> => {
  const response = await apiClient.get<AdminUser[]>('/users/', params, signal)
  // Users endpoint returns array directly, not wrapped in { data: [] }
  return Array.isArray(response) ? response : []
}

export const getAdminUser = (email: string, signal?: AbortSignal) =>
  apiClient.get<AdminUser>(
    `/users/${encodeURIComponent(email)}`,
    undefined,
    signal,
  )

export const createAdminUser = (user: AdminUserCreate) =>
  apiClient.post<AdminUser>('/users/', user)

export const updateAdminUser = (email: string, operations: PatchOperation[]) =>
  apiClient.patch<AdminUser>(`/users/${encodeURIComponent(email)}`, operations)

export const deleteAdminUser = (email: string) =>
  apiClient.delete<void>(`/users/${encodeURIComponent(email)}`)

export const resetUserMfa = (email: string) =>
  apiClient.delete<void>(`/users/${encodeURIComponent(email)}/mfa`)

// User organization membership
export const addUserToOrg = (
  email: string,
  data: { organization_slug: string; role_slug: string },
) => apiClient.post(`/users/${encodeURIComponent(email)}/organizations`, data)

export const updateUserOrgRole = (
  email: string,
  orgSlug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch(
    `/users/${encodeURIComponent(email)}/organizations/${encodeURIComponent(orgSlug)}`,
    operations,
  )

export const removeUserFromOrg = (email: string, orgSlug: string) =>
  apiClient.delete(
    `/users/${encodeURIComponent(email)}/organizations/${encodeURIComponent(orgSlug)}`,
  )

// Admin - Roles Management
export const getRoles = async (signal?: AbortSignal): Promise<Role[]> => {
  const response = await apiClient.get<Role[]>('/roles/', undefined, signal)
  return Array.isArray(response) ? response : []
}

export const getRole = (slug: string, signal?: AbortSignal) =>
  apiClient.get<RoleDetail>(
    `/roles/${encodeURIComponent(slug)}`,
    undefined,
    signal,
  )

export const createRole = (role: RoleCreate) =>
  apiClient.post<RoleDetail>('/roles/', role)

export const updateRole = (slug: string, operations: PatchOperation[]) =>
  apiClient.patch<RoleDetail>(`/roles/${encodeURIComponent(slug)}`, operations)

export const deleteRole = (slug: string) =>
  apiClient.delete<void>(`/roles/${encodeURIComponent(slug)}`)

export const grantPermission = (slug: string, permissionName: string) =>
  apiClient.post<void>(`/roles/${encodeURIComponent(slug)}/permissions`, {
    permission_name: permissionName,
  })

export const revokePermission = (slug: string, permissionName: string) =>
  apiClient.delete<void>(
    `/roles/${encodeURIComponent(slug)}/permissions/${encodeURIComponent(permissionName)}`,
  )

export const getRoleUsers = async (
  slug: string,
  signal?: AbortSignal,
): Promise<RoleUser[]> => {
  const response = await apiClient.get<RoleUser[]>(
    `/roles/${encodeURIComponent(slug)}/users`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getRoleServiceAccounts = async (
  slug: string,
  signal?: AbortSignal,
): Promise<ServiceAccount[]> => {
  const response = await apiClient.get<ServiceAccount[]>(
    `/roles/${encodeURIComponent(slug)}/service-accounts`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

// Admin - Scoring Policies
export const listScoringPolicies = async (
  signal?: AbortSignal,
): Promise<ScoringPolicy[]> => {
  const response = await apiClient.get<ScoringPolicy[]>(
    '/scoring/policies/',
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createScoringPolicy = (data: ScoringPolicyCreate) =>
  apiClient.post<ScoringPolicy>('/scoring/policies/', data)

export const updateScoringPolicy = (
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<ScoringPolicy>(
    `/scoring/policies/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteScoringPolicy = (slug: string) =>
  apiClient.delete<void>(`/scoring/policies/${encodeURIComponent(slug)}`)

export const rescoreAll = () =>
  apiClient.post<{ enqueued: number }>('/scoring/rescore')

export const rescoreProject = (orgSlug: string, projectId: string) =>
  apiClient.post<{ enqueued: number }>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/score/rescore`,
  )

// Global maintenance operations (admin Maintenance page)

export interface MaintenanceOperation {
  completed_at?: null | string
  description?: null | string
  failures?: null | Record<string, string>
  label: string
  progress?: MaintenanceProgress | null
  running: boolean
  slug: string
  started_at?: null | string
  started_by?: null | string
  state: MaintenanceRunState
}

export interface MaintenanceProgress {
  failed?: null | number
  in_flight?: null | number
  remaining?: null | number
  skipped?: null | number
  succeeded?: null | number
  total?: null | number
}

export type MaintenanceRunState =
  | 'abandoned'
  | 'cancelled'
  | 'completed'
  | 'idle'
  | 'running'

export const getMaintenanceOperations = (signal?: AbortSignal) =>
  apiClient.get<MaintenanceOperation[]>(
    '/maintenance/operations',
    undefined,
    signal,
  )

export const runMaintenanceOperation = (slug: string) =>
  apiClient.post<{ run_id: string; total: number }>(
    `/maintenance/operations/${encodeURIComponent(slug)}/run`,
  )

export const cancelMaintenanceOperation = (slug: string) =>
  apiClient.post<MaintenanceOperation>(
    `/maintenance/operations/${encodeURIComponent(slug)}/cancel`,
  )

// Service pauses (ADR 0034): a paused service claims no new work and
// finishes the work in progress. Paused with `in_flight` 0 is drained;
// `null` means the API cannot count the work of the service.
export type PausableService = 'harness' | 'scheduler' | 'workflows'

export interface ServicePause {
  in_flight: null | number
  paused: boolean
  paused_at?: null | string
  paused_by?: null | string
  reason?: null | string
  service: PausableService
}

export const getServicePauses = (signal?: AbortSignal) =>
  apiClient.get<ServicePause[]>('/maintenance/pauses', undefined, signal)

export const pauseService = (service: PausableService, reason: string) =>
  apiClient.put<ServicePause[]>(`/maintenance/pauses/${service}`, {
    reason: reason || null,
  })

export const resumeService = (service: PausableService) =>
  apiClient.delete<ServicePause[]>(`/maintenance/pauses/${service}`)

// The durable activity log behind the Maintenance page's Activity tab.
// `attempt` rows are one per work item per claim; `activity` rows are what
// an operation recorded while working on one of them, and `run` rows close
// out a whole run.
export type MaintenanceDisposition =
  | 'cancelled'
  | 'completed'
  | 'deferred'
  | 'failed'
  | 'skipped'
  | 'succeeded'

// Outcome totals for the whole filter set, disposition filter excluded —
// what the filter chips count. Returned on the first page only.
export interface MaintenanceLogCounts {
  deferred: number
  failed: number
  skipped: number
  succeeded: number
}

export interface MaintenanceLogEntry {
  action: string
  attempt_id: string
  detail: Record<string, unknown>
  disposition: MaintenanceDisposition
  duration_ms: number
  event_type: MaintenanceLogEventType
  id: string
  item_id: string
  message: string
  occurred_at: string
  project_id: string
  project_slug: string
  run_id: string
  slug: string
  started_by: string
}

export type MaintenanceLogEventType = 'activity' | 'attempt' | 'run'

export interface MaintenanceLogFilters {
  attempt_id?: string
  disposition?: MaintenanceDisposition[]
  event_type?: '' | MaintenanceLogEventType
  project_id?: string
  run_id?: string
  slug?: string
}

export interface MaintenanceLogPage {
  counts?: MaintenanceLogCounts
  entries: MaintenanceLogEntry[]
  nextCursor?: string
}

interface MaintenanceLogEnvelope {
  counts: MaintenanceLogCounts | null
  data: MaintenanceLogEntry[]
}

export const getMaintenanceLog = async (
  params: {
    cursor?: string
    filters?: MaintenanceLogFilters
    limit?: number
  },
  signal?: AbortSignal,
): Promise<MaintenanceLogPage> => {
  const query: Record<string, unknown> = { limit: params.limit ?? 50 }
  if (params.cursor) query.cursor = params.cursor
  for (const [key, value] of Object.entries(params.filters ?? {})) {
    // An empty event_type is meaningful: it asks for the raw stream
    // rather than the default `attempt` view, so it is sent as ''.
    if (value === undefined) continue
    if (Array.isArray(value) && value.length === 0) continue
    query[key] = value
  }
  const { data, headers } =
    await apiClient.getWithHeaders<MaintenanceLogEnvelope>(
      '/maintenance/log',
      query,
      signal,
    )
  return {
    counts: data?.counts ?? undefined,
    entries: Array.isArray(data?.data) ? data.data : [],
    nextCursor: parseNextCursor(headers),
  }
}

export interface AnalysisReport {
  created_at: string
  id: string
  overall_status: AnalysisResultStatus
  project_id: string
  results: AnalysisResult[]
  triggered_by_user_id?: null | string
}

export interface AnalysisResult {
  description: string
  plugin_id: string
  plugin_slug: string
  remediation?: null | RemediationOffer
  slug: string
  status: AnalysisResultStatus
  title: string
}

export type AnalysisResultStatus = 'fail' | 'pass' | 'warn'

export interface RemediationOffer {
  confirm?: null | string
  destructive?: boolean
  id: string
  label: string
  sweepable?: boolean
}

interface RemediateAllResponse {
  outcomes: RemediateOutcome[]
  report: AnalysisReport
}

interface RemediateOutcome {
  plugin_id: string
  result: RemediationResult
  slug: string
}

interface RemediateResponse {
  report: AnalysisReport
  result: RemediationResult
}

interface RemediationResult {
  message: string
  status: 'failed' | 'fixed' | 'noop'
}

export const getProjectAnalysis = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<AnalysisReport>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/analysis/`,
    undefined,
    signal,
  )

export const runProjectAnalysis = (orgSlug: string, projectId: string) =>
  apiClient.post<AnalysisReport>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/analysis/run`,
  )

export const remediateAnalysisFinding = (
  orgSlug: string,
  projectId: string,
  body: { finding_slug: string; plugin_id: string; remediation_id: string },
) =>
  apiClient.post<RemediateResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/analysis/remediate`,
    body,
  )

export const remediateAllAnalysisFindings = (
  orgSlug: string,
  projectId: string,
) =>
  apiClient.post<RemediateAllResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/analysis/remediate-all`,
  )

export interface CommitSyncEnqueueResponse {
  enqueued: boolean
}

export type CommitSyncState =
  | 'failed'
  | 'idle'
  | 'queued'
  | 'running'
  | 'success'

export interface CommitSyncStatus {
  commits_synced: null | number
  error: null | string
  last_synced_at: null | string
  requested_by: null | string
  status: CommitSyncState
  tags_synced: null | number
}

// Enqueue a full commit + tag history backfill (background job). 202 +
// {enqueued} — false when debounced or queueing is unavailable.
export const syncProjectCommitsAndTags = (
  orgSlug: string,
  projectId: string,
): Promise<CommitSyncEnqueueResponse> =>
  apiClient.post<CommitSyncEnqueueResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/commits/sync`,
  )

export const getProjectCommitSyncStatus = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<CommitSyncStatus> =>
  apiClient.get<CommitSyncStatus>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/commits/sync-status`,
    undefined,
    signal,
  )

export interface PRSyncEnqueueResponse {
  enqueued: boolean
}

export type PRSyncState = CommitSyncState

export interface PRSyncStatus {
  error: null | string
  last_synced_at: null | string
  prs_synced: null | number
  requested_by: null | string
  status: PRSyncState
}

// Enqueue a full pull-request history backfill (background job). 202 +
// {enqueued} — false when debounced or queueing is unavailable.
export const syncProjectPullRequests = (
  orgSlug: string,
  projectId: string,
): Promise<PRSyncEnqueueResponse> =>
  apiClient.post<PRSyncEnqueueResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/pull-requests/sync`,
  )

export const getProjectPRSyncStatus = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<PRSyncStatus> =>
  apiClient.get<PRSyncStatus>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/pull-requests/sync-status`,
    undefined,
    signal,
  )

export interface ScoreTrend {
  current: null | number
  delta: null | number
  period_days: number
  previous: null | number
}

export const getScoreTrend = (
  orgSlug: string,
  projectId: string,
  days = 30,
  signal?: AbortSignal,
) =>
  apiClient.get<ScoreTrend>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/score/trend`,
    { days },
    signal,
  )

export type ScoreChangeReason =
  | 'attribute_change'
  | 'blueprint_change'
  | 'bulk_rescore'
  | 'policy_change'
  | 'system'

export interface ScoreHistoryPoint {
  change_reason: null | ScoreChangeReason
  previous_score: null | number
  score: number
  timestamp: string
}

interface ScoreHistory {
  granularity: 'day' | 'hour' | 'raw'
  points: ScoreHistoryPoint[]
  project_id: string
}

export const getScoreHistory = (
  orgSlug: string,
  projectId: string,
  params?: {
    from?: string
    granularity?: 'day' | 'hour' | 'raw'
    to?: string
  },
  signal?: AbortSignal,
) =>
  apiClient.get<ScoreHistory>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/score/history`,
    params,
    signal,
  )

// Admin - Settings (reference data)
export const getAdminSettings = (signal?: AbortSignal) =>
  apiClient.get<AdminSettings>('/admin/settings', undefined, signal)

export const getDashboardStatus = (signal?: AbortSignal) =>
  apiClient.get<DashboardStatus>('/admin/dashboard/status', undefined, signal)

export const getDashboardMetrics = (org: string, signal?: AbortSignal) =>
  apiClient.get<DashboardMetrics>(
    `/organizations/${encodeURIComponent(org)}/dashboard/metrics`,
    // The browser's zone, so the days are the user's days.
    { tz: Intl.DateTimeFormat().resolvedOptions().timeZone },
    signal,
  )

export const getDashboardIggy = (signal?: AbortSignal) =>
  apiClient.get<IggyTopics>('/admin/dashboard/iggy', undefined, signal)

// Admin - Blueprints
export const listBlueprints = async (
  params?: {
    enabled?: boolean
  },
  signal?: AbortSignal,
): Promise<Blueprint[]> => {
  const response = await apiClient.get<Blueprint[]>(
    '/blueprints/',
    params,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getBlueprint = (
  type: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Blueprint>(
    `/blueprints/${encodeURIComponent(type)}/${encodeURIComponent(slug)}`,
    undefined,
    signal,
  )

export const createBlueprint = (blueprint: BlueprintCreate) =>
  apiClient.post<Blueprint>('/blueprints/', blueprint)

export const updateBlueprint = (
  type: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Blueprint>(
    `/blueprints/${encodeURIComponent(type)}/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteBlueprint = (type: string, slug: string) =>
  apiClient.delete<void>(
    `/blueprints/${encodeURIComponent(type)}/${encodeURIComponent(slug)}`,
  )

// Admin - Organizations
export const listOrganizations = async (
  signal?: AbortSignal,
): Promise<Organization[]> => {
  const response = await apiClient.get<Organization[]>(
    '/organizations/',
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createOrganization = (org: OrganizationCreate) =>
  apiClient.post<Organization>('/organizations/', org)

export const updateOrganization = (
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Organization>(
    `/organizations/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteOrganization = (slug: string) =>
  apiClient.delete<void>(`/organizations/${encodeURIComponent(slug)}`)

export const listOrganizationMembers = async (
  slug: string,
  signal?: AbortSignal,
): Promise<OrganizationMember[]> => {
  const response = await apiClient.get<OrganizationMember[]>(
    `/organizations/${encodeURIComponent(slug)}/members`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

const memberPath = (orgSlug: string, email: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/members/${encodeURIComponent(email)}`

export const inviteOrganizationMember = (orgSlug: string, data: MemberInvite) =>
  apiClient.post<InviteResult>(
    `/organizations/${encodeURIComponent(orgSlug)}/members/invite`,
    data,
  )

export const updateOrganizationMemberRole = (
  orgSlug: string,
  email: string,
  operations: PatchOperation[],
) => apiClient.patch<void>(memberPath(orgSlug, email), operations)

export const removeOrganizationMember = (orgSlug: string, email: string) =>
  apiClient.delete<void>(memberPath(orgSlug, email))

// Dynamic blueprint schema extraction from OpenAPI spec

export interface DynamicFieldSchema {
  default?: unknown
  description?: string
  enum?: string[]
  format?: string
  items?: {
    enum?: string[]
    format?: string
    maxLength?: number
    minLength?: number
    multipleOf?: number
    pattern?: string
    type?: string
  }
  maximum?: number
  maxLength?: number
  minimum?: number
  minLength?: number
  multipleOf?: number
  pattern?: string
  title?: string
  type?: string
}

export interface DynamicSchema {
  properties: Record<string, DynamicFieldSchema>
  required?: string[]
}

interface OpenApiResponse {
  components?: {
    schemas?: Record<
      string,
      {
        properties?: Record<string, Record<string, unknown>>
        required?: string[]
      }
    >
  }
}

// Flatten Pydantic/OpenAPI 3.1 anyOf nullable patterns.
// e.g. { anyOf: [{type:"string",format:"email"},{type:"null"}] } → {type:"string",format:"email"}
function flattenNullableAnyOf(
  prop: Record<string, unknown>,
): DynamicFieldSchema {
  const anyOf = prop.anyOf as Record<string, unknown>[] | undefined
  if (!Array.isArray(anyOf)) return prop as DynamicFieldSchema
  const nonNull = anyOf.filter((v) => v.type !== 'null')
  if (nonNull.length === 1) {
    const { anyOf: _, ...rest } = prop
    return { ...rest, ...nonNull[0] } as DynamicFieldSchema
  }
  return prop as DynamicFieldSchema
}

/**
 * Fetch the dynamic (blueprint) fields for a given OpenAPI schema name,
 * filtering out the provided base fields.
 */
const getDynamicSchema = async (
  schemaName: string,
  baseFields: string[],
  signal?: AbortSignal,
): Promise<DynamicSchema | null> => {
  const response = await apiClient.get<OpenApiResponse>(
    '/openapi.json',
    undefined,
    signal,
  )
  const schema = response.components?.schemas?.[schemaName]
  if (!schema?.properties) return null
  const baseSet = new Set(baseFields)
  const dynamicProperties: Record<string, DynamicFieldSchema> = {}
  for (const [key, value] of Object.entries(schema.properties)) {
    if (!baseSet.has(key)) {
      dynamicProperties[key] = flattenNullableAnyOf(value)
    }
  }
  if (Object.keys(dynamicProperties).length === 0) return null
  const dynamicRequired = Array.isArray(schema.required)
    ? schema.required.filter((key) => !baseSet.has(key))
    : []
  return {
    properties: dynamicProperties,
    ...(dynamicRequired.length > 0 ? { required: dynamicRequired } : {}),
  }
}

export const getTeamSchema = (signal?: AbortSignal) =>
  getDynamicSchema('TeamRequest', TEAM_BASE_FIELDS, signal)

// Admin - Teams
export const listTeams = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Team[]> => {
  const response = await apiClient.get<Team[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createTeam = (orgSlug: string, team: TeamCreate) =>
  apiClient.post<Team>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/`,
    team,
  )

export const updateTeam = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Team>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteTeam = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(slug)}`,
  )

export const getTeamMembers = async (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
): Promise<TeamMember[]> => {
  const response = await apiClient.get<TeamMember[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(slug)}/members`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const addTeamMember = (orgSlug: string, slug: string, email: string) =>
  apiClient.post<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(slug)}/members`,
    { email },
  )

export const removeTeamMember = (
  orgSlug: string,
  slug: string,
  email: string,
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(slug)}/members/${encodeURIComponent(email)}`,
  )

// Uploads (each belongs to one organization)
/** The value that names an upload, e.g. in an `icon`, without the API base. */
export const uploadPath = (orgSlug: string, id: string): string =>
  `/organizations/${encodeURIComponent(orgSlug)}/uploads/${encodeURIComponent(id)}`

export const uploadFile = (orgSlug: string, file: File): Promise<Upload> => {
  const formData = new FormData()
  formData.append('file', file)
  return apiClient.postFormData<Upload>(
    `/organizations/${encodeURIComponent(orgSlug)}/uploads/`,
    formData,
  )
}

export const getUploadUrl = (orgSlug: string, id: string): string =>
  apiUrl(uploadPath(orgSlug, id))

export const getUploadThumbnailUrl = (orgSlug: string, id: string): string =>
  apiUrl(`${uploadPath(orgSlug, id)}/thumbnail`)

export const deleteUpload = ({
  id,
  orgSlug,
}: {
  id: string
  orgSlug: string
}) => apiClient.delete<void>(uploadPath(orgSlug, id))

// API Keys (routes use the authenticated user, no user prefix)
export const listApiKeys = async (signal?: AbortSignal): Promise<ApiKey[]> => {
  const response = await apiClient.get<ApiKey[]>('/api-keys', undefined, signal)
  return Array.isArray(response) ? response : []
}

export const createApiKey = (name?: string) =>
  apiClient.post<ApiKeyCreated>('/api-keys', { name: name || 'default' })

export const deleteApiKey = (keyId: string) =>
  apiClient.delete<void>(`/api-keys/${encodeURIComponent(keyId)}`)

// Service Accounts that the organization owns
const serviceAccountsPath = (orgSlug: string, slug?: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/service-accounts` +
  (slug === undefined ? '' : `/${encodeURIComponent(slug)}`)

export const listServiceAccounts = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<ServiceAccount[]>(
    serviceAccountsPath(orgSlug),
    undefined,
    signal,
  )

export const getServiceAccount = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ServiceAccount>(
    serviceAccountsPath(orgSlug, slug),
    undefined,
    signal,
  )

export const createServiceAccount = (
  orgSlug: string,
  data: ServiceAccountCreate,
) => apiClient.post<ServiceAccount>(serviceAccountsPath(orgSlug), data)

export const updateServiceAccount = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<ServiceAccount>(
    serviceAccountsPath(orgSlug, slug),
    operations,
  )

export const deleteServiceAccount = (orgSlug: string, slug: string) =>
  apiClient.delete(serviceAccountsPath(orgSlug, slug))

export const updateServiceAccountRole = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) => apiClient.patch(`${serviceAccountsPath(orgSlug, slug)}/role`, operations)

// Service Account Client Credentials
export const listClientCredentials = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ClientCredential[]>(
    `${serviceAccountsPath(orgSlug, slug)}/client-credentials`,
    undefined,
    signal,
  )

export const createClientCredential = (
  orgSlug: string,
  slug: string,
  data: ClientCredentialCreate,
) =>
  apiClient.post<ClientCredentialCreated>(
    `${serviceAccountsPath(orgSlug, slug)}/client-credentials`,
    data,
  )

export const revokeClientCredential = (
  orgSlug: string,
  slug: string,
  clientId: string,
) =>
  apiClient.delete(
    `${serviceAccountsPath(orgSlug, slug)}/client-credentials/${encodeURIComponent(clientId)}`,
  )

export const rotateClientCredential = (
  orgSlug: string,
  slug: string,
  clientId: string,
) =>
  apiClient.post<ClientCredentialCreated>(
    `${serviceAccountsPath(orgSlug, slug)}/client-credentials/${encodeURIComponent(clientId)}/rotate`,
  )

// Service Account API Keys
export const listServiceAccountApiKeys = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ApiKey[]>(
    `${serviceAccountsPath(orgSlug, slug)}/api-keys`,
    undefined,
    signal,
  )

export const createServiceAccountApiKey = (
  orgSlug: string,
  slug: string,
  data: {
    description?: string
    expires_in_days?: number
    name: string
    scopes?: string[]
  },
) =>
  apiClient.post<ApiKeyCreated>(
    `${serviceAccountsPath(orgSlug, slug)}/api-keys`,
    data,
  )

export const revokeServiceAccountApiKey = (
  orgSlug: string,
  slug: string,
  keyId: string,
) =>
  apiClient.delete(
    `${serviceAccountsPath(orgSlug, slug)}/api-keys/${encodeURIComponent(keyId)}`,
  )

export const rotateServiceAccountApiKey = (
  orgSlug: string,
  slug: string,
  keyId: string,
) =>
  apiClient.post<ApiKeyCreated>(
    `${serviceAccountsPath(orgSlug, slug)}/api-keys/${encodeURIComponent(keyId)}/rotate`,
  )

// Admin - Webhooks
export const listWebhooks = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Webhook[]> => {
  const response = await apiClient.get<Webhook[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/webhooks/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createWebhook = (orgSlug: string, data: WebhookCreate) =>
  apiClient.post<Webhook>(
    `/organizations/${encodeURIComponent(orgSlug)}/webhooks/`,
    data,
  )

export const updateWebhook = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Webhook>(
    `/organizations/${encodeURIComponent(orgSlug)}/webhooks/${encodeURIComponent(slug)}`,
    operations,
  )

export const deleteWebhook = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/webhooks/${encodeURIComponent(slug)}`,
  )

// Admin - MCP Servers (the Assistant servers of an organization)
const mcpServersPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/mcp-servers`

export const listMcpServers = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<MCPServer[]> => {
  const response = await apiClient.get<MCPServer[]>(
    `${mcpServersPath(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createMcpServer = (orgSlug: string, data: MCPServerCreate) =>
  apiClient.post<MCPServer>(`${mcpServersPath(orgSlug)}/`, data)

// The MCP update endpoint takes a partial object (exclude_unset semantics),
// not RFC-6902 json-patch — send only the changed fields.
export const updateMcpServer = (
  orgSlug: string,
  id: string,
  data: MCPServerUpdate,
) =>
  apiClient.patch<MCPServer>(
    `${mcpServersPath(orgSlug)}/${encodeURIComponent(id)}`,
    data,
  )

export const deleteMcpServer = (orgSlug: string, id: string) =>
  apiClient.delete<void>(`${mcpServersPath(orgSlug)}/${encodeURIComponent(id)}`)

// Test a saved server using its stored configuration and secrets; the
// result is persisted onto the server (status, last_tested_at, …).
export const testMcpServer = (orgSlug: string, id: string) =>
  apiClient.post<MCPServerTestResult>(
    `${mcpServersPath(orgSlug)}/${encodeURIComponent(id)}/test`,
  )

// Test an unsaved configuration (create form); secrets are sent as
// plaintext and nothing is persisted.
export const testMcpServerConfig = (
  orgSlug: string,
  data: MCPServerTestConfig,
) =>
  apiClient.post<MCPServerTestResult>(`${mcpServersPath(orgSlug)}/test`, data)

// Admin - AI providers and models (org-scoped LLM catalog)

// The driver catalog is static and defined in code, so it is neither
// org-scoped nor mutable.
export const listAIProviderDrivers = async (
  signal?: AbortSignal,
): Promise<AIProviderDriver[]> => {
  const response = await apiClient.get<AIProviderDriver[]>(
    '/ai-provider-drivers',
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

const aiProvidersPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/ai-providers`

const aiProviderPath = (orgSlug: string, id: string) =>
  `${aiProvidersPath(orgSlug)}/${encodeURIComponent(id)}`

const aiModelsPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/ai-models`

export const listAIProviders = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<AIProvider[]> => {
  const response = await apiClient.get<AIProvider[]>(
    `${aiProvidersPath(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createAIProvider = (orgSlug: string, provider: AIProviderCreate) =>
  apiClient.post<AIProvider>(`${aiProvidersPath(orgSlug)}/`, provider)

export const updateAIProvider = (
  orgSlug: string,
  id: string,
  operations: PatchOperation[],
) => apiClient.patch<AIProvider>(aiProviderPath(orgSlug, id), operations)

export const deleteAIProvider = (orgSlug: string, id: string) =>
  apiClient.delete<void>(aiProviderPath(orgSlug, id))

// The key is write-only: responses only ever carry `has_credentials`,
// `credential_hint` and `credential_updated_at`.
export const setAIProviderCredentials = (
  orgSlug: string,
  id: string,
  apiKey: string,
) =>
  apiClient.put<AIProvider>(`${aiProviderPath(orgSlug, id)}/credentials`, {
    api_key: apiKey,
  })

// Unlike the other deletes this one answers 200 with the updated
// provider, so `has_credentials` comes back already flipped to false.
export const deleteAIProviderCredentials = (orgSlug: string, id: string) =>
  apiClient.delete<AIProvider>(`${aiProviderPath(orgSlug, id)}/credentials`)

export const setAIProviderWorkloadIdentity = (
  orgSlug: string,
  id: string,
  body: { target: Record<string, unknown> },
) =>
  apiClient.put<AIProvider>(
    `${aiProviderPath(orgSlug, id)}/workload-identity`,
    body,
  )

export const deleteAIProviderWorkloadIdentity = (orgSlug: string, id: string) =>
  apiClient.delete<AIProvider>(
    `${aiProviderPath(orgSlug, id)}/workload-identity`,
  )

export const listAIModels = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<AIModel[]> => {
  const response = await apiClient.get<AIModel[]>(
    `${aiModelsPath(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createAIModel = (orgSlug: string, model: AIModelCreate) =>
  apiClient.post<AIModel>(`${aiModelsPath(orgSlug)}/`, model)

export const updateAIModel = (
  orgSlug: string,
  id: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<AIModel>(
    `${aiModelsPath(orgSlug)}/${encodeURIComponent(id)}`,
    operations,
  )

export const deleteAIModel = (orgSlug: string, id: string) =>
  apiClient.delete<void>(`${aiModelsPath(orgSlug)}/${encodeURIComponent(id)}`)

// The default model of an organization, or of a team when `teamSlug`
// is set. A `null` slug clears it.
const defaultAIModelPath = (orgSlug: string, teamSlug?: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}` +
  (teamSlug ? `/teams/${encodeURIComponent(teamSlug)}` : '') +
  '/default-ai-model'

export const getDefaultAIModel = (
  orgSlug: string,
  teamSlug?: string,
  signal?: AbortSignal,
) =>
  apiClient.get<DefaultAIModel>(
    defaultAIModelPath(orgSlug, teamSlug),
    undefined,
    signal,
  )

export const setDefaultAIModel = (
  orgSlug: string,
  slug: null | string,
  teamSlug?: string,
) =>
  apiClient.put<DefaultAIModel>(defaultAIModelPath(orgSlug, teamSlug), {
    slug,
  })

// The key of a team is the prefix of its ticket ids (ADR 0041). `null`
// gives the key back.
const teamKeyPath = (orgSlug: string, teamSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(teamSlug)}/key`

export const getTeamKey = (
  orgSlug: string,
  teamSlug: string,
  signal?: AbortSignal,
) => apiClient.get<TeamKey>(teamKeyPath(orgSlug, teamSlug), undefined, signal)

export const setTeamKey = (
  orgSlug: string,
  teamSlug: string,
  key: null | string,
) => apiClient.put<TeamKey>(teamKeyPath(orgSlug, teamSlug), { key })

// The review limit of a team (PRD G7). `null`: no limit.
const teamReviewLimitPath = (orgSlug: string, teamSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/teams/${encodeURIComponent(teamSlug)}/review-limit`

export const getTeamReviewLimit = (
  orgSlug: string,
  teamSlug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TeamReviewQueue>(
    teamReviewLimitPath(orgSlug, teamSlug),
    undefined,
    signal,
  )

export const setTeamReviewLimit = (
  orgSlug: string,
  teamSlug: string,
  review_limit: null | number,
) =>
  apiClient.put<TeamReviewQueue>(teamReviewLimitPath(orgSlug, teamSlug), {
    review_limit,
  })

// Prompt CMS. A prompt is addressed by `namespace/slug`; versions are
// immutable, and labels are movable pointers to one version.
// With an organization, the routes under
// /organizations/{org}/prompts: a read gets the prompt the organization
// uses (its override, else the default), and a write changes only the
// organization's own prompt (ADR 0035). Without, /prompts.
const promptsBase = (orgSlug?: null | string) =>
  orgSlug ? `/organizations/${encodeURIComponent(orgSlug)}/prompts` : '/prompts'

const promptPath = (namespace: string, slug: string, orgSlug?: null | string) =>
  `${promptsBase(orgSlug)}/${encodeURIComponent(namespace)}/${encodeURIComponent(slug)}`

export const listPrompts = async (
  signal?: AbortSignal,
  orgSlug?: null | string,
): Promise<Prompt[]> => {
  const response = await apiClient.get<Prompt[]>(
    `${promptsBase(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getPrompt = (
  namespace: string,
  slug: string,
  signal?: AbortSignal,
  orgSlug?: null | string,
) =>
  apiClient.get<Prompt>(promptPath(namespace, slug, orgSlug), undefined, signal)

export const createPrompt = (prompt: PromptCreate, orgSlug?: null | string) =>
  apiClient.post<Prompt>(`${promptsBase(orgSlug)}/`, prompt)

// Copies the version of the default prompt's default label into the
// organization's override of it.
export const createPromptOverride = (
  orgSlug: string,
  namespace: string,
  slug: string,
) =>
  apiClient.post<Prompt>(`${promptPath(namespace, slug, orgSlug)}/override`, {})

export const deletePrompt = (
  namespace: string,
  slug: string,
  orgSlug?: null | string,
) => apiClient.delete<void>(promptPath(namespace, slug, orgSlug))

export const listPromptVersions = async (
  namespace: string,
  slug: string,
  signal?: AbortSignal,
  orgSlug?: null | string,
): Promise<PromptVersion[]> => {
  const response = await apiClient.get<PromptVersion[]>(
    `${promptPath(namespace, slug, orgSlug)}/versions`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

// Answers 201 with the new version, or 200 with the newest version
// when the content did not change.
export const createPromptVersion = (
  namespace: string,
  slug: string,
  version: PromptVersionCreate,
  orgSlug?: null | string,
) =>
  apiClient.post<PromptVersion>(
    `${promptPath(namespace, slug, orgSlug)}/versions`,
    version,
  )

export const setPromptLabel = (
  namespace: string,
  slug: string,
  label: string,
  version: number,
  orgSlug?: null | string,
) =>
  apiClient.put<Prompt>(
    `${promptPath(namespace, slug, orgSlug)}/labels/${encodeURIComponent(label)}`,
    { version },
  )

export const deletePromptLabel = (
  namespace: string,
  slug: string,
  label: string,
  orgSlug?: null | string,
) =>
  apiClient.delete<Prompt>(
    `${promptPath(namespace, slug, orgSlug)}/labels/${encodeURIComponent(label)}`,
  )

export const setPromptDefaultLabel = (
  namespace: string,
  slug: string,
  label: string,
  orgSlug?: null | string,
) =>
  apiClient.put<Prompt>(
    `${promptPath(namespace, slug, orgSlug)}/default-label`,
    { label },
  )

// Resolves `namespace/slug@label` (or `@n`) to one version. Answers
// 404 when the prompt, the version, or the label does not exist.
export const resolvePrompt = (
  orgSlug: string,
  ref: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PromptResolution>(
    `${promptsBase(orgSlug)}/resolve`,
    { ref },
    signal,
  )

// Runs a decision prompt (a saved version or an unsaved draft) against its
// TypeSafe model. Org-scoped because the project() provider reads org data.
export const runPrompt = (orgSlug: string, body: PromptRunRequest) =>
  apiClient.post<PromptRunResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/prompts/run`,
    body,
  )

// Discovery is a POST because it makes an outbound call with the
// provider's stored credentials; nothing is cached server-side.
export const discoverAIModels = (orgSlug: string, providerId: string) =>
  apiClient.post<AIDiscoveryResponse>(
    `${aiProviderPath(orgSlug, providerId)}/discover`,
  )

export const importAIModels = (
  orgSlug: string,
  providerId: string,
  body: AIModelImportRequest,
) =>
  apiClient.post<AIModelImportResult>(
    `${aiProviderPath(orgSlug, providerId)}/import-models`,
    body,
  )

// POST because the preview downloads the LiteLLM price file.
export const previewAIModelPrices = (orgSlug: string) =>
  apiClient.post<AIPriceSyncPreview>(
    `${aiModelsPath(orgSlug)}/price-sync/preview`,
  )

export const applyAIModelPrices = (
  orgSlug: string,
  body: AIPriceSyncApplyRequest,
) =>
  apiClient.post<AIPriceSyncApplyResult>(
    `${aiModelsPath(orgSlug)}/price-sync/apply`,
    body,
  )

// Admin - Auth Providers (global). Login providers are org-less
// Integrations backed by a login-capable identity plugin. Authentication
// happens before any organization context exists, so they are managed
// globally (not under /organizations/{org}/integrations) and at most one
// may be flagged used_as_login across the whole instance.
export const listLoginProviders = async (
  signal?: AbortSignal,
): Promise<Integration[]> => {
  const response = await apiClient.get<Integration[]>(
    '/login-providers/',
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createLoginProvider = (data: IntegrationCreate) =>
  apiClient.post<Integration>('/login-providers/', data)

// Promote/demote a login provider as the instance-wide SSO provider.
export const setLoginProviderUsedAsLogin = (
  slug: string,
  usedAsLogin: boolean,
) =>
  apiClient.put<Integration>(
    `/login-providers/${encodeURIComponent(slug)}/used-as-login`,
    { used_as_login: usedAsLogin },
  )

export const deleteLoginProvider = (slug: string) =>
  apiClient.delete<void>(`/login-providers/${encodeURIComponent(slug)}`)

export const getLocalAuthConfig = (signal?: AbortSignal) =>
  apiClient.get<LocalAuthConfig>('/admin/local-auth', undefined, signal)

export const updateLocalAuthConfig = (
  data: { enabled: boolean },
  signal?: AbortSignal,
) => apiClient.put<LocalAuthConfig>('/admin/local-auth', data, signal)

/**
 * Every document of a document list, page by page: the lists are short
 * enough to load whole, and a deep link or the index must find any of
 * them. Follows the `Link: rel="next"` cursor.
 */
async function listAllDocuments(
  url: string,
  params?: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<Document[]> {
  const documents: Document[] = []
  let cursor: string | undefined
  do {
    const { data, headers } =
      await apiClient.getWithHeaders<DocumentListResponse>(
        url,
        { ...params, cursor, limit: 500 },
        signal,
      )
    documents.push(...(data?.data ?? []))
    cursor = parseNextCursor(headers)
  } while (cursor)
  return documents
}

export const listProjectDocuments = (
  orgSlug: string,
  projectId: string,
  params?: { tag?: string },
  signal?: AbortSignal,
): Promise<Document[]> =>
  listAllDocuments(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/documents/`,
    params,
    signal,
  )

export const createProjectDocument = (
  orgSlug: string,
  projectId: string,
  data: DocumentCreate,
) =>
  apiClient.post<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/documents/`,
    data,
  )

export const patchProjectDocument = (
  orgSlug: string,
  projectId: string,
  documentId: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/documents/${encodeURIComponent(documentId)}`,
    operations,
  )

export const deleteProjectDocument = (
  orgSlug: string,
  projectId: string,
  documentId: string,
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/documents/${encodeURIComponent(documentId)}`,
  )

// Org-wide document index. Rows carry `attached_to` (project,
// project type, or user), `comment_count`, and the author's display
// name for the Documents index/feed.
export const listOrgDocuments = (
  orgSlug: string,
  params?: {
    include_agents?: boolean
    project_id?: string
    project_type?: string
    tag?: string
    user?: string
  },
  signal?: AbortSignal,
): Promise<Document[]> =>
  listAllDocuments(
    `/organizations/${encodeURIComponent(orgSlug)}/documents/`,
    params,
    signal,
  )

// Attachment-agnostic single-document operations — work regardless of
// whether the document hangs off a project, a project type, or a user.
export const patchOrgDocument = (
  orgSlug: string,
  documentId: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/documents/${encodeURIComponent(documentId)}`,
    operations,
  )

export const deleteOrgDocument = (orgSlug: string, documentId: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/documents/${encodeURIComponent(documentId)}`,
  )

// Thumbs-up likes. PUT/DELETE are idempotent and both return the
// document's current like state, so an optimistic toggle can reconcile
// against the response without a follow-up read.
const documentPath = (orgSlug: string, documentId: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/documents/${encodeURIComponent(documentId)}`

export const likeDocument = (orgSlug: string, documentId: string) =>
  apiClient.put<DocumentLikeState>(`${documentPath(orgSlug, documentId)}/like`)

export const unlikeDocument = (orgSlug: string, documentId: string) =>
  apiClient.delete<DocumentLikeState>(
    `${documentPath(orgSlug, documentId)}/like`,
  )

export const listDocumentLikers = async (
  orgSlug: string,
  documentId: string,
  signal?: AbortSignal,
): Promise<DocumentLiker[]> => {
  const response = await apiClient.get<DocumentLikerListResponse>(
    `${documentPath(orgSlug, documentId)}/likes`,
    undefined,
    signal,
  )
  return response?.data ?? []
}

// Read tracking. The server answers 202 and swallows storage failures,
// so callers never need to handle an error here — a lost heartbeat costs
// at most one interval of engaged time.
export const postDocumentReadEvents = (
  orgSlug: string,
  documentId: string,
  events: DocumentReadEvent[],
) =>
  apiClient.post<void>(`${documentPath(orgSlug, documentId)}/read-events`, {
    events,
  })

export const getDocumentAnalytics = (
  orgSlug: string,
  documentId: string,
  signal?: AbortSignal,
  trendDays?: number,
) =>
  apiClient.get<DocumentAnalytics>(
    `${documentPath(orgSlug, documentId)}/analytics`,
    trendDays ? { trend_days: trendDays } : undefined,
    signal,
  )

export const listDocumentReaders = async (
  orgSlug: string,
  documentId: string,
  signal?: AbortSignal,
): Promise<DocumentReader[]> => {
  const response = await apiClient.get<DocumentReaderListResponse>(
    `${documentPath(orgSlug, documentId)}/analytics/readers`,
    undefined,
    signal,
  )
  return response?.data ?? []
}

export const getOrgDocumentAnalytics = async (
  orgSlug: string,
  params: { limit?: number; mode?: string; stale_days?: number },
  signal?: AbortSignal,
): Promise<DocumentReadSummary[]> => {
  const response = await apiClient.get<DocumentReadSummaryResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/document-analytics`,
    params as Record<string, unknown>,
    signal,
  )
  return response?.data ?? []
}

// Document version history (attachment-agnostic). Full snapshots are
// recorded server-side on every content-affecting change; restore
// applies an old snapshot as a normal update (a new version).
const documentVersionsPath = (orgSlug: string, documentId: string) =>
  `${documentPath(orgSlug, documentId)}/versions`

export const listDocumentVersions = async (
  orgSlug: string,
  documentId: string,
  signal?: AbortSignal,
) => {
  const response = await apiClient.get<DocumentVersionListResponse>(
    documentVersionsPath(orgSlug, documentId),
    undefined,
    signal,
  )
  return response?.data ?? []
}

export const getDocumentVersion = (
  orgSlug: string,
  documentId: string,
  version: number,
  signal?: AbortSignal,
) =>
  apiClient.get<DocumentVersion>(
    `${documentVersionsPath(orgSlug, documentId)}/${version}`,
    undefined,
    signal,
  )

export const restoreDocumentVersion = (
  orgSlug: string,
  documentId: string,
  version: number,
) =>
  apiClient.post<Document>(
    `${documentVersionsPath(orgSlug, documentId)}/${version}/restore`,
    undefined,
  )

// Advisory "currently editing" presence markers. The PUT heartbeat
// registers/refreshes the caller and returns every active editor;
// markers expire server-side after `ttl_seconds` without a heartbeat.
const documentEditingPath = (orgSlug: string, documentId: string) =>
  `${documentPath(orgSlug, documentId)}/editing`

export const getDocumentEditors = (
  orgSlug: string,
  documentId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<DocumentEditorsResponse>(
    documentEditingPath(orgSlug, documentId),
    undefined,
    signal,
  )

export const heartbeatDocumentEditing = (orgSlug: string, documentId: string) =>
  apiClient.put<DocumentEditorsResponse>(
    documentEditingPath(orgSlug, documentId),
  )

export const clearDocumentEditing = (orgSlug: string, documentId: string) =>
  apiClient.delete<void>(documentEditingPath(orgSlug, documentId))

// Documents attached to a user (org member).
export const listUserDocuments = (
  orgSlug: string,
  email: string,
  signal?: AbortSignal,
): Promise<Document[]> =>
  listAllDocuments(
    `/organizations/${encodeURIComponent(orgSlug)}/users/${encodeURIComponent(email)}/documents/`,
    undefined,
    signal,
  )

export const createUserDocument = (
  orgSlug: string,
  email: string,
  data: DocumentCreate,
) =>
  apiClient.post<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/users/${encodeURIComponent(email)}/documents/`,
    data,
  )

// Documents attached to an agent.
export const listAgentDocuments = (
  orgSlug: string,
  agentSlug: string,
  signal?: AbortSignal,
): Promise<Document[]> =>
  listAllDocuments(
    `/organizations/${encodeURIComponent(orgSlug)}/agents/${encodeURIComponent(agentSlug)}/documents/`,
    undefined,
    signal,
  )

export const createAgentDocument = (
  orgSlug: string,
  agentSlug: string,
  data: DocumentCreate,
) =>
  apiClient.post<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/agents/${encodeURIComponent(agentSlug)}/documents/`,
    data,
  )

// Documents attached to an initiative.
export const listInitiativeDocuments = (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
): Promise<Document[]> =>
  listAllDocuments(
    `${initiativePath(orgSlug, key)}/documents/`,
    undefined,
    signal,
  )

export const createInitiativeDocument = (
  orgSlug: string,
  key: string,
  data: DocumentCreate,
) =>
  apiClient.post<Document>(`${initiativePath(orgSlug, key)}/documents/`, data)

/** Link a document of the org to an initiative (A18). */
export const linkInitiativeDocument = (
  orgSlug: string,
  key: string,
  documentId: string,
) =>
  apiClient.put<void>(
    `${initiativePath(orgSlug, key)}/documents/${encodeURIComponent(documentId)}`,
  )

/** Remove the link of a document to an initiative. The document stays. */
export const unlinkInitiativeDocument = (
  orgSlug: string,
  key: string,
  documentId: string,
) =>
  apiClient.delete<void>(
    `${initiativePath(orgSlug, key)}/documents/${encodeURIComponent(documentId)}`,
  )

// Documents attached to a project type.
export const createProjectTypeDocument = (
  orgSlug: string,
  typeSlug: string,
  data: DocumentCreate,
) =>
  apiClient.post<Document>(
    `/organizations/${encodeURIComponent(orgSlug)}/project-types/${encodeURIComponent(typeSlug)}/documents/`,
    data,
  )

// Project integrations (EXISTS_IN edges). One row per third-party
// service the project exists in; `createProjectService` also persists
// the optional dashboard URL into the project's links.
export const listProjectServices = async (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<ProjectServiceEdge[]> => {
  const response = await apiClient.get<ProjectServiceEdge[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/services/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createProjectService = (
  orgSlug: string,
  projectId: string,
  data: ProjectServiceEdgeCreate,
) =>
  apiClient.post<ProjectServiceEdge>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/services/`,
    data,
  )

export const updateProjectService = (
  orgSlug: string,
  projectId: string,
  serviceSlug: string,
  data: ProjectServiceEdgeCreate,
) =>
  apiClient.put<ProjectServiceEdge>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/services/${encodeURIComponent(serviceSlug)}`,
    data,
  )

export const deleteProjectService = (
  orgSlug: string,
  projectId: string,
  serviceSlug: string,
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/services/${encodeURIComponent(serviceSlug)}`,
  )

// Document comments. Hand-written like the document endpoints above; the
// comments API is not yet in the committed openapi snapshot. Base path:
// /organizations/{orgSlug}/projects/{projectId}/documents/{documentId}/comments
// for project documents, or the attachment-agnostic
// /organizations/{orgSlug}/documents/{documentId}/comments when
// `projectId` is null (user- and project-type-attached documents).
const documentCommentsPath = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
) =>
  projectId === null
    ? `/organizations/${encodeURIComponent(orgSlug)}/documents/${encodeURIComponent(documentId)}/comments`
    : `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/documents/${encodeURIComponent(documentId)}/comments`

export const listDocumentComments = async (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  signal?: AbortSignal,
): Promise<CommentThread[]> => {
  const response = await apiClient.get<{ data: CommentThread[] }>(
    documentCommentsPath(orgSlug, projectId, documentId),
    undefined,
    signal,
  )
  return response?.data ?? []
}

export const createCommentThread = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  body: CreateThreadBody,
) =>
  apiClient.post<CommentThread>(
    documentCommentsPath(orgSlug, projectId, documentId),
    body,
  )

export const addCommentReply = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  threadId: string,
  body: AddReplyBody,
) =>
  apiClient.post<Comment>(
    `${documentCommentsPath(orgSlug, projectId, documentId)}/${encodeURIComponent(threadId)}/comments`,
    body,
  )

export const resolveCommentThread = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  threadId: string,
  resolved: boolean,
) =>
  apiClient.patch<CommentThread>(
    `${documentCommentsPath(orgSlug, projectId, documentId)}/${encodeURIComponent(threadId)}`,
    [{ op: 'replace', path: '/resolved', value: resolved }],
  )

export const editComment = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  threadId: string,
  commentId: string,
  body: string,
  mentions: string[],
) =>
  apiClient.patch<Comment>(
    `${documentCommentsPath(orgSlug, projectId, documentId)}/${encodeURIComponent(threadId)}/comments/${encodeURIComponent(commentId)}`,
    [
      { op: 'replace', path: '/body', value: body },
      { op: 'replace', path: '/mentions', value: mentions },
    ],
  )

export const acknowledgeComment = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  threadId: string,
  commentId: string,
) =>
  apiClient.post<Comment>(
    `${documentCommentsPath(orgSlug, projectId, documentId)}/${encodeURIComponent(threadId)}/comments/${encodeURIComponent(commentId)}/acknowledge`,
    {},
  )

export const deleteComment = (
  orgSlug: string,
  projectId: null | string,
  documentId: string,
  threadId: string,
  commentId: string,
) =>
  apiClient.delete<void>(
    `${documentCommentsPath(orgSlug, projectId, documentId)}/${encodeURIComponent(threadId)}/comments/${encodeURIComponent(commentId)}`,
  )

// Tags (org-scoped)
export const listTags = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Tag[]> => {
  const response = await apiClient.get<Tag[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/tags/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

const createTag = (
  orgSlug: string,
  data: {
    color?: null | string
    description?: null | string
    name: string
    slug?: null | string
  },
) =>
  apiClient.post<Tag>(
    `/organizations/${encodeURIComponent(orgSlug)}/tags/`,
    data,
  )

/**
 * Create a tag. When the tag already exists (409), for example because
 * another user created it after this client loaded the tag list, return
 * the existing tag instead.
 */
export const createOrFindTag = async (
  orgSlug: string,
  data: Parameters<typeof createTag>[1],
): Promise<Tag> => {
  try {
    return await createTag(orgSlug, data)
  } catch (error) {
    if (!(error instanceof ApiError) || error.status !== 409) throw error
    // The API returns 409 only for a duplicate slug, so match the slug.
    const slug = data.slug ?? slugify(data.name)
    const existing = (await listTags(orgSlug)).find((t) => t.slug === slug)
    if (!existing) throw error
    return existing
  }
}

export const patchTag = (
  orgSlug: string,
  tagSlug: string,
  operations: PatchOperation[],
) =>
  apiClient.patch<Tag>(
    `/organizations/${encodeURIComponent(orgSlug)}/tags/${encodeURIComponent(tagSlug)}`,
    operations,
  )

export const deleteTag = (orgSlug: string, tagSlug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/tags/${encodeURIComponent(tagSlug)}`,
  )

/** Move every use of `tagSlug` to `target`, then delete `tagSlug`. */
export const mergeTag = (orgSlug: string, tagSlug: string, target: string) =>
  apiClient.post<Tag>(
    `/organizations/${encodeURIComponent(orgSlug)}/tags/${encodeURIComponent(tagSlug)}/merge`,
    { target },
  )

// Releases
export const listCurrentReleases = async (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<CurrentReleaseEnvironment[]> => {
  const response = await apiClient.get<CurrentReleaseEnvironment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/releases/current`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const listProjectReleases = async (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<Release[]> => {
  const response = await apiClient.get<Release[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/releases/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const listReleaseDependencies = (
  orgSlug: string,
  projectId: string,
  releaseId: string,
  signal?: AbortSignal,
): Promise<ReleaseDependenciesResponse> =>
  apiClient.get<ReleaseDependenciesResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/releases/${encodeURIComponent(releaseId)}/dependencies`,
    undefined,
    signal,
  )

// Deployments
const deploymentsBase = (orgSlug: string, projectId: string): string =>
  `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/deployments`

// Synced commit history from ClickHouse (newest first) — the Deployments
// tab reads this instead of the live source host so it reflects imbi's
// own data; the commit/tag sync keeps it fresh.
export const listRecentCommits = async (
  orgSlug: string,
  projectId: string,
  params: { limit?: number; ref?: string } = {},
  signal?: AbortSignal,
): Promise<RecentCommit[]> => {
  const search = new URLSearchParams()
  if (params.limit != null) search.set('limit', String(params.limit))
  if (params.ref) search.set('ref', params.ref)
  const query = search.toString()
  const response = await apiClient.get<RecentCommit[]>(
    `${deploymentsBase(orgSlug, projectId)}/recent-commits${query ? `?${query}` : ''}`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const compareDeploymentRefs = (
  orgSlug: string,
  projectId: string,
  base: string,
  head: string,
  source?: string,
  signal?: AbortSignal,
): Promise<DeploymentCompareResult> => {
  const search = new URLSearchParams({ base, head })
  if (source) search.set('source', source)
  return apiClient.get<DeploymentCompareResult>(
    `${deploymentsBase(orgSlug, projectId)}/compare?${search.toString()}`,
    undefined,
    signal,
  )
}

// Live CI check-runs status for one commit. Backs the promote / release
// forms' CI warning; the API answers `unknown` rather than erroring when
// check-runs can't be read, and `unknown` is also what doesn't gate a
// promote — so this never needs error handling at the call site.
export const getCommitCheckStatus = (
  orgSlug: string,
  projectId: string,
  committish: string,
  source?: string,
  signal?: AbortSignal,
): Promise<CommitCheckStatus> => {
  const search = new URLSearchParams({ committish })
  if (source) search.set('source', source)
  return apiClient.get<CommitCheckStatus>(
    `${deploymentsBase(orgSlug, projectId)}/check-status?${search.toString()}`,
    undefined,
    signal,
  )
}

export const triggerDeployment = (
  orgSlug: string,
  projectId: string,
  body: DeploymentTriggerRequest,
  source?: string,
): Promise<DeploymentTriggerResponse> => {
  const search = source ? `?source=${encodeURIComponent(source)}` : ''
  return apiClient.post<DeploymentTriggerResponse>(
    `${deploymentsBase(orgSlug, projectId)}${search}`,
    body,
  )
}

export const promoteDeployment = (
  orgSlug: string,
  projectId: string,
  body: DeploymentPromoteRequest,
  source?: string,
): Promise<DeploymentTriggerResponse> => {
  const search = source ? `?source=${encodeURIComponent(source)}` : ''
  return apiClient.post<DeploymentTriggerResponse>(
    `${deploymentsBase(orgSlug, projectId)}${search}`,
    body,
  )
}

export const draftReleaseNotes = (
  orgSlug: string,
  projectId: string,
  body: DraftReleaseNotesRequest,
  source?: string,
): Promise<DraftReleaseNotesResponse> => {
  // The browser's zone, so a calendar version uses the user's date.
  const search = new URLSearchParams({
    tz: Intl.DateTimeFormat().resolvedOptions().timeZone,
  })
  if (source) search.set('source', source)
  return apiClient.post<DraftReleaseNotesResponse>(
    `${deploymentsBase(orgSlug, projectId)}/draft-release-notes?${search}`,
    body,
  )
}

/**
 * The tag formats a release or promote tag is validated against. With
 * `inherited`, the formats the project falls back to without its own
 * override.
 */
export const getTagFormats = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
  inherited = false,
): Promise<TagFormat[]> =>
  apiClient.get<TagFormat[]>(
    `${deploymentsBase(orgSlug, projectId)}/tag-formats`,
    inherited ? { inherited: true } : undefined,
    signal,
  )

export const getDeploymentRunStatus = (
  orgSlug: string,
  projectId: string,
  runId: string,
  source?: string,
  signal?: AbortSignal,
): Promise<DeploymentRun> => {
  const search = source ? `?source=${encodeURIComponent(source)}` : ''
  return apiClient.get<DeploymentRun>(
    `${deploymentsBase(orgSlug, projectId)}/runs/${encodeURIComponent(runId)}${search}`,
    undefined,
    signal,
  )
}

// Deployment resync

export interface DeploymentResyncEnqueueResponse {
  enqueued: boolean
}

export type DeploymentSyncState =
  | 'failed'
  | 'idle'
  | 'queued'
  | 'running'
  | 'success'

export interface DeploymentSyncStatus {
  error: null | string
  errors: null | number
  events_recorded: null | number
  last_synced_at: null | string
  observed: null | number
  releases_created: null | number
  releases_updated: null | number
  requested_by: null | string
  status: DeploymentSyncState
}

// Enqueue a deployment resync (background job). 202 + {enqueued} —
// false when debounced or queueing is unavailable. Poll
// getProjectDeploymentSyncStatus for the outcome.
export const resyncProjectDeployments = (
  orgSlug: string,
  projectId: string,
  opts: { limit?: number; source?: string } = {},
): Promise<DeploymentResyncEnqueueResponse> => {
  const params = new URLSearchParams()
  if (opts.source) params.set('source', opts.source)
  if (opts.limit != null) params.set('limit', String(opts.limit))
  const query = params.toString()
  const search = query ? `?${query}` : ''
  return apiClient.post<DeploymentResyncEnqueueResponse>(
    `${deploymentsBase(orgSlug, projectId)}/resync${search}`,
  )
}

export const getProjectDeploymentSyncStatus = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<DeploymentSyncStatus> =>
  apiClient.get<DeploymentSyncStatus>(
    `${deploymentsBase(orgSlug, projectId)}/sync-status`,
    undefined,
    signal,
  )

// Dispatch-driven promote

// `building` — the Release workflow is running; it creates the tag and
// the remote Release. `deploying` — the build was green and the
// Deployment Imbi created is rolling out. `build_failed` — the build
// failed or timed out, and the release is blocked. `deploy_failed` — the
// build was green but the rollout failed or timed out; the release is
// *not* blocked, so the same tag can be redeployed. `failed` — the build
// outcome is unknown, or Imbi could not finish the promote; the tag is
// still shippable.
export type PromoteState =
  | 'build_failed'
  | 'building'
  | 'deploy_failed'
  | 'deploying'
  | 'failed'
  | 'idle'
  | 'success'

export interface PromoteStatus {
  artifact_run_id: null | string
  artifact_run_url: null | string
  committish: null | string
  environment: null | string
  error: null | string
  from_environment: null | string
  requested_by: null | string
  status: PromoteState
  tag: null | string
  updated_at: null | string
}

/**
 * The last promote of the project, or with `tag`, the last promote of
 * that tag. A promote of another tag does not change the second.
 */
export const getPromoteStatus = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
  tag?: string,
): Promise<PromoteStatus> =>
  apiClient.get<PromoteStatus>(
    `${deploymentsBase(orgSlug, projectId)}/promote-status`,
    tag ? { tag } : undefined,
    signal,
  )

// Lifecycle push-sync

export interface LifecycleSyncError {
  detail: string
  project_id: string
}

export interface LifecycleSyncSummary {
  errors: LifecycleSyncError[]
  failed: number
  projects: number
  skipped: number
  synced: number
}

export const syncProjectLifecycle = (
  orgSlug: string,
  projectId: string,
): Promise<LifecycleSyncSummary> =>
  apiClient.post<LifecycleSyncSummary>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/lifecycle/sync`,
  )

// Identity Plugins (org-scoped)
export interface IdentityPluginRef {
  label: string
  // Integration id, or null for legacy integrations created before ids were
  // persisted. Matched by strict equality against a deployment binding's
  // `identity_plugin_id`; the slug-based fallback still resolves these.
  plugin_id: null | string
  plugin_slug: string
}

// Identity plugins the actor can authenticate against, one ref per configured
// integration that enables the `identity` capability. Derived from the org's
// integrations because the dedicated `/identity-plugins/` route was removed in
// the Plugin Architecture v3 rewrite; `plugin_id` maps to the integration id
// (matched against a deployment binding's `identity_plugin_id`) and
// `plugin_slug` to the plugin package slug (matched against `myIdentities`).
export const listIdentityPlugins = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<IdentityPluginRef[]> => {
  const integrations = await listIntegrations(orgSlug, signal)
  return integrations
    .filter((integration) => integration.capabilities?.identity?.enabled)
    .map((integration) => ({
      label: integration.name,
      plugin_id: integration.id ?? null,
      plugin_slug: integration.plugin,
    }))
}

export const listProjectPlugins = (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PluginAssignmentResponse[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/plugins/`,
    undefined,
    signal,
  )

// Project Configuration
export const listConfigurationKeys = (
  orgSlug: string,
  projectId: string,
  params?: { environment?: string; source?: string },
  signal?: AbortSignal,
) =>
  apiClient.get<ConfigKeyResponse[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/`,
    params,
    signal,
  )

export const getConfigurationPrefix = (
  orgSlug: string,
  projectId: string,
  params?: { source?: string },
  signal?: AbortSignal,
) =>
  apiClient.get<ConfigPrefixResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/prefix`,
    params,
    signal,
  )

export const fetchConfigurationValues = (
  orgSlug: string,
  projectId: string,
  keys: string[],
  params?: { environment?: string; source?: string },
) =>
  apiClient.post<ConfigKeyValueResponse[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/values:fetch${params ? `?${configParams(params)}` : ''}`,
    { keys },
  )

export const setConfigurationValue = (
  orgSlug: string,
  projectId: string,
  key: string,
  data: { data_type: string; secret: boolean; value: unknown },
  params?: { environment?: string; source?: string },
) =>
  apiClient.put<ConfigKeyResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/${encodeURIComponent(key)}${params ? `?${configParams(params)}` : ''}`,
    data,
  )

export const deleteConfigurationKey = (
  orgSlug: string,
  projectId: string,
  key: string,
  params?: { environment?: string; source?: string },
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/${encodeURIComponent(key)}${params ? `?${configParams(params)}` : ''}`,
  )

export const fetchConfigurationHistory = (
  orgSlug: string,
  projectId: string,
  key: string,
  params: { environment: string; source?: string },
) =>
  apiClient.post<ConfigVersionResponse[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/history:fetch?${configParams(params)}`,
    { key },
  )

export const restoreConfigurationVersion = (
  orgSlug: string,
  projectId: string,
  key: string,
  version: string,
  params: { environment: string; source?: string },
) =>
  apiClient.post<ConfigKeyResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/configuration/versions:restore?${configParams(params)}`,
    { key, version },
  )

const configParams = (params: { environment?: string; source?: string }) =>
  new URLSearchParams(
    Object.entries(params).filter(([, v]) => v != null) as [string, string][],
  ).toString()

// Project Logs
export type LogHistogramParams = Omit<
  LogSearchParams,
  'cursor' | 'level' | 'limit'
> & { bucket_count?: number }

export interface LogSearchParams {
  cursor?: string
  end_time?: string
  environment?: string | string[]
  filter?: string[]
  level?: string[]
  limit?: number
  /** Native query of the source, sent as `q`. */
  query?: string
  source?: string
  start_time?: string
}

// fallow-ignore-next-line complexity
const logsQuery = (params?: LogSearchParams & { bucket_count?: number }) => {
  const query: Record<string, string | string[]> = {}
  if (params) {
    if (params.source) query.source = params.source
    if (params.environment) query.environment = params.environment
    if (params.start_time) query.start_time = params.start_time
    if (params.end_time) query.end_time = params.end_time
    if (params.cursor) query.cursor = params.cursor
    if (params.limit != null) query.limit = String(params.limit)
    if (params.bucket_count != null)
      query.bucket_count = String(params.bucket_count)
    if (params.filter?.length) query.filter = params.filter
    if (params.level?.length) query.level = params.level
    if (params.query) query.q = params.query
  }
  return query
}

export const getProjectLogsHistogram = (
  orgSlug: string,
  projectId: string,
  params?: LogHistogramParams,
  signal?: AbortSignal,
) =>
  apiClient.get<LogHistogramBucket[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/logs/histogram`,
    logsQuery(params),
    signal,
  )

export const searchProjectLogs = (
  orgSlug: string,
  projectId: string,
  params?: LogSearchParams,
  signal?: AbortSignal,
) =>
  apiClient.get<LogResultResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/logs/`,
    logsQuery(params),
    signal,
  )

// Organization Logs (ad-hoc search with no project)
export const listOrgLogSources = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<LogSourceResponse[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/logs/sources`,
    undefined,
    signal,
  )

export const getOrgLogsHistogram = (
  orgSlug: string,
  params?: LogHistogramParams,
  signal?: AbortSignal,
) =>
  apiClient.get<LogHistogramBucket[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/logs/histogram`,
    logsQuery(params),
    signal,
  )

export const searchOrgLogs = (
  orgSlug: string,
  params?: LogSearchParams,
  signal?: AbortSignal,
) =>
  apiClient.get<LogResultResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/logs/`,
    logsQuery(params),
    signal,
  )

export interface IncidentSearchParams {
  cursor?: string
  end_time?: string
  limit?: number
  source?: string
  start_time?: string
  status?: string[]
}

export const searchProjectIncidents = (
  orgSlug: string,
  projectId: string,
  params?: IncidentSearchParams,
  signal?: AbortSignal,
) => {
  const query: Record<string, string | string[]> = {}
  if (params) {
    if (params.source) query.source = params.source
    if (params.start_time) query.start_time = params.start_time
    if (params.end_time) query.end_time = params.end_time
    if (params.cursor) query.cursor = params.cursor
    if (params.limit != null) query.limit = String(params.limit)
    if (params.status?.length) query.status = params.status
  }
  return apiClient.get<IncidentResult>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/incidents/`,
    query,
    signal,
  )
}

export interface ScoreRollupRow {
  avg_score: number
  dimension: 'organization' | 'project_type' | 'team'
  key: string
  last_updated: null | string
  latest_score: number
}

export const getScoreRollup = (
  org: string,
  dimension: 'organization' | 'project_type' | 'team' = 'team',
  signal?: AbortSignal,
) =>
  apiClient.get<ScoreRollupRow[]>(
    `/organizations/${encodeURIComponent(org)}/scores/rollup`,
    { dimension },
    signal,
  )

export interface GlobalScoreEvent {
  change_reason: null | string
  previous_score: null | number
  project_id: string
  project_name: string
  score: number
  team_key: string
  timestamp: string
}

export interface MonthlyImprovementRow {
  current_avg_score: null | number
  dimension: string
  improvement: null | number
  key: string
  previous_avg_score: null | number
  project_count: number
}

export interface TeamScoreHistoryPoint {
  score: number
  timestamp: string
}

export interface TeamScoreSeries {
  key: string
  points: TeamScoreHistoryPoint[]
}

interface ScoreHistoryByTeamResponse {
  granularity: 'day' | 'hour'
  teams: TeamScoreSeries[]
}

export const getScoreHistoryFeed = (
  params: {
    from?: string
    limit?: number
    org: string
    to?: string
  },
  signal?: AbortSignal,
) => {
  const { org, ...query } = params
  return apiClient.get<GlobalScoreEvent[]>(
    `/organizations/${encodeURIComponent(org)}/scores/history-feed`,
    query,
    signal,
  )
}

export const getScoreHistoryByTeam = (
  params: {
    from?: string
    granularity?: 'day' | 'hour'
    org: string
    to?: string
  },
  signal?: AbortSignal,
) => {
  const { org, ...query } = params
  return apiClient.get<ScoreHistoryByTeamResponse>(
    `/organizations/${encodeURIComponent(org)}/scores/history-by-team`,
    query,
    signal,
  )
}

export const getMonthlyImprovement = (
  params: {
    dimension?: 'organization' | 'project_type' | 'team'
    month: number
    org: string
    year: number
  },
  signal?: AbortSignal,
) =>
  apiClient.get<MonthlyImprovementRow[]>(
    `/organizations/${encodeURIComponent(params.org)}/scores/monthly-improvement`,
    {
      dimension: params.dimension ?? 'team',
      month: params.month,
      year: params.year,
    },
    signal,
  )

// Identity connections (per-user)
export const getMyIdentities = (signal?: AbortSignal) =>
  apiClient.get<IdentityConnectionResponse[]>(
    '/me/identities',
    undefined,
    signal,
  )

export const startMyIdentity = (
  pluginId: string,
  body: IdentityConnectionStartRequest = {},
) =>
  apiClient.post<IdentityConnectionStartResponse>(
    `/me/identities/${encodeURIComponent(pluginId)}/start`,
    body,
  )

export const pollMyIdentity = (pluginId: string, state: string) =>
  apiClient.post<IdentityConnectionPollResponse>(
    `/me/identities/${encodeURIComponent(pluginId)}/poll`,
    { state },
  )

export const refreshMyIdentity = (pluginId: string) =>
  apiClient.post<{ status: string }>(
    `/me/identities/${encodeURIComponent(pluginId)}/refresh`,
    {},
  )

export const disconnectMyIdentity = (pluginId: string) =>
  apiClient.delete<void>(`/me/identities/${encodeURIComponent(pluginId)}`)

// ===========================================================================
// Plugin Architecture v3 — installed plugins, integrations, capabilities
// ===========================================================================

// Installed plugin packages (system admin). GET returns a flat list of
// manifests + package identity + system-wide enabled state.
export const listPluginPackages = async (
  signal?: AbortSignal,
): Promise<PluginPackage[]> => {
  const response = await apiClient.get<PluginPackage[]>(
    '/admin/plugins',
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getPluginPackage = (slug: string, signal?: AbortSignal) =>
  apiClient.get<PluginPackage>(
    `/admin/plugins/${encodeURIComponent(slug)}`,
    undefined,
    signal,
  )

// System-wide enable/disable kill switch for a plugin package.
export const setPluginPackageEnabled = (slug: string, enabled: boolean) =>
  apiClient.put<PluginPackage>(
    `/admin/plugins/${encodeURIComponent(slug)}/registration`,
    { enabled },
  )

// Integrations (org-scoped configured plugin instances).
export const listIntegrations = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Integration[]> => {
  const response = await apiClient.get<Integration[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getIntegration = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Integration>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}`,
    undefined,
    signal,
  )

export const createIntegration = (orgSlug: string, data: IntegrationCreate) =>
  apiClient.post<Integration>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/`,
    data,
  )

// PATCH takes a partial IntegrationUpdate object (NOT a JSON-Patch array);
// `capabilities` and `options` are merged server-side.
export const updateIntegration = (
  orgSlug: string,
  slug: string,
  data: IntegrationUpdate,
) =>
  apiClient.patch<Integration>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}`,
    data,
  )

export const deleteIntegration = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}`,
  )

// Write-only credential patch: null/empty removes a field, absent preserved.
export const updateIntegrationCredentials = (
  orgSlug: string,
  slug: string,
  credentials: Record<string, null | string>,
) =>
  apiClient.put<{ credential_fields: string[] }>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}/credentials`,
    { credentials },
  )

// Per-capability project-type assignments. Zero assignments for an enabled,
// project-scoped capability means "all project types".
export const listCapabilityAssignments = async (
  orgSlug: string,
  slug: string,
  kind: CapabilityKind,
  signal?: AbortSignal,
): Promise<CapabilityAssignment[]> => {
  const response = await apiClient.get<CapabilityAssignment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}/capabilities/${encodeURIComponent(kind)}/assignments`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const replaceCapabilityAssignments = (
  orgSlug: string,
  slug: string,
  kind: CapabilityKind,
  body: CapabilityAssignmentsUpdate,
) =>
  apiClient.put<CapabilityAssignment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(slug)}/capabilities/${encodeURIComponent(kind)}/assignments`,
    body,
  )

// Project-level integration assignments (per-capability USES override).
export const listProjectIntegrations = async (
  orgSlug: string,
  projectId: string,
  signal?: AbortSignal,
): Promise<ProjectIntegrationAssignment[]> => {
  const response = await apiClient.get<ProjectIntegrationAssignment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/integrations/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const replaceProjectIntegrations = (
  orgSlug: string,
  projectId: string,
  body: ProjectIntegrationsUpdate,
) =>
  apiClient.put<ProjectIntegrationAssignment[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/integrations/`,
    body,
  )

// ---------------------------------------------------------------------------
// Generic plugin entities + edges (declared by the plugin manifest's
// vertex_labels / edge_labels; the host serves CRUD without per-plugin code).
// ---------------------------------------------------------------------------

const pluginEntitiesPath = (slug: string, label: string) =>
  `/admin/plugins/${encodeURIComponent(slug)}/entities/${encodeURIComponent(label)}`

export const listPluginEntities = (
  slug: string,
  label: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PluginEntity[]>(
    pluginEntitiesPath(slug, label),
    undefined,
    signal,
  )

export const createPluginEntity = (
  slug: string,
  label: string,
  body: PluginEntityCreate,
) => apiClient.post<PluginEntity>(pluginEntitiesPath(slug, label), body)

const environmentEdgesPath = (
  orgSlug: string,
  envSlug: string,
  relType: string,
) =>
  `/organizations/${encodeURIComponent(orgSlug)}/environments/${encodeURIComponent(envSlug)}/edges/${encodeURIComponent(relType)}`

export const listEnvironmentEdges = (
  orgSlug: string,
  envSlug: string,
  relType: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PluginEdge[]>(
    environmentEdgesPath(orgSlug, envSlug, relType),
    undefined,
    signal,
  )

export const setEnvironmentEdge = (
  orgSlug: string,
  envSlug: string,
  relType: string,
  body: PluginEdgePut,
) =>
  apiClient.put<PluginEdge>(
    environmentEdgesPath(orgSlug, envSlug, relType),
    body,
  )

export const deleteEnvironmentEdge = (
  orgSlug: string,
  envSlug: string,
  relType: string,
) => apiClient.delete<void>(environmentEdgesPath(orgSlug, envSlug, relType))

export interface SearchResult {
  attribute: string
  chunk_text: string
  distance: number
  name?: null | string
  node_id: string
  node_label: string
  project_id?: null | string
  slug?: null | string
}

export const searchOrganization = (
  orgSlug: string,
  q: string,
  params?: {
    limit?: number
    node_label?: string
    threshold?: number
  },
  signal?: AbortSignal,
) =>
  apiClient.get<SearchResult[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/search`,
    { limit: 20, threshold: 0.75, ...params, q },
    signal,
  )

export const getProjectPullRequests = (
  orgSlug: string,
  projectId: string,
  params?: {
    author?: string
    limit?: number
    offset?: number
    state?: 'closed' | 'open'
  },
  signal?: AbortSignal,
) =>
  apiClient.get<PullRequestListResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/pull-requests/`,
    params,
    signal,
  )

export const getOrgPullRequests = (
  orgSlug: string,
  params?: {
    author?: string
    limit?: number
    offset?: number
    state?: 'closed' | 'open'
  },
  signal?: AbortSignal,
) =>
  apiClient.get<PullRequestListResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/pull-requests/`,
    params,
    signal,
  )

export const getOrgPendingDeployPullRequests = (
  orgSlug: string,
  params?: {
    author?: string
    bots?: boolean
    days?: number
    include_stale?: boolean
    limit?: number
    offset?: number
  },
  signal?: AbortSignal,
) =>
  apiClient.get<PendingDeployResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/pull-requests/pending-deploy`,
    params,
    signal,
  )

export interface PRActivityResponse {
  members: number
  rows: PRActivityRow[]
  since: string
}

export interface PRActivityRow {
  avatar_url: null | string
  closed: number
  created: number
  display_name: null | string
  email: null | string
  login: string
  merged: number
  open: number
}

export const getPRActivity = (
  orgSlug: string,
  since: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PRActivityResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/pull-requests/activity`,
    { since },
    signal,
  )

// ---------------------------------------------------------------------
// Package governance (SBoM components)
//
// Paths address a package by its nanoid, never its purl — purls carry
// `:`, `/` and `@`. `searchComponents` is the purl-to-id resolution step.
// ---------------------------------------------------------------------

export const searchComponents = (
  orgSlug: string,
  params?: { ecosystem?: string; limit?: number; q?: string },
  signal?: AbortSignal,
) =>
  apiClient.get<ComponentSearchResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/components/`,
    params,
    signal,
  )

export const getComponentUsage = (
  orgSlug: string,
  componentId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ComponentUsage>(
    `/organizations/${encodeURIComponent(orgSlug)}/components/${encodeURIComponent(componentId)}/usage`,
    undefined,
    signal,
  )

export const setComponentStatus = (
  orgSlug: string,
  componentId: string,
  status: ComponentStatus,
) =>
  apiClient.put<ComponentStatusResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/components/${encodeURIComponent(componentId)}/status`,
    { status },
  )

export const clearComponentStatus = (orgSlug: string, componentId: string) =>
  apiClient.delete<ComponentStatusResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/components/${encodeURIComponent(componentId)}/status`,
  )

export const setComponentReleaseStatus = (
  orgSlug: string,
  componentReleaseId: string,
  status: ComponentStatus,
) =>
  apiClient.put<ComponentStatusResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/status`,
    { status },
  )

export const clearComponentReleaseStatus = (
  orgSlug: string,
  componentReleaseId: string,
) =>
  apiClient.delete<ComponentStatusResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/status`,
  )

export const listComponentNotes = (
  orgSlug: string,
  componentReleaseId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ComponentNote[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/notes`,
    undefined,
    signal,
  )

export const createComponentNote = (
  orgSlug: string,
  componentReleaseId: string,
  body: string,
) =>
  apiClient.post<ComponentNote>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/notes`,
    { body },
  )

export const upsertComponentAdvisory = (
  orgSlug: string,
  componentReleaseId: string,
  cveId: string,
  payload: { title?: null | string; url?: null | string },
) =>
  apiClient.put<Advisory>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/advisories/${encodeURIComponent(cveId)}`,
    payload,
  )

export const deleteComponentAdvisory = (
  orgSlug: string,
  componentReleaseId: string,
  cveId: string,
) =>
  apiClient.delete<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/component-releases/${encodeURIComponent(componentReleaseId)}/advisories/${encodeURIComponent(cveId)}`,
  )

export const getProblemPackages = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<ProblemPackagesResponse>(
    `/organizations/${encodeURIComponent(orgSlug)}/reports/problem-packages`,
    undefined,
    signal,
  )

// Agents (org-scoped). Each configuration change writes an immutable
// agent version; a change to `enabled` only does not.
const agentsPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/agents`

const agentPath = (orgSlug: string, slug: string) =>
  `${agentsPath(orgSlug)}/${encodeURIComponent(slug)}`

export const listAgents = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<Agent[]> => {
  const response = await apiClient.get<Agent[]>(
    `${agentsPath(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** The agents that list the agent (by id or slug) as a subagent. */
export const listAgentDelegators = async (
  orgSlug: string,
  agent: string,
  signal?: AbortSignal,
): Promise<Agent[]> => {
  const response = await apiClient.get<Agent[]>(
    `${agentsPath(orgSlug)}/`,
    { subagent: agent },
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createAgent = (orgSlug: string, agent: AgentCreate) =>
  apiClient.post<Agent>(`${agentsPath(orgSlug)}/`, agent)

export const updateAgent = (
  orgSlug: string,
  slug: string,
  agent: AgentUpdate,
) => apiClient.put<Agent>(agentPath(orgSlug, slug), agent)

export const patchAgent = (
  orgSlug: string,
  slug: string,
  operations: PatchOperation[],
) => apiClient.patch<Agent>(agentPath(orgSlug, slug), operations)

export const deleteAgent = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(agentPath(orgSlug, slug))

// Per-user agent stars. Both calls are idempotent and return 204.
export const starAgent = (orgSlug: string, slug: string) =>
  apiClient.put<void>(`${agentPath(orgSlug, slug)}/star`)

export const unstarAgent = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(`${agentPath(orgSlug, slug)}/star`)

/** `start` and `end` are local days (YYYY-MM-DD); both are in the range. */
export interface AgentUsageParams {
  agent_id?: string
  end?: string
  start?: string
}

export const getAgentUsage = (
  orgSlug: string,
  params: AgentUsageParams,
  signal?: AbortSignal,
) =>
  apiClient.get<AgentUsage>(
    `/organizations/${encodeURIComponent(orgSlug)}/agent-usage/`,
    // The browser's zone, so the days are the user's days.
    { ...params, tz: Intl.DateTimeFormat().resolvedOptions().timeZone },
    signal,
  )

// The agent platform configuration of the organization (ADR 0022).
const agentPlatformPath = (orgSlug: string, kind: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/${kind}`

export const getAgentPlatformConfig = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<AgentPlatformConfigResponse>(
    `${agentPlatformPath(orgSlug, 'agent-platform-config')}/`,
    undefined,
    signal,
  )

export const putAgentPlatformConfig = (
  orgSlug: string,
  config: AgentPlatformConfig,
) =>
  apiClient.put<AgentPlatformConfigResponse>(
    `${agentPlatformPath(orgSlug, 'agent-platform-config')}/`,
    config,
  )

export const listAgentMarketplaces = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<AgentMarketplace[]> => {
  const response = await apiClient.get<AgentMarketplace[]>(
    `${agentPlatformPath(orgSlug, 'agent-marketplaces')}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const createAgentMarketplace = (
  orgSlug: string,
  body: { slug: string; url: string },
) =>
  apiClient.post<AgentMarketplace>(
    `${agentPlatformPath(orgSlug, 'agent-marketplaces')}/`,
    body,
  )

export const setAgentMarketplaceBinding = (
  orgSlug: string,
  slug: string,
  githubAppBinding: null | string,
) =>
  apiClient.patch<AgentMarketplace>(
    `${agentPlatformPath(orgSlug, 'agent-marketplaces')}/${encodeURIComponent(slug)}`,
    { github_app_binding: githubAppBinding },
  )

export const syncAgentMarketplace = (orgSlug: string, slug: string) =>
  apiClient.post<AgentMarketplace>(
    `${agentPlatformPath(orgSlug, 'agent-marketplaces')}/${encodeURIComponent(slug)}/sync`,
  )

export const deleteAgentMarketplace = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(
    `${agentPlatformPath(orgSlug, 'agent-marketplaces')}/${encodeURIComponent(slug)}`,
  )

// The runner pools that serve the organization, with their runners.
export const listHarnessPools = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<HarnessPool[]>(
    '/harness/pools',
    { organization: orgSlug },
    signal,
  )

// Egress destinations of the organization: the internal hosts that the
// runner pods of its agents may reach.
const egressPath = (orgSlug: string, slug?: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/egress-destinations/${
    slug ? encodeURIComponent(slug) : ''
  }`

export const listEgressDestinations = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<EgressDestination[]>(egressPath(orgSlug), undefined, signal)

export const createEgressDestination = (
  orgSlug: string,
  body: EgressDestinationCreate,
) => apiClient.post<EgressDestination>(egressPath(orgSlug), body)

export const updateEgressDestination = (
  orgSlug: string,
  slug: string,
  body: EgressDestinationUpdate,
) => apiClient.patch<EgressDestination>(egressPath(orgSlug, slug), body)

export const deleteEgressDestination = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(egressPath(orgSlug, slug))

export const listEgressDestinationChanges = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<EgressDestinationChange[]>(
    `${egressPath(orgSlug, slug)}/changes`,
    undefined,
    signal,
  )

export const getEgressSyncStatus = (signal?: AbortSignal) =>
  apiClient.get<EgressSyncStatus>(
    '/harness/egress-sync/status',
    undefined,
    signal,
  )

export const listAgentVersions = async (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
): Promise<AgentVersion[]> => {
  const response = await apiClient.get<AgentVersion[]>(
    `${agentPath(orgSlug, slug)}/versions`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** The tools an agent can use. `refresh` lists them again on the server. */
export const getAgentToolCatalog = (
  orgSlug: string,
  refresh = false,
  signal?: AbortSignal,
) =>
  apiClient.get<AgentToolCatalog>(
    `${agentsPath(orgSlug)}/tool-catalog`,
    refresh ? { refresh: true } : undefined,
    signal,
  )

export const restoreAgentVersion = (orgSlug: string, slug: string, n: number) =>
  apiClient.post<Agent>(`${agentPath(orgSlug, slug)}/versions/${n}/restore`)

// Tickets (ADR 0020, ADR 0028). A ticket is addressed by its short id (`T-12`).
const ticketsApiPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/tickets`

type InboxGroup = Exclude<keyof TicketCounts, 'tickets'>

const ticketPath = (orgSlug: string, shortId: string) =>
  `${ticketsApiPath(orgSlug)}/${encodeURIComponent(shortId)}`

export interface TicketListParams {
  agent_id?: string[]
  /** The person who has the ticket: its assignee, else its owner. */
  assignee?: string[]
  /** Custom field filters, as `field:op[:value]`, combined with AND. */
  filter?: string[]
  /** One inbox group, in the order of the inbox; it pages with `offset`. */
  group?: InboxGroup
  /** `run`: one row per unit of work (a workflow run and its tickets). */
  group_by?: 'run'
  /** Tickets the caller handed to an agent or a different person. */
  handed_off?: boolean
  /** Only the hidden tickets of the PM agent (ADR 0040). */
  hidden?: boolean
  /** Tickets of one of these initiatives, by key. */
  initiative?: string[]
  /** Tickets the caller owns or is the person assignee of. */
  involved?: boolean
  /** Tickets with every one of these labels. */
  label?: string[]
  limit?: number
  mine?: boolean
  offset?: number
  owner?: string[]
  /** Tickets associated with one of these projects, by id. */
  project_id?: string[]
  q?: string
  status?: TicketStatus[]
  /** Also list the tickets of swarm runs (ADR 0029). */
  swarm_runs?: boolean
  /** Tickets of one of these teams, by slug. */
  team?: string[]
  /**
   * Tickets one of these agents is assigned to or worked in a session,
   * including the ones it handed off.
   */
  worked_by?: string[]
}

export const listTickets = (
  orgSlug: string,
  params: TicketListParams,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketListItem[]>(
    `${ticketsApiPath(orgSlug)}/`,
    { ...params },
    signal,
  )

/**
 * Every page of a ticket list. A group pages with `offset`, any other
 * list with the cursor of the `Link` header.
 */
export const listAllTickets = async (
  orgSlug: string,
  params: TicketListParams & { limit: number },
  signal?: AbortSignal,
): Promise<TicketListItem[]> => {
  const rows: TicketListItem[] = []
  let cursor: string | undefined
  for (;;) {
    const { data, headers } = await apiClient.getWithHeaders<TicketListItem[]>(
      `${ticketsApiPath(orgSlug)}/`,
      { ...params, cursor, offset: params.group ? rows.length : undefined },
      signal,
    )
    rows.push(...data)
    cursor = parseNextCursor(headers)
    if (params.group ? data.length < params.limit : !cursor) return rows
  }
}

/** The first ticket in the order of work that the caller can start. */
export const getWorkNext = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<WorkNext>(`${ticketsApiPath(orgSlug)}/next`, undefined, signal)

/** The tickets that wait on the caller, by action, in the order to do them. */
export const listTicketTodo = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<TicketTodo>(
    `${ticketsApiPath(orgSlug)}/todo`,
    undefined,
    signal,
  )

/** The number of tasks in each inbox group that the same filters find. */
export const countTickets = (
  orgSlug: string,
  params: Omit<TicketListParams, 'group' | 'limit' | 'offset'>,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketCounts>(
    `${ticketsApiPath(orgSlug)}/counts`,
    { ...params },
    signal,
  )

/** The inbox group of a task and its index there, with the same filters. */
export const getTicketPosition = (
  orgSlug: string,
  shortId: string,
  params: Omit<TicketListParams, 'group' | 'limit' | 'offset'>,
) =>
  apiClient.get<TicketPosition>(`${ticketPath(orgSlug, shortId)}/position`, {
    ...params,
  })

/** The number of items that wait on the caller (the "waiting on you" badge). */
export const countWaitingTickets = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<TicketWaiting>(
    `${ticketsApiPath(orgSlug)}/waiting`,
    undefined,
    signal,
  )

export const createTicket = (orgSlug: string, task: TicketCreate) =>
  apiClient.post<Ticket>(`${ticketsApiPath(orgSlug)}/`, task)

export const getTicket = (
  orgSlug: string,
  shortId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketDetail>(ticketPath(orgSlug, shortId), undefined, signal)

/** The events of a task with a `seq` after `afterSeq`, in seq order. */
export const listTicketEvents = (
  orgSlug: string,
  shortId: string,
  afterSeq: number,
  limit: number,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketEvent[]>(
    `${ticketPath(orgSlug, shortId)}/events`,
    { after_seq: afterSeq, limit },
    signal,
  )

/** Delete a closed task. Needs `ticket:delete`. */
export const deleteTicket = (orgSlug: string, shortId: string) =>
  apiClient.delete<void>(ticketPath(orgSlug, shortId))

/** Pause, resume, or cancel a task. */
export const controlTicket = (
  orgSlug: string,
  shortId: string,
  action: 'cancel' | 'pause' | 'resume',
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/${action}`)

/**
 * Ask the Slack bot to make the Slack code channel of a ticket and to
 * invite the caller. The bot sends the result as a direct message.
 */
export const startTicketSlackChannel = (orgSlug: string, shortId: string) =>
  apiClient.post<void>(`${ticketPath(orgSlug, shortId)}/slack-channel/start`)

/**
 * Make a new task that does a closed task again, with what happened to
 * it and an optional note.
 */
export const retryTicket = (
  orgSlug: string,
  shortId: string,
  body: TicketRetry,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/retry`, body)

/** Reopen a closed ticket, with a reason (ADR 0028). */
export const reopenTicket = (
  orgSlug: string,
  shortId: string,
  body: TicketReopen,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/reopen`, body)

/** Move a person ticket to a status, or close it (ADR 0028). */
export const setTicketStatus = (
  orgSlug: string,
  shortId: string,
  body: TicketStatusSet,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/status`, body)

/** Answer for a ticket that waits at a gate (ADR 0039). */
export const decideTicketStage = (
  orgSlug: string,
  shortId: string,
  body: TicketDecision,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/decision`, body)

/** Move a ticket past a gate in place of its approver, with a reason. */
export const overrideTicketStage = (
  orgSlug: string,
  shortId: string,
  body: TicketOverride,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/override`, body)

/** Hand a ticket to an agent or a person (ADR 0028). */
export const handOffTicket = (
  orgSlug: string,
  shortId: string,
  body: TicketHandOff,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/hand-off`, body)

export const reassignTicket = (
  orgSlug: string,
  shortId: string,
  owner: string,
) =>
  apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/reassign`, {
    owner,
  })

export const setTicketPriority = (
  orgSlug: string,
  shortId: string,
  priority: Ticket['priority'],
) =>
  apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/priority`, {
    priority,
  })

/** Change the type, due date, labels, or roles of a ticket. */
export const updateTicket = (
  orgSlug: string,
  shortId: string,
  body: TicketUpdate,
) => apiClient.patch<Ticket>(ticketPath(orgSlug, shortId), body)

/** Move a ticket, with its subtickets, to an initiative or to none. */
export const setTicketInitiative = (
  orgSlug: string,
  shortId: string,
  initiative: null | string,
) =>
  apiClient.put<Ticket>(`${ticketPath(orgSlug, shortId)}/initiative`, {
    initiative,
  })

/** Move each ticket that the filters find to an initiative. */
export const addTicketsToInitiative = (
  orgSlug: string,
  initiative: string,
  filters: TicketListParams,
) =>
  apiClient.post<TicketsMoved>(
    `${ticketsApiPath(orgSlug)}/initiative`,
    { initiative },
    undefined,
    { ...filters },
  )

const pmAgentPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/pm-agent`

/** The PM agent of the organization, and its pause. */
export const getPmAgent = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<PMAgent>(pmAgentPath(orgSlug), undefined, signal)

/** Set the PM agent of the organization, and its pause. */
export const setPmAgent = (orgSlug: string, data: PMAgent) =>
  apiClient.put<PMAgent>(pmAgentPath(orgSlug), data)

const initiativePath = (orgSlug: string, key: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/initiatives/${encodeURIComponent(key)}`

export const listInitiatives = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<Initiative[]>(initiativePath(orgSlug, ''), undefined, signal)

export const createInitiative = (orgSlug: string, body: InitiativeWrite) =>
  apiClient.post<Initiative>(initiativePath(orgSlug, ''), body)

export const getInitiative = (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
) => apiClient.get<Initiative>(initiativePath(orgSlug, key), undefined, signal)

export const patchInitiative = (
  orgSlug: string,
  key: string,
  operations: PatchOperation[],
) => apiClient.patch<Initiative>(initiativePath(orgSlug, key), operations)

/**
 * Change the status. For `cancelled`, `openTickets` is the number of open
 * tickets that the person agreed to close; with more open, the API
 * refuses with `open_tickets`.
 */
export const setInitiativeStatus = (
  orgSlug: string,
  key: string,
  status: Initiative['status'],
  openTickets = 0,
) =>
  apiClient.put<Initiative>(`${initiativePath(orgSlug, key)}/status`, {
    open_tickets: openTickets,
    status,
  })

export const addInitiativeDependency = (
  orgSlug: string,
  key: string,
  other: string,
) =>
  apiClient.put<void>(
    `${initiativePath(orgSlug, key)}/depends-on/${encodeURIComponent(other)}`,
  )

export const removeInitiativeDependency = (
  orgSlug: string,
  key: string,
  other: string,
) =>
  apiClient.delete<void>(
    `${initiativePath(orgSlug, key)}/depends-on/${encodeURIComponent(other)}`,
  )

export const getInitiativeNumbers = (
  orgSlug: string,
  key: string,
  days: number,
  signal?: AbortSignal,
) =>
  apiClient.get<InitiativeNumbers>(
    `${initiativePath(orgSlug, key)}/numbers`,
    { days },
    signal,
  )

/** A page of the decision log of the PM agent: pending first, unless
 * ``order`` is ``newest``. */
export const listInitiativeProposals = async (
  orgSlug: string,
  key: string,
  params: ProposalFilters & {
    cursor?: string
    limit?: number
    order?: 'newest'
    /** Only those that the PM conversation shows. */
    thread?: boolean
  },
  signal?: AbortSignal,
): Promise<{ nextCursor?: string; proposals: InitiativeProposal[] }> => {
  const { data, headers } = await apiClient.getWithHeaders<
    InitiativeProposal[]
  >(`${initiativePath(orgSlug, key)}/proposals`, { ...params }, signal)
  return { nextCursor: parseNextCursor(headers), proposals: data }
}

export const countInitiativeProposals = (
  orgSlug: string,
  key: string,
  params: ProposalFilters,
  signal?: AbortSignal,
) =>
  apiClient.get<ProposalCounts>(
    `${initiativePath(orgSlug, key)}/proposals/counts`,
    { ...params },
    signal,
  )

export const getInitiativeProposal = (
  orgSlug: string,
  key: string,
  id: string,
  signal?: AbortSignal,
) =>
  apiClient.get<InitiativeProposal>(
    `${initiativePath(orgSlug, key)}/proposals/${encodeURIComponent(id)}`,
    undefined,
    signal,
  )

/** Accept a proposal; Imbi applies each action not in `cleared`. */
export const acceptInitiativeProposal = (
  orgSlug: string,
  key: string,
  id: string,
  cleared: number[],
) =>
  apiClient.post<InitiativeProposal>(
    `${initiativePath(orgSlug, key)}/proposals/${encodeURIComponent(id)}/accept`,
    { cleared },
  )

export const rejectInitiativeProposal = (
  orgSlug: string,
  key: string,
  id: string,
) =>
  apiClient.post<InitiativeProposal>(
    `${initiativePath(orgSlug, key)}/proposals/${encodeURIComponent(id)}/reject`,
  )

export const listPMRuns = async (
  orgSlug: string,
  key: string,
  params: { cursor?: string; q?: string },
  signal?: AbortSignal,
): Promise<{ messages: PMMessage[]; nextCursor?: string }> => {
  const { data, headers } = await apiClient.getWithHeaders<PMMessage[]>(
    `${initiativePath(orgSlug, key)}/pm-agent/runs`,
    { ...params },
    signal,
  )
  return { messages: data, nextCursor: parseNextCursor(headers) }
}

/** A message to the people of the initiative; the PM agent does not run. */
export const postInitiativeMessage = (
  orgSlug: string,
  key: string,
  message: string,
) =>
  apiClient.post<PMMessage>(`${initiativePath(orgSlug, key)}/messages`, {
    message,
  })

export const runPMAgent = (orgSlug: string, key: string, message: string) =>
  apiClient.post<PMMessage>(`${initiativePath(orgSlug, key)}/pm-agent/runs`, {
    message,
  })

/** The repositories where a gate before the merge does not hold. */
export const listInitiativeMergeChecks = (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
) =>
  apiClient.get<MergeCheck[]>(
    `${initiativePath(orgSlug, key)}/merge-checks`,
    undefined,
    signal,
  )

/** The covered projects of the target of an initiative (PRD K2). */
export const getInitiativeCoverage = (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
) =>
  apiClient.get<InitiativeCoverage>(
    `${initiativePath(orgSlug, key)}/coverage`,
    undefined,
    signal,
  )

/** How the starts of a team, or of all the agents, split. */
export const listPoolShares = (
  orgSlug: string,
  team?: string,
  signal?: AbortSignal,
) =>
  apiClient.get<PoolShares>(
    initiativePath(orgSlug, 'pool-shares'),
    { team },
    signal,
  )

/** The latest changes of an initiative, newest first. */
export const listInitiativeEvents = (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
) =>
  apiClient.get<InitiativeEvent[]>(
    `${initiativePath(orgSlug, key)}/events`,
    undefined,
    signal,
  )

/** Set or clear the short progress note of a person ticket. */
export const setTicketProgressNote = (
  orgSlug: string,
  shortId: string,
  note: null | string,
) =>
  apiClient.put<Ticket>(`${ticketPath(orgSlug, shortId)}/progress-note`, {
    note,
  })

/** Remove the rank of a ticket: the undo of a rank. */
export const unrankTicket = (orgSlug: string, shortId: string) =>
  apiClient.delete<Ticket>(`${ticketPath(orgSlug, shortId)}/rank`)

/** Ask the person who has a ticket, in Slack, to look at it. */
export const nudgeTicket = (orgSlug: string, shortId: string) =>
  apiClient.post<void>(`${ticketPath(orgSlug, shortId)}/nudge`)

/** The GitHub login of each person who can review, by email. */
export const listReviewerCandidates = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<Record<string, string>>(
    `/organizations/${encodeURIComponent(orgSlug)}/pull-requests/reviewer-candidates`,
    undefined,
    signal,
  )

/** Ask GitHub logins to review a pull request of a project. */
export const requestPullRequestReviewers = (
  orgSlug: string,
  projectId: string,
  number: number,
  reviewers: string[],
) =>
  apiClient.post<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/projects/${encodeURIComponent(projectId)}/pull-requests/${number}/reviewers`,
    { reviewers },
  )

/** Move a ticket in the backlog: right after `after`, or first. */
export const rankTicket = (
  orgSlug: string,
  shortId: string,
  after: null | string,
) => apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/rank`, { after })

/** A subject for a new ticket, written by a model from its description. */
export const suggestTicketSubject = (
  orgSlug: string,
  description: string,
  signal?: AbortSignal,
) =>
  apiClient.post<TicketSubject>(
    `${ticketsApiPath(orgSlug)}/subject`,
    { description },
    signal,
  )

/**
 * The custom fields of a ticket with this type, priority, labels, and
 * initiative: one section for each `Ticket` blueprint that matches. `filterable` has
 * the fields of every `Ticket` blueprint that the list can filter on.
 */
export const getTicketSchema = (
  orgSlug: string,
  params: {
    initiative?: string
    label: string[]
    priority: string
    type: string
  },
  signal?: AbortSignal,
) =>
  apiClient.get<ProjectSchemaResponse & { filterable: TicketFilterable[] }>(
    `${ticketsApiPath(orgSlug)}/schema`,
    { ...params },
    signal,
  )

/** The labels of the org that start with `q`, most used first. */
export const listTicketLabels = (
  orgSlug: string,
  q: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketLabel[]>(
    `${ticketsApiPath(orgSlug)}/labels`,
    { q },
    signal,
  )

/** A reply from a person; `hold` also pauses the task. */
export const replyTicket = (
  orgSlug: string,
  shortId: string,
  body: string,
  hold: boolean,
) =>
  apiClient.post<Ticket>(`${ticketPath(orgSlug, shortId)}/reply`, {
    body,
    hold,
  })

export const resolveTicketRequest = (
  orgSlug: string,
  shortId: string,
  requestId: string,
  resolution: TicketResolve,
) =>
  apiClient.post<unknown>(
    `${ticketPath(orgSlug, shortId)}/requests/${encodeURIComponent(requestId)}/resolve`,
    resolution,
  )

/** Requires, required by, parent, and children of a task. */
export const getTicketRelations = (
  orgSlug: string,
  shortId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketRelations>(
    `${ticketPath(orgSlug, shortId)}/relations`,
    undefined,
    signal,
  )

/**
 * Make `shortId` require `prerequisite`, or remove that dependency. A
 * gating prerequisite holds `shortId` until it is done.
 */
export const setTicketDependency = (
  orgSlug: string,
  shortId: string,
  prerequisite: string,
  linked: boolean,
  gates = false,
) => {
  const url = `${ticketPath(orgSlug, shortId)}/requires/${encodeURIComponent(prerequisite)}`
  return linked
    ? apiClient.put<void>(url, { gates })
    : apiClient.delete<void>(url)
}

/** Move `shortId` under `parent`, or make it a root when `parent` is null. */
export const setTicketParent = (
  orgSlug: string,
  shortId: string,
  parent: null | string,
) => apiClient.put<void>(`${ticketPath(orgSlug, shortId)}/parent`, { parent })

/** The links of a ticket, oldest first. */
export const listTicketLinks = (
  orgSlug: string,
  shortId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ListedTicketLink[]>(
    `${ticketPath(orgSlug, shortId)}/links`,
    undefined,
    signal,
  )

/** Add a link to a ticket; a URL that it has changes nothing. */
export const addTicketLink = (
  orgSlug: string,
  shortId: string,
  link: TicketLinkSet,
) => apiClient.post<TicketLink>(`${ticketPath(orgSlug, shortId)}/links`, link)

/** Remove a link from a ticket, by its URL. */
export const removeTicketLink = (
  orgSlug: string,
  shortId: string,
  url: string,
) =>
  apiClient.delete<void>(
    `${ticketPath(orgSlug, shortId)}/links?url=${encodeURIComponent(url)}`,
  )

const attachmentPath = (orgSlug: string, shortId: string, id: string) =>
  `${ticketPath(orgSlug, shortId)}/attachments/${encodeURIComponent(id)}`

/** The files that are attached to a ticket, oldest first. */
export const listTicketAttachments = (
  orgSlug: string,
  shortId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketAttachment[]>(
    `${ticketPath(orgSlug, shortId)}/attachments`,
    undefined,
    signal,
  )

export const addTicketAttachment = (
  orgSlug: string,
  shortId: string,
  file: File,
) => {
  const formData = new FormData()
  formData.append('file', file)
  return apiClient.postFormData<TicketAttachment>(
    `${ticketPath(orgSlug, shortId)}/attachments`,
    formData,
  )
}

export const removeTicketAttachment = (
  orgSlug: string,
  shortId: string,
  id: string,
) => apiClient.delete<void>(attachmentPath(orgSlug, shortId, id))

/** The URL of an attached file, for a link: the access cookie opens it. */
export const getTicketAttachmentUrl = (
  orgSlug: string,
  shortId: string,
  id: string,
): string => apiUrl(attachmentPath(orgSlug, shortId, id))

/** The projects of a task, oldest association first. */
export const listTicketProjects = (
  orgSlug: string,
  shortId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<TicketProject[]>(
    `${ticketPath(orgSlug, shortId)}/projects`,
    undefined,
    signal,
  )

/** Associate a project with a task, or remove the association. */
export const setTicketProject = (
  orgSlug: string,
  shortId: string,
  projectId: string,
  linked: boolean,
) => {
  const url = `${ticketPath(orgSlug, shortId)}/projects/${encodeURIComponent(projectId)}`
  return linked ? apiClient.put<void>(url) : apiClient.delete<void>(url)
}

// Workflows (org-scoped, ADR 0021). Each save writes an immutable
// version; activation chooses the version that triggers run.
const workflowsPath = (orgSlug: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/workflows`

const workflowPath = (orgSlug: string, slug: string) =>
  `${workflowsPath(orgSlug)}/${encodeURIComponent(slug)}`

export const listWorkflows = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<WorkflowSummary[]> => {
  const response = await apiClient.get<WorkflowSummary[]>(
    `${workflowsPath(orgSlug)}/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** The workflows whose active version uses the agent (by id or slug). */
export const listWorkflowsUsingAgent = async (
  orgSlug: string,
  agent: string,
  signal?: AbortSignal,
): Promise<WorkflowSummary[]> => {
  const response = await apiClient.get<WorkflowSummary[]>(
    `${workflowsPath(orgSlug)}/`,
    { agent },
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getWorkflow = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) => apiClient.get<Workflow>(workflowPath(orgSlug, slug), undefined, signal)

/** Every version of a workflow, newest first. */
export const listWorkflowVersions = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<WorkflowVersion[]>(
    `${workflowPath(orgSlug, slug)}/versions`,
    undefined,
    signal,
  )

export const getWorkflowVersion = (
  orgSlug: string,
  slug: string,
  version: number,
  signal?: AbortSignal,
) =>
  apiClient.get<WorkflowVersion>(
    `${workflowPath(orgSlug, slug)}/versions/${version}`,
    undefined,
    signal,
  )

export const createWorkflow = (orgSlug: string, workflow: WorkflowWrite) =>
  apiClient.post<Workflow>(`${workflowsPath(orgSlug)}/`, workflow)

export const updateWorkflow = (
  orgSlug: string,
  slug: string,
  workflow: WorkflowWrite,
) => apiClient.put<Workflow>(workflowPath(orgSlug, slug), workflow)

export const validateWorkflow = (
  orgSlug: string,
  slug: string,
  body: Pick<WorkflowWrite, 'graph' | 'settings'>,
  signal?: AbortSignal,
) =>
  apiClient.post<ValidationResult>(
    `${workflowPath(orgSlug, slug)}/validate`,
    body,
    signal,
  )

export const activateWorkflow = (
  orgSlug: string,
  slug: string,
  version?: number,
) =>
  apiClient.post<Workflow>(
    `${workflowPath(orgSlug, slug)}/activate`,
    version === undefined ? {} : { version },
  )

export const deleteWorkflow = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(workflowPath(orgSlug, slug))

// Per-user workflow stars. Both calls are idempotent and return 204.
export const starWorkflow = (orgSlug: string, slug: string) =>
  apiClient.put<void>(`${workflowPath(orgSlug, slug)}/star`)

export const unstarWorkflow = (orgSlug: string, slug: string) =>
  apiClient.delete<void>(`${workflowPath(orgSlug, slug)}/star`)

export const pauseWorkflow = (orgSlug: string, slug: string) =>
  apiClient.post<Workflow>(`${workflowPath(orgSlug, slug)}/pause`, {})

export const startWorkflowRun = (
  orgSlug: string,
  slug: string,
  inputs: Record<string, boolean | number | string>,
) =>
  apiClient.post<WorkflowRun>(`${workflowPath(orgSlug, slug)}/runs`, {
    inputs,
  })

export const listWorkflowRuns = async (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
): Promise<WorkflowRun[]> => {
  const response = await apiClient.get<WorkflowRun[]>(
    `${workflowPath(orgSlug, slug)}/runs`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const getWorkflowRun = (
  orgSlug: string,
  slug: string,
  runId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<WorkflowRunDetail>(
    `${workflowPath(orgSlug, slug)}/runs/${encodeURIComponent(runId)}`,
    undefined,
    signal,
  )

export const cancelWorkflowRun = (
  orgSlug: string,
  slug: string,
  runId: string,
) =>
  apiClient.post<WorkflowRun>(
    `${workflowPath(orgSlug, slug)}/runs/${encodeURIComponent(runId)}/cancel`,
    {},
  )

/** Run the failed agent step of a failed run again, with a new task. */
export const retryWorkflowStep = (
  orgSlug: string,
  slug: string,
  runId: string,
  nodeId: string,
  note: null | string,
) =>
  apiClient.post<void>(
    `${workflowPath(orgSlug, slug)}/runs/${encodeURIComponent(runId)}/steps/${encodeURIComponent(nodeId)}/retry`,
    { note },
  )

/** Run a script step's code with sample inputs (ADR 0027). Stores nothing. */
export const previewScript = (orgSlug: string, body: ScriptPreviewRequest) =>
  apiClient.post<ScriptPreviewResult>(
    `${workflowsPath(orgSlug)}/script-preview`,
    body,
  )

/** Walk the latest saved version with sample outputs. Sends nothing. */
export const testRunWorkflow = (orgSlug: string, slug: string) =>
  apiClient.post<TestRunResult>(`${workflowPath(orgSlug, slug)}/test-runs`, {})

/** The runs of every workflow (or of the `workflow` slug) made in the
 * last `days` days, and the stuck runs. */
export const listWorkflowOrgRuns = async (
  orgSlug: string,
  days: number,
  workflow?: string,
  signal?: AbortSignal,
): Promise<OrgRun[]> => {
  const response = await apiClient.get<OrgRun[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-runs/`,
    { days, workflow },
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** How many runs `listWorkflowOrgRuns` finds, with no limit (#769), or
 * how many of them match `search` (#1336). */
export const countWorkflowOrgRuns = async (
  orgSlug: string,
  days: number,
  workflow?: string,
  signal?: AbortSignal,
  search?: string,
): Promise<OrgRunCount[]> => {
  const response = await apiClient.get<OrgRunCount[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-runs/counts`,
    { days, search, workflow },
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** Side effects of runs that started and did not finish (#392). */
export const listStaleSideEffects = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<StaleSideEffect[]> => {
  const response = await apiClient.get<StaleSideEffect[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-runs/side-effects`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** Deployments that a stale deployment call can have made (#678). */
export const findSideEffectDeployments = async (
  orgSlug: string,
  key: string,
  signal?: AbortSignal,
): Promise<DeploymentRun[]> => {
  const response = await apiClient.get<DeploymentRun[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-runs/side-effects/deployments`,
    { key },
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** Clear a stale side effect, or mark it done, and retry. */
export const resolveSideEffect = (orgSlug: string, body: SideEffectResolve) =>
  apiClient.post<void>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-runs/side-effects/resolve`,
    body,
  )

export const listWorkflowStepTypes = async (
  orgSlug: string,
  signal?: AbortSignal,
): Promise<StepType[]> => {
  const response = await apiClient.get<StepType[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/workflow-step-types/`,
    undefined,
    signal,
  )
  return Array.isArray(response) ? response : []
}

/** The choices of a plugin step field, from its integration (ADR 0032). */
export const listWorkflowStepChoices = (
  orgSlug: string,
  integrationSlug: string,
  step: string,
  body: ChoicesRequest,
  signal?: AbortSignal,
) =>
  apiClient.post<Choice[]>(
    `/organizations/${encodeURIComponent(orgSlug)}/integrations/${encodeURIComponent(integrationSlug)}/workflow-steps/${encodeURIComponent(step)}/choices`,
    body,
    signal,
  )

// --- Secrets broker (ADR 0022) ------------------------------------------

const secretsPath = (orgSlug: string, kind: string) =>
  `/organizations/${encodeURIComponent(orgSlug)}/${kind}`

const listOf = async <T>(
  orgSlug: string,
  kind: string,
  params?: Record<string, unknown>,
  signal?: AbortSignal,
): Promise<T[]> => {
  const response = await apiClient.get<T[]>(
    `${secretsPath(orgSlug, kind)}/`,
    params,
    signal,
  )
  return Array.isArray(response) ? response : []
}

export const listSecretProviderTypes = (
  orgSlug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SecretProviderType[]>(
    `${secretsPath(orgSlug, 'secret-providers')}/types`,
    undefined,
    signal,
  )

export const listSecretProviders = (orgSlug: string, signal?: AbortSignal) =>
  listOf<SecretProvider>(orgSlug, 'secret-providers', undefined, signal)

export const createSecretProvider = (
  orgSlug: string,
  body: SecretProviderCreate,
) =>
  apiClient.post<SecretProvider>(
    `${secretsPath(orgSlug, 'secret-providers')}/`,
    body,
  )

export const updateSecretProvider = (
  orgSlug: string,
  id: string,
  body: SecretProviderPatch,
) =>
  apiClient.patch<SecretProvider>(
    `${secretsPath(orgSlug, 'secret-providers')}/${id}`,
    body,
  )

export const deleteSecretProvider = (orgSlug: string, id: string) =>
  apiClient.delete<void>(`${secretsPath(orgSlug, 'secret-providers')}/${id}`)

export const listIdentitySourceTypes = (
  orgSlug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<IdentitySourceType[]>(
    `${secretsPath(orgSlug, 'workload-identity')}/types`,
    undefined,
    signal,
  )

/** The installed token exchangers: the vendors that can use workload
 * identity. */
export const listTokenExchangers = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<TokenExchangerType[]>(
    `${secretsPath(orgSlug, 'workload-identity')}/exchangers`,
    undefined,
    signal,
  )

/** The identity source of the organization, or null when none is set. */
export const getWorkloadIdentity = (orgSlug: string, signal?: AbortSignal) =>
  treatNotFoundAsNull(() =>
    apiClient.get<WorkloadIdentity>(
      `${secretsPath(orgSlug, 'workload-identity')}/`,
      undefined,
      signal,
    ),
  )

export const putWorkloadIdentity = (
  orgSlug: string,
  body: WorkloadIdentityPut,
) =>
  apiClient.put<WorkloadIdentity>(
    `${secretsPath(orgSlug, 'workload-identity')}/`,
    body,
  )

export const deleteWorkloadIdentity = (orgSlug: string) =>
  apiClient.delete<void>(`${secretsPath(orgSlug, 'workload-identity')}/`)

export const testSecretProvider = (orgSlug: string, id: string) =>
  apiClient.post<SecretProviderTest>(
    `${secretsPath(orgSlug, 'secret-providers')}/${id}/test`,
  )

export const listSecretBindings = (orgSlug: string, signal?: AbortSignal) =>
  listOf<SecretBinding>(orgSlug, 'secret-bindings', undefined, signal)

export const createSecretBinding = (
  orgSlug: string,
  body: SecretBindingCreate,
) =>
  apiClient.post<SecretBinding>(
    `${secretsPath(orgSlug, 'secret-bindings')}/`,
    body,
  )

export const updateSecretBinding = (
  orgSlug: string,
  id: string,
  body: SecretBindingPatch,
) =>
  apiClient.patch<SecretBinding>(
    `${secretsPath(orgSlug, 'secret-bindings')}/${id}`,
    body,
  )

export const deleteSecretBinding = (orgSlug: string, id: string) =>
  apiClient.delete<void>(`${secretsPath(orgSlug, 'secret-bindings')}/${id}`)

// Applies the rules of a binding save to a locator, and stores nothing.
export const checkSecretLocator = (
  orgSlug: string,
  body: {
    credential_class: string
    locator: Record<string, unknown>
    provider_id: string
  },
) =>
  apiClient.post<void>(
    `${secretsPath(orgSlug, 'secret-bindings')}/locator-check`,
    body,
  )

export const validateSecretBinding = (orgSlug: string, id: string) =>
  apiClient.post<SecretBindingValidation>(
    `${secretsPath(orgSlug, 'secret-bindings')}/${id}/validate`,
  )

export const listSecretGrants = (orgSlug: string, signal?: AbortSignal) =>
  listOf<SecretGrant>(orgSlug, 'secret-grants', undefined, signal)

export const createSecretGrant = (orgSlug: string, body: SecretGrantCreate) =>
  apiClient.post<SecretGrant>(`${secretsPath(orgSlug, 'secret-grants')}/`, body)

export const updateSecretGrant = (
  orgSlug: string,
  id: string,
  body: SecretGrantPatch,
) =>
  apiClient.patch<SecretGrant>(
    `${secretsPath(orgSlug, 'secret-grants')}/${id}`,
    body,
  )

export const deleteSecretGrant = (orgSlug: string, id: string) =>
  apiClient.delete<void>(`${secretsPath(orgSlug, 'secret-grants')}/${id}`)

/** Remove one agent from a grant; the API deletes a grant left empty. */
export const removeSecretGrantAgent = (
  orgSlug: string,
  id: string,
  agentId: string,
) =>
  apiClient.delete<void>(
    `${secretsPath(orgSlug, 'secret-grants')}/${id}/agents/${encodeURIComponent(agentId)}`,
  )

export const listSecretResolutions = (
  orgSlug: string,
  state?: string,
  signal?: AbortSignal,
) =>
  listOf<SecretResolution>(
    orgSlug,
    'secret-resolutions',
    state ? { state } : undefined,
    signal,
  )

export const getSecretResolution = (
  orgSlug: string,
  id: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SecretResolution>(
    `${secretsPath(orgSlug, 'secret-resolutions')}/${encodeURIComponent(id)}`,
    undefined,
    signal,
  )

export const releaseSecretResolution = (orgSlug: string, id: string) =>
  apiClient.post<SecretResolution>(
    `${secretsPath(orgSlug, 'secret-resolutions')}/${id}/release`,
  )

export const revokeSecretProviderLease = (orgSlug: string, id: string) =>
  apiClient.post<SecretResolution>(
    `${secretsPath(orgSlug, 'secret-resolutions')}/${id}/revoke-provider-lease`,
  )

/** Audit events. Each `type` matches; an empty filter matches all. */
export const listSecretAuditEvents = (
  orgSlug: string,
  filter: { resolution_id?: string; result?: string; type?: string[] } = {},
  signal?: AbortSignal,
) =>
  listOf<SecretAuditEvent>(
    orgSlug,
    'secret-audit-events',
    Object.fromEntries(Object.entries(filter).filter(([, v]) => v && v.length)),
    signal,
  )

// Swarms (org-scoped, ADR 0029). A run of a swarm selects projects and
// makes one project run for each.
const swarmPath = (orgSlug: string, slug = '') =>
  `/organizations/${encodeURIComponent(orgSlug)}/swarms/${encodeURIComponent(slug)}`

const swarmRunPath = (orgSlug: string, slug: string, runId: string) =>
  `${swarmPath(orgSlug, slug)}/runs/${encodeURIComponent(runId)}`

export const listSwarms = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<Swarm[]>(swarmPath(orgSlug), undefined, signal)

export const getSwarm = (orgSlug: string, slug: string, signal?: AbortSignal) =>
  apiClient.get<Swarm>(swarmPath(orgSlug, slug), undefined, signal)

export const listSwarmVersions = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmVersion[]>(
    `${swarmPath(orgSlug, slug)}/versions`,
    undefined,
    signal,
  )

export const getSwarmVersion = (
  orgSlug: string,
  slug: string,
  version: number,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmVersionDetail>(
    `${swarmPath(orgSlug, slug)}/versions/${version}`,
    undefined,
    signal,
  )

export const startSwarmRun = (orgSlug: string, slug: string, body: RunStart) =>
  apiClient.post<SwarmRun>(`${swarmPath(orgSlug, slug)}/runs`, body)

export const listSwarmRuns = (
  orgSlug: string,
  slug: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmRun[]>(
    `${swarmPath(orgSlug, slug)}/runs`,
    undefined,
    signal,
  )

export const getSwarmRun = (
  orgSlug: string,
  slug: string,
  runId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<SwarmRun>(swarmRunPath(orgSlug, slug, runId), undefined, signal)

export const listSwarmRunSelections = (
  orgSlug: string,
  slug: string,
  runId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<Selection[]>(
    `${swarmRunPath(orgSlug, slug, runId)}/selections`,
    undefined,
    signal,
  )

export const listSwarmProjectRuns = (
  orgSlug: string,
  slug: string,
  runId: string,
  signal?: AbortSignal,
) =>
  apiClient.get<ProjectRun[]>(
    `${swarmRunPath(orgSlug, slug, runId)}/project-runs`,
    undefined,
    signal,
  )

/** Pause, resume, cancel, or retry the failed project runs of a run. */
export const controlSwarmRun = (
  orgSlug: string,
  slug: string,
  runId: string,
  action: 'cancel' | 'pause' | 'resume' | 'retry-failed',
) => apiClient.post<SwarmRun>(`${swarmRunPath(orgSlug, slug, runId)}/${action}`)

/** Add an attempt that resumes a failed project run from its kept
 * workspace, or runs its followup stage again on its pull request. */
export const controlSwarmProjectRun = (
  orgSlug: string,
  slug: string,
  runId: string,
  projectRunId: string,
  action: 'rerun-followup' | 'resume',
) =>
  apiClient.post<SwarmRun>(
    `${swarmRunPath(orgSlug, slug, runId)}/project-runs/${encodeURIComponent(projectRunId)}/${action}`,
  )

export const createSwarm = (orgSlug: string, body: SwarmCreate) =>
  apiClient.post<Swarm>(swarmPath(orgSlug), body)

export const saveSwarm = (orgSlug: string, slug: string, body: SwarmWrite) =>
  apiClient.put<Swarm>(swarmPath(orgSlug, slug), body)

/** Only the Slack notice settings; a sourced swarm can change them too. */
export const setSwarmSlack = (
  orgSlug: string,
  slug: string,
  body: SwarmSlack,
) => apiClient.put<Swarm>(`${swarmPath(orgSlug, slug)}/slack`, body)

/** `updatedAt` is the revision of the draft that the caller reviewed. */
export const activateSwarm = (
  orgSlug: string,
  slug: string,
  version: number,
  updatedAt: string,
) =>
  apiClient.post<Swarm>(`${swarmPath(orgSlug, slug)}/activate`, {
    updated_at: updatedAt,
    version,
  })

export const listSlackChannels = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<components['schemas']['Channels']>(
    `/organizations/${encodeURIComponent(orgSlug)}/slack/channels`,
    undefined,
    signal,
  )

/** The JSON Schema of a definition (the engine models), for the editor. */
export const getSwarmSchema = (orgSlug: string, signal?: AbortSignal) =>
  apiClient.get<Record<string, unknown>>(
    `${swarmPath(orgSlug)}schema`,
    undefined,
    signal,
  )

/** A definition as workflow.toml text; the API does not validate it. */
export const renderSwarmToml = (
  orgSlug: string,
  definition: Record<string, unknown>,
  signal?: AbortSignal,
) =>
  apiClient.post<{ toml: string }>(
    `${swarmPath(orgSlug)}toml`,
    { definition },
    signal,
  )

/** The directory of a version as a .tar.gz. */
export const exportSwarmVersion = (
  orgSlug: string,
  slug: string,
  version: number,
) => apiClient.getBlob(`${swarmPath(orgSlug, slug)}/versions/${version}/export`)
