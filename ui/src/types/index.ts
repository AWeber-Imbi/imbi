import type { DeliveryMode } from '@/lib/delivery'

import type { components, operations } from './api-generated'
import type { ProjectServiceEdge } from './integrations'

export interface AgeScoringPolicy extends ScoringPolicyBase {
  age_score_map: Record<string, number>
  attribute_name: string
  category: 'age'
}

export interface AgeScoringPolicyCreate extends ScoringPolicyCreateBase {
  age_score_map: Record<string, number>
  attribute_name: string
  category: 'age'
}

export interface AIDiscoveredModel {
  already_configured: boolean
  context_window: null | number
  created_at: null | string
  display_name: string
  max_output_tokens: null | number
  model_id: string
}

export interface AIDiscoveryResponse {
  fetched_at: string
  models: AIDiscoveredModel[]
}

// AI model catalog. Hand-written against the REST contract in
// docs/admin/ai-models.md and docs/api/adr/0018-ai-model-catalog.md —
// the API ships alongside this UI, so `api-generated.ts` does not
// describe these schemas yet.
export interface AIModel {
  access_scope: AIModelAccessScope
  allowed_teams: AITeamRef[]
  cache_read_cost_per_million?: null | number | string
  cache_write_1h_cost_per_million?: null | number | string
  cache_write_cost_per_million?: null | number | string
  context_window: null | number
  created_at?: string
  default_temperature: null | number
  default_top_p: null | number
  description?: null | string
  enabled: boolean
  icon?: null | string
  id: string
  // Pydantic renders Decimal as a JSON string, so the cost and cap
  // fields arrive as strings even though they are written as numbers.
  input_cost_per_million: null | number | string
  kind: AIModelKind
  max_output_tokens: null | number
  model_id: string
  model_type: AIModelType
  // Spend this calendar month (UTC); only the list sets it.
  month_to_date_spend?: null | number | string
  monthly_spend_cap: null | number | string
  name: string
  output_cost_per_million: null | number | string
  provider_id: string
  provider_name: string
  slug: string
  supports_forced_tool_choice: boolean
  supports_structured_output: boolean
  updated_at?: null | string
}

export type AIModelAccessScope = 'organization' | 'restricted'

export interface AIModelCreate {
  access_scope?: AIModelAccessScope
  allowed_team_ids?: string[]
  cache_read_cost_per_million?: null | number
  cache_write_1h_cost_per_million?: null | number
  cache_write_cost_per_million?: null | number
  context_window?: null | number
  default_temperature?: null | number
  default_top_p?: null | number
  description?: null | string
  enabled?: boolean
  input_cost_per_million?: null | number
  kind?: AIModelKind
  max_output_tokens?: null | number
  model_id: string
  /** Omitted: the provider driver's default model type. */
  model_type?: AIModelType | null
  monthly_spend_cap?: null | number
  name: string
  output_cost_per_million?: null | number
  provider_id: string
  slug?: string
  supports_forced_tool_choice?: boolean
  supports_structured_output?: boolean
}

export interface AIModelImport {
  context_window?: null | number
  display_name?: null | string
  max_output_tokens?: null | number
  model_id: string
}

export interface AIModelImportRequest {
  models: AIModelImport[]
}

export interface AIModelImportResult {
  created: AIModel[]
  /** `model_id` values the provider already serves. */
  skipped: string[]
}

export type AIModelKind = 'chat' | 'completion'

/** `generative` returns text; `decision` returns typed judgments. */
export type AIModelType = 'decision' | 'generative'

// LiteLLM list prices next to the catalog prices, and the result of
// writing them.
export type AIPriceSyncApplyRequest = Schemas['PriceSyncApplyRequest']

export type AIPriceSyncApplyResult = Schemas['PriceSyncApplyResult']

export type AIPriceSyncModel = Schemas['PriceSyncModel']

export type AIPriceSyncPreview = Schemas['PriceSyncPreview']

export interface AIProvider {
  /** Agent runners may send the key to an http:// base URL. */
  allow_insecure_http?: boolean
  auth_kind: AIProviderAuthKind
  base_url: null | string
  created_at?: string
  credential_hint: null | string
  credential_updated_at: null | string
  description: null | string
  driver: AIProviderDriverSlug
  enabled: boolean
  enabled_model_count: number
  has_credentials: boolean
  icon?: null | string
  id: string
  is_builtin_driver: boolean
  model_count: number
  name: string
  project_id: null | string
  region: null | string
  slug: string
  updated_at?: null | string
  /** Bedrock signs with the AWS credentials of Imbi (platform admins). */
  use_platform_credentials?: boolean
  workload_identity?: AIProviderWorkloadIdentity | null
}

export type AIProviderAuthKind =
  | 'api_key'
  | 'iam'
  | 'none'
  | 'workload_identity'

export interface AIProviderCreate {
  allow_insecure_http?: boolean
  api_key?: null | string
  base_url?: null | string
  description?: null | string
  driver: AIProviderDriverSlug
  name: string
  project_id?: null | string
  region?: null | string
  use_platform_credentials?: boolean
}

export interface AIProviderDriver {
  /** Imbi can call it with the cloud credentials of its process. */
  ambient_auth: boolean
  default_base_url: null | string
  description: string
  /** lucide-react icon name. */
  icon: string
  /** The model types this driver serves; the first is the default. */
  model_types: AIModelType[]
  name: string
  requires_base_url: boolean
  slug: AIProviderDriverSlug
  supports_discovery: boolean
  supports_iam: boolean
}

export type AIProviderDriverSlug =
  | 'anthropic'
  | 'bedrock'
  | 'openai'
  | 'openai_compatible'
  | 'typesafe'
  | 'vertex'

/** The organization whose identity source signs, and the vendor ids. */
export interface AIProviderWorkloadIdentity {
  organization_id: string
  target: Record<string, unknown>
}

export interface AITeamRef {
  id: string
  name: string
  slug: string
}

export interface AllCondition {
  all: Condition[]
}

export interface AnalysisResultScoringPolicy extends ScoringPolicyBase {
  category: 'analysis_result'
  result_slug: string
  status_score_map?: null | Record<'fail' | 'pass' | 'warn', number>
}

export interface AnalysisResultScoringPolicyCreate extends ScoringPolicyCreateBase {
  category: 'analysis_result'
  result_slug: string
  status_score_map?: null | Record<'fail' | 'pass' | 'warn', number>
}

export interface AnyCondition {
  any: Condition[]
}

// Back-compat alias: the archive / unarchive endpoints originally
// shipped this response type, and downstream components import it by
// name.  Identical shape to ``ProjectMutationResponse`` -- prefer the
// new name in fresh code.
export type ArchiveProjectResponse = ProjectMutationResponse

export interface AttributeCondition {
  attribute: string
  op: ConditionOp
  value?: unknown
}

export interface AttributeScoringPolicy extends ScoringPolicyBase {
  attribute_name: string
  category: 'attribute'
  range_score_map?: null | Record<string, number>
  value_score_map?: null | Record<string, number>
}

export interface AttributeScoringPolicyCreate extends ScoringPolicyCreateBase {
  attribute_name: string
  category: 'attribute'
  range_score_map?: null | Record<string, number>
  value_score_map?: null | Record<string, number>
}

// API Response Wrappers
/** What is holding a release up. Labels only — nothing behaves
 * differently per type. */
export type BlockerType =
  | 'build-failure'
  | 'dependency'
  | 'deploy-order'
  | 'drift'
  | 'manual'
  | 'product-review'
  | 'qa'

export interface CollectionResponse<T> {
  data: T[]
}

export type Condition =
  | AllCondition
  | AnyCondition
  | AttributeCondition
  | NotCondition
  | RelationshipCondition

// ---- Condition (multi-conditional / relationship compound) scoring ----
// A recursive boolean expression tree. Each node is exactly one shape:
// a combinator (all/any/not), an attribute predicate on the project being
// scored, or a relationship predicate on the project's outgoing DEPENDS_ON
// neighbours. Mirrors the imbi-common `Condition` model (keys all/any/not are
// the JSON aliases the API serialises/accepts).
export type ConditionOp =
  | 'absent'
  | 'eq'
  | 'ge'
  | 'gt'
  | 'le'
  | 'lt'
  | 'ne'
  | 'present'

export interface ConditionScoringPolicy extends ScoringPolicyBase {
  category: 'condition'
  condition: Condition
  false_score: number
  true_score: number
}

export interface ConditionScoringPolicyCreate extends ScoringPolicyCreateBase {
  category: 'condition'
  condition: Condition
  false_score: number
  true_score: number
}

// A platform-scoped egress destination of the harness runners.
// Scores an attribute on the project's DEPLOYED_IN edges. No
// environment_slug scores every environment and takes the lowest score.
export interface EdgeAttributeScoringPolicy extends ScoringPolicyBase {
  attribute_name: string
  category: 'edge_attribute'
  environment_slug?: null | string
  missing_score?: null | number
  present_score?: null | number
  range_score_map?: null | Record<string, number>
  value_score_map?: null | Record<string, number>
}

export interface EdgeAttributeScoringPolicyCreate extends ScoringPolicyCreateBase {
  attribute_name: string
  category: 'edge_attribute'
  environment_slug?: null | string
  missing_score?: null | number
  present_score?: null | number
  range_score_map?: null | Record<string, number>
  value_score_map?: null | Record<string, number>
}

export type EgressDestination = Schemas['EgressDestinationResponse']

export type EgressDestinationChange = Schemas['EgressDestinationChange']

export type EgressDestinationCreate = Schemas['EgressDestinationCreate']

export type EgressDestinationUpdate = Schemas['EgressDestinationUpdate']

export type EgressSyncStatus = Schemas['EgressSyncStatus']

// `Environment` tracks the blueprint-composed response shape (with
// relationships and any operator-defined fields). `url` is a UI-only
// passthrough surfaced in ProjectEnvironmentsCard, not part of the schema.
export type Environment = Schemas['EnvironmentBlueprintResponse'] & {
  url?: null | string
}

// `EnvironmentCreate` stays hand-written: the generated `EnvironmentBlueprintRequest`
// requires updated_at/description/icon/label_color be explicitly set to
// `string|null`, which the UI create form doesn't do.
export interface EnvironmentCreate {
  [key: string]: unknown
  allow_autonomous?: boolean
  can_deploy?: boolean
  can_promote?: boolean
  description?: null | string
  icon?: null | string
  label_color?: null | string
  name: string
  slug: string
  sort_order?: null | number
  terminal?: boolean
}

// Plugin Architecture v3 — Integration, plugin, capability, and
// project↔integration edge types (hand-authored; the OpenAPI snapshot
// predates v3). Includes ProjectServiceEdge / ProjectServiceEdgeCreate.
export * from './integrations'

// Newest deployment attempt in an environment, whatever its status --
// mirror of the API's `LatestDeployment`. Only sent when it is *not*
// the attempt serving traffic, so a value always means something
// happened after the current release: a deploy in flight, or a failure.
export interface LatestDeployment {
  committish?: null | string
  deployed_at: string
  // The attempt's provider run, when the node records one.
  run_url?: null | string
  // When the attempt started; `deployed_at` is its last status change.
  started_at?: null | string
  status: DeploymentStatus
  tag?: null | string
}

// Per-plugin outcome returned by the archive / unarchive endpoints, one
// entry per lifecycle plugin assigned to the project. `failed` is the
// case worth surfacing — e.g. a GitHub repo transfer that left the repo
// un-archived. Mirrors the API's `LifecycleInvocation`.
export interface LifecycleInvocation {
  artifacts: Record<string, string>
  message: null | string
  plugin_id: string
  plugin_slug: string
  status: 'failed' | 'ok' | 'skipped'
}
// One row of the ``GET /projects/{id}/lifecycle/preview`` response --
// per-plugin "would the project-type change move my target?" answer
// the UI uses to gate the "Also move repository to ..." opt-in.
export interface LifecyclePreviewEntry {
  current_target: null | RelocationTarget
  next_target: null | RelocationTarget
  plugin_id: string
  plugin_slug: string
  would_relocate: boolean
}

export interface LifecyclePreviewResponse {
  previews: LifecyclePreviewEntry[]
}

export type LinkDefinition = Schemas['LinkDefinitionBlueprintResponse']

export type LinkDefinitionCreate = Schemas['LinkDefinitionCreate']

export interface LinkPresenceScoringPolicy extends ScoringPolicyBase {
  category: 'link_presence'
  link_slug: string
  missing_score?: null | number
  present_score?: null | number
}
export interface LinkPresenceScoringPolicyCreate extends ScoringPolicyCreateBase {
  category: 'link_presence'
  link_slug: string
  missing_score?: null | number
  present_score?: null | number
}
export interface NotCondition {
  not: Condition
}
export interface PendingDeployPullRequest {
  additions: number
  author: string
  deletions: number
  last_deployed_at: string
  merged_at: string
  pr_id: string
  pr_number: number
  project_id: string
  title: string
  url: string
}
export interface PendingDeployResponse {
  data: PendingDeployPullRequest[]
  environments: string[]
  github_identity_missing?: boolean
  since: string
  total?: number
}
export interface PresenceScoringPolicy extends ScoringPolicyBase {
  attribute_name: string
  category: 'presence'
  missing_score?: null | number
  present_score?: null | number
}
export interface PresenceScoringPolicyCreate extends ScoringPolicyCreateBase {
  attribute_name: string
  category: 'presence'
  missing_score?: null | number
  present_score?: null | number
}
// `Project` keeps its hand-written shape: it has UI-only convenience fields
// (`project_type`, `[key: string]: unknown` for blueprint-defined extras) and
// a looser `relationships` shape than the generated `ProjectResponse`.
export interface Project {
  [key: string]: unknown
  archived?: boolean
  archived_at?: null | string
  closed_pr_count?: number
  created_at?: null | string
  current_releases?: Record<string, ReleaseInfo>
  // Per-project override of the project types' deployable / releasable
  // flags; see `resolveDelivery` in `@/lib/delivery`.
  delivery_mode?: DeliveryMode
  description?: null | string
  environments?: Environment[]
  icon?: null | string
  id: string
  identifiers?: Record<string, number | string>
  latest_deployments?: Record<string, LatestDeployment>
  links?: Record<string, string>
  name: string
  open_pr_count?: number
  project_type?: {
    name: string
    organization: {
      name: string
      slug: string
    }
    slug: string
  }
  project_types?: {
    icon?: null | string
    name: string
    organization: {
      name: string
      slug: string
    }
    slug: string
  }[]
  relationships?: {
    environments?: RelationshipLink
    href?: string
    inbound_count?: number
    outbound_count?: number
    team?: RelationshipLink
  }
  score?: null | number
  // Read-only EXISTS_IN connections (integration relationships).
  // Maintained via the project-services endpoints / Integrations panel,
  // not by editing `identifiers`.
  services?: ProjectServiceEdge[]
  slug: string
  // Per-project override of the project types' and organization's
  // version formats; empty inherits them.
  tag_formats?: TagFormat[]
  team: {
    name: string
    organization: {
      name: string
      slug: string
    }
    slug: string
  }
  updated_at?: null | string
  viewer_closed_pr_count?: number
  viewer_open_pr_count?: number
}
// `ProjectCreate` stays hand-written: the generated `ProjectCreate` marks
// `links` and `identifiers` as required because they have server defaults.
export interface ProjectCreate {
  [key: string]: unknown
  description?: null | string
  // Map of environment slug to DEPLOYED_IN edge properties.
  environments?: Record<string, Record<string, unknown>>
  icon?: null | string
  identifiers?: Record<string, number | string>
  links?: Record<string, string>
  name: string
  slug: string
  team_slug: string
}
// Response from DELETE /projects/{id} (post-2.7).  Body carries only
// the per-plugin lifecycle results -- the project node is gone by the
// time the response is built.  Empty ``lifecycle_results`` means the
// delete short-circuited the plugin dispatch
// (``?delete_repository=false``) or the project had no lifecycle
// plugins assigned.
export interface ProjectDeletedResponse {
  lifecycle_results: LifecycleInvocation[]
}

// Response from project create / patch / archive / unarchive: the
// updated project plus the per-plugin lifecycle results.  All four
// endpoints share this shape post-`imbi-api` 2.7 -- the older
// ``ArchiveProjectResponse`` alias is kept above for components still
// referencing it by name.
export interface ProjectMutationResponse extends Project {
  lifecycle_results?: LifecycleInvocation[]
}

export type ProjectType = Schemas['ProjectTypeBlueprintResponse']

// `ProjectTypeCreate` stays hand-written: no generated counterpart — the API
// mounts project-type creation via the generic org scoped endpoint.
export interface ProjectTypeCreate {
  [key: string]: unknown
  deployable?: boolean
  description?: null | string
  icon?: null | string
  name: string
  releasable?: boolean
  slug: string
  tag_formats?: TagFormat[]
}

// Prompt CMS
export type Prompt = Schemas['PromptResponse']
export type PromptCreate = Schemas['PromptCreate']

export type PromptDecisionQuestion =
  | Schemas['ChoiceQuestion']
  | Schemas['NoulQuestion']
  | Schemas['ScoreQuestion']

export type PromptEvalSummary = Schemas['EvalSummary']

export type PromptKind = NonNullable<Prompt['kind']>

export type PromptLabel = Schemas['PromptLabel']

export type PromptMessage = Schemas['PromptMessage']

export type PromptParams = Schemas['PromptParams']

export type PromptRenderRequest = Schemas['RenderRequest']

export type PromptRenderResponse = Schemas['RenderResponse']

export type PromptResolution = Schemas['Resolution']

export type PromptRunRequest = Schemas['RunRequest']

export type PromptRunResponse = Schemas['RunResponse']

export type PromptVariable = Schemas['PromptVariable']

export type PromptVersion = Schemas['PromptVersionResponse']

export type PromptVersionCreate = Schemas['PromptVersionCreate']

export interface PullRequest {
  additions: number
  author: string
  changed_files: number
  created_at: string
  deletions: number
  draft: boolean
  merged: boolean
  merged_at: null | string
  pr_id: string
  pr_number: number
  project_id: string
  reviewers?: PullRequestReviewer[]
  state: string
  title: string
  updated_at: string
  url: string
}

export interface PullRequestListResponse {
  data: PullRequest[]
  project_count: number
  total: number
}

export interface PullRequestReviewer {
  login: string
  state: PullRequestReviewerState
  submitted_at?: null | string
  team?: boolean
}

export type PullRequestReviewerState =
  | 'approved'
  | 'changes_requested'
  | 'commented'
  | 'dismissed'
  | 'requested'

export interface RelationshipCondition {
  relationship: {
    direction: 'outgoing'
    edge: 'DEPENDS_ON'
    quantifier: 'all' | 'any' | 'none'
    where: Condition
  }
}

export type RelationshipLink = Schemas['RelationshipLink']

export interface ReleaseInfo {
  committish?: null | string
  deployed_at: string
  performed_by?: null | string
  tag?: null | string
}

// Where a lifecycle plugin would route the project's external link --
// mirror of the API's ``RelocationTarget``.  The UI compares two
// targets by ``identifier`` to decide whether a hypothetical
// project-type change would actually move the repo (``would_relocate``
// on :type:`LifecyclePreviewEntry`).
export interface RelocationTarget {
  display: null | string
  identifier: string
  link_key: string
}

// Scoring policy types — discriminated union on `category`. See
// imbi-common/scoring/models.py for the canonical shape.
export type ScoringPolicy =
  | AgeScoringPolicy
  | AnalysisResultScoringPolicy
  | AttributeScoringPolicy
  | ConditionScoringPolicy
  | DeploymentStatusScoringPolicy
  | EdgeAttributeScoringPolicy
  | LinkPresenceScoringPolicy
  | PresenceScoringPolicy

export type ScoringPolicyCategory =
  | 'age'
  | 'analysis_result'
  | 'attribute'
  | 'condition'
  | 'deployment_status'
  | 'edge_attribute'
  | 'link_presence'
  | 'presence'

export type ScoringPolicyCreate =
  | AgeScoringPolicyCreate
  | AnalysisResultScoringPolicyCreate
  | AttributeScoringPolicyCreate
  | ConditionScoringPolicyCreate
  | DeploymentStatusScoringPolicyCreate
  | EdgeAttributeScoringPolicyCreate
  | LinkPresenceScoringPolicyCreate
  | PresenceScoringPolicyCreate

// `User` is the UI-side profile shape used by auth/session consumers.
// It does not map cleanly to the backend `UserResponse` (different key set:
// UI tracks `username`/`user_type`; backend exposes `email`-keyed users).
export interface User {
  display_name: string
  email: string
  email_address?: string
  external_id?: string
  groups?: string[]
  user_type: string
  username: string
}

type Schemas = components['schemas']

interface ScoringPolicyBase {
  description?: null | string
  enabled: boolean
  id: string
  name: string
  priority: number
  slug: string
  targets?: string[]
  weight: number
}

interface ScoringPolicyCreateBase {
  category: ScoringPolicyCategory
  description?: null | string
  enabled: boolean
  name: string
  priority: number
  slug: string
  targets: string[]
  weight: number
}

export const OPERATIONS_LOG_ENTRY_TYPES = [
  'Configured',
  'Decommissioned',
  'Deployed',
  'Migrated',
  'Provisioned',
  'Released',
  'Restarted',
  'Rolled Back',
  'Scaled',
  'Upgraded',
] as const

export type AdminSettings = Schemas['AdminSettings']

// `AdminUser` stays hand-written: no generated counterpart — the UI
// composite flattens group/role/org memberships.
export interface AdminUser {
  avatar_url?: null | string
  created_at: string
  display_name: string
  email: string
  email_notifications: boolean
  is_active: boolean
  is_admin: boolean
  is_service_account: boolean
  last_login?: null | string
  organizations?: OrgMembership[]
  roles: Role[]
}

export type AdminUserCreate = Schemas['UserCreate'] & {
  email_notifications?: boolean
  organizations?: { organization_slug: string; role: string }[]
}

// API Key types
// Package governance (SBoM). `Advisory` is a security advisory
// recorded against one component version; the rest back the two
// package reports.
export type Advisory = Schemas['AdvisoryResponse']

// Agents (org-scoped). The prompt CMS owns the model and its
// parameters; an agent names its prompt with `prompt_ref`.
export type Agent = Schemas['AgentResponse']

export type AgentCreate = Schemas['AgentCreate']

// The agent platform configuration of an organization and its plugin
// marketplaces (ADR 0022).
export type AgentMarketplace = Schemas['MarketplaceResponse']

export type AgentPlatformConfig = Schemas['AgentPlatformConfig']

export type AgentPlatformConfigResponse = Schemas['PlatformConfigResponse']

export type AgentPlugin = Schemas['AgentPlugin']

export type AgentSettings = Schemas['AgentSettings-Input']

// A subagent as an agent stores it (by agent id), and as the API
// returns it (with the target agent's details).
export type AgentSubagent = Schemas['AgentSubagent']

export type AgentSubagentRef = Schemas['AgentSubagentRef']

// The Imbi tools that an agent can use, and the configuration of one
// tool. The tool key is `imbi.<name>`; an older key can have another
// prefix.
export type AgentToolCatalog = Schemas['AgentToolCatalog']

export type AgentToolConfig = Schemas['AgentToolConfig']

export type AgentUpdate = Schemas['AgentUpdate']

// Token use and cost of tickets, from ClickHouse.
export type AgentUsage = Schemas['AgentUsage']

export type AgentUsageTotals = Schemas['AgentUsageTotals']

export type AgentVersion = Schemas['AgentVersionResponse']

export type ApiKey = Schemas['APIKeyResponse']

export type ApiKeyCreated = Schemas['APIKeyCreateResponse']

export type AuthProvider = Schemas['AuthProvider']

export type Blueprint = Schemas['Blueprint-Output']

// `BlueprintCreate` stays hand-written: the UI includes an `id`/timestamps
// on read-round-trip shapes.
export interface BlueprintCreate {
  description?: null | string
  edge?: null | string
  enabled?: boolean
  filter?: BlueprintFilter | null
  json_schema: Record<string, unknown>
  kind?: 'node' | 'relationship'
  name: string
  priority?: number
  slug?: string
  source?: null | string
  target?: null | string
  type?: null | string
  version?: number
}

// Blueprint types
export type BlueprintFilter = Schemas['BlueprintFilter']

export type CatalogServer = Schemas['CatalogServer']

// Claude Code settings of an organization or an agent: an allowlist.
export type ClaudeSettings = Schemas['ClaudeSettings']

export type ClaudeSettingsPath = AgentPlatformConfig['enforced'][number]

export type ClientCredential = Schemas['ClientCredentialResponse']

export type ClientCredentialCreate = Schemas['ClientCredentialCreate']

export type ClientCredentialCreated = Schemas['ClientCredentialCreateResponse']

/**
 * Live rolled-up CI status for one commit, read straight from the
 * deployment plugin. Deliberately not the synced `ci_status` carried on
 * commit rows: this is the same call the promote gate makes, so a warning
 * built on it cannot tell the operator a commit is green and then have the
 * promote refused.
 */
export interface CommitCheckStatus {
  ci_status: DeploymentCommitCiStatus
  committish: string
}

export type ComponentNote = Schemas['ComponentNoteResponse']

export type ComponentSearchResponse = Schemas['ComponentSearchResponse']

export type ComponentSearchResult = Schemas['ComponentSearchResult']

export type ComponentStatus = 'deprecated' | 'forbidden'

export type ComponentStatusResponse = Schemas['ComponentStatusResponse']

export type ComponentUsage = Schemas['ComponentUsageResponse']

export type ComponentUsageVersion = Schemas['UsageVersion']

export interface ConfigKeyResponse {
  data_type: string
  key: string
  last_modified: null | string
  secret: boolean
}

export interface ConfigKeyValueResponse extends ConfigKeyResponse {
  value: unknown
}

export interface ConfigPrefixResponse {
  prefix: null | string
}

// `value` is null when the caller cannot read secret values.
export interface ConfigVersionResponse {
  data_type: string
  last_modified: null | string
  modified_by: null | string
  secret: boolean
  value: null | string
  version: string
}

export interface CurrentReleaseEnvironment {
  ci_status: DeploymentCommitCiStatus | null
  current_status: DeploymentStatus | null
  environment: { name: string; slug: string }
  external_run_url: null | string
  last_event_at: null | string
  // Newer attempt than `release`, when one exists; see `LatestDeployment`.
  latest_deployment?: LatestDeployment | null
  // Deployer of the latest event, for display: an Imbi user's display
  // name when resolved, else the raw remote login; null for in-product
  // deploys with no recorded actor.
  performed_by?: null | string
  // Email of the deployer when they resolve to an Imbi user (profile
  // link + Gravatar); null for unresolved remote logins.
  performed_by_email?: null | string
  release: null | Release
}

// A membership in GET /users/me, with the caller's permissions in that
// organization.
export type CurrentUserOrgMembership = Schemas['CurrentUserOrgMembership']

export interface CutReleaseRequest {
  /**
   * Operator acknowledgement that `committish` has a failing CI run.
   * Without it the API refuses the cut with a 409; with it the release
   * proceeds and the override is recorded.
   */
  acknowledge_ci_failure?: boolean
  committish: string
  prerelease?: boolean
  release_name?: null | string
  release_notes_markdown?: null | string
  tag: string
}

export interface CutReleaseResponse {
  artifact_run_id?: null | string
  artifact_run_url?: null | string
  committish: string
  // Set when the project has a Release workflow configured: the tag and
  // the remote Release do not exist yet — the dispatched build creates
  // them — so `release_url` is null and the cut is *not* synchronous.
  phase?: 'building' | null
  recorded: boolean
  release_url: null | string
  tag: string
  warning?: null | string
  watched?: boolean
}

// Dashboard system-health types. DatastoreStatus / ServiceStatus live in
// their own alphabetical slots for module sort.
export type DashboardMetrics = Schemas['DashboardMetrics']

export type DashboardStatus = Schemas['DashboardStatus']

export type DatastoreStatus = Schemas['DatastoreStatus']

export type DefaultAIModel = Schemas['DefaultAIModel']

export type DeploymentAction = 'deploy' | 'redeploy'

export interface DeploymentCommit {
  author?: null | string
  authored_at?: null | string
  ci_status: DeploymentCommitCiStatus
  /** Per-commit drift verdict; `null`/absent means CI never answered,
   *  which readers fail closed on (rendered as drifted). */
  drift_detected?: boolean | null
  is_head: boolean
  message: string
  pr_number?: null | number
  sha: string
  short_sha: string
  /** Name of the tag pointing directly at this commit, if any. */
  tag?: null | string
  url?: null | string
}

export type DeploymentCommitCiStatus = 'fail' | 'pass' | 'unknown' | 'warn'

export interface DeploymentCompareResult {
  additions: number
  ahead: number
  base_sha: string
  behind: number
  commits: DeploymentCommit[]
  deletions: number
  files_changed: number
  head_sha: string
  pr_numbers: number[]
}

// Per-day deploy counts of an org, by environment, most deploys first.
export type DeploymentMetrics = Schemas['DeploymentMetrics']

export interface DeploymentPromoteRequest {
  /** See {@link CutReleaseRequest.acknowledge_ci_failure}. */
  acknowledge_ci_failure?: boolean
  action: 'promote'
  from_committish: string
  from_environment: string
  prerelease?: boolean
  release_name?: null | string
  release_notes_markdown?: string
  tag: string
  to_environment: string
}

// Deployment plugin shapes (mirrors imbi_common.plugins.base).
export interface DeploymentRun {
  completed_at?: null | string
  run_id: string
  run_url?: null | string
  started_at?: null | string
  status: DeploymentRunStatus
}

export type DeploymentRunStatus =
  | 'cancelled'
  | 'failure'
  | 'in_progress'
  | 'queued'
  | 'success'
  | 'unknown'

// Releases
export type DeploymentStatus =
  | 'failed'
  | 'in_progress'
  | 'pending'
  | 'rolled_back'
  | 'success'

export interface DeploymentStatusScoringPolicy extends ScoringPolicyBase {
  category: 'deployment_status'
  environment_slug: string
  status_score_map?: null | Record<string, number>
}

export interface DeploymentStatusScoringPolicyCreate extends ScoringPolicyCreateBase {
  category: 'deployment_status'
  environment_slug: string
  status_score_map?: Record<string, number>
}

export interface DeploymentTriggerRequest {
  /**
   * See {@link CutReleaseRequest.acknowledge_ci_failure}. A rollback is a
   * `redeploy` and is gated the same way — the API asks about the ref
   * being shipped, not about why it is being shipped.
   */
  acknowledge_ci_failure?: boolean
  action: DeploymentAction
  committish: string
  environment: string
  inputs?: null | Record<string, string>
  ref_label?: null | string
}

export interface DeploymentTriggerResponse {
  artifact_run_id?: null | string
  artifact_run_url?: null | string
  // Set only when the project has a Release workflow configured. On
  // that path the dispatched build owns the tag and the remote
  // Release, so `run` is not a live rollout and there is nothing to
  // poll at /runs/{id} yet — follow /deployments/promote-status
  // instead until it reports `deploying`.
  phase?: 'building' | null
  plugin_id: string
  plugin_slug: string
  recorded: boolean
  release_url?: null | string
  run: DeploymentRun
  tag?: null | string
  // Human-readable narrative for any non-fatal failure encountered
  // while running the per-environment promote steps (e.g. the
  // GitHub Deployments POST returned 422 because the repo's
  // ``on: deployment`` workflow isn't wired up yet). The promote
  // itself still records a DeploymentEvent; the UI surfaces this as
  // an amber inline note.
  warning?: null | string
  // False when the build was dispatched but no watcher could be
  // queued — the build runs, but Imbi will not finish the promote.
  watched?: boolean
}

export type Document = Schemas['DocumentResponse']

// Aggregate read analytics for one document. Headline counts cover
// human (`web`) reads only unless the request asked for another
// surface; `by_surface` always reports every surface so agent traffic
// stays visible without being mixed into the human numbers.
// `identities_visible` governs whether the caller may load the per-reader
// list; it is driven by the `document:analytics:read_identities` permission
// and the org's `document_analytics_identities` setting.
export type DocumentAnalytics = Schemas['DocumentAnalyticsResponse']

// The vertex a document is attached to. `id` is the project id, the
// project-type slug, or the user email depending on `kind`; `team` and
// `project_types` are only populated for projects.
export type DocumentAttachment = Schemas['AttachmentRef']

export type DocumentCreate = Schemas['DocumentCreate']

// Who currently holds an advisory editing marker on a document.
export type DocumentEditorsResponse = Schemas['DocumentEditorsResponse']

export type DocumentLiker = Schemas['LikerRef']

export type DocumentLikerListResponse = CollectionResponse<DocumentLiker>

export type DocumentLikeState = Schemas['LikeStateResponse']

export type DocumentListResponse = CollectionResponse<Document>

// `max_scroll_pct` is the deepest point this reader reached across their
// sessions. With `engaged_seconds` it separates a skim from a finished read.
export type DocumentReader = Schemas['ReaderRef']

export type DocumentReaderListResponse = CollectionResponse<DocumentReader>

// One heartbeat from a reading client. `engaged_ms` is the delta since
// the previous beat, not a running total: deltas keep every beat
// independent, so a dropped beat costs one interval instead of
// corrupting the session total.
export type DocumentReadEvent = Schemas['ReadEvent']

export type DocumentReadSummary = Schemas['DocumentReadSummary']

export type DocumentReadSummaryResponse =
  CollectionResponse<DocumentReadSummary>

export type DocumentSurfaceCount = Schemas['SurfaceCount']

export type DocumentTemplate = Schemas['DocumentTemplateResponse']

// `DocumentTemplateCreate` stays hand-written: openapi-typescript treats a
// schema default as a guarantee the field is present, which holds for a
// response but not for a request body -- `type` defaults to 'project'
// server-side and the form deliberately never sends it.
export interface DocumentTemplateCreate {
  content?: string
  description?: null | string
  icon?: null | string
  name: string
  project_type_slugs?: string[]
  slug: string
  sort_order?: number
  tags?: string[]
  title?: null | string
  type?: DocumentTemplateType
}

// Which attachment contexts may use a template: 'project', 'user',
// 'project_type', 'agent', and 'initiative' restrict the template to documents
// attached to that vertex kind; 'global' applies everywhere.
export type DocumentTemplateType = Schemas['DocumentTemplateResponse']['type']

export type DocumentTrendPoint = Schemas['TrendPoint']

// Full snapshot of a single document version.
export type DocumentVersion = Schemas['DocumentVersionResponse']

// One entry in a document's version history (metadata only).
export type DocumentVersionInfo = Schemas['DocumentVersionInfo']

export type DocumentVersionListResponse =
  CollectionResponse<DocumentVersionInfo>

export interface DraftReleaseNotesRequest {
  base_sha: string
  head_sha: string
  last_tag?: null | string
  /** Replace the saved draft instead of reading it. */
  regenerate?: boolean
}

export interface DraftReleaseNotesResponse {
  bump: SemverBump
  commits_considered: number
  degraded: boolean
  degraded_reason?: Schemas['DraftReleaseNotesResponse']['degraded_reason']
  notes_markdown: string
  reasoning: string
  version: string
}

/**
 * Types for the admin graph query workbench. Matches the backend contract:
 *   POST /admin/graph/query
 *   GET  /admin/graph/schema
 */
export interface GraphQueryCard {
  collapsed: boolean
  elapsedMs?: number
  error?: GraphQueryError
  id: string
  query: string
  result?: GraphQueryResult
  startedAt: number
  status: 'error' | 'success'
  tab: GraphQueryCardTab
}

export type GraphQueryCardTab = 'graph' | 'raw' | 'table'

export type GraphQueryCell =
  | boolean
  | GraphQueryCellEdge
  | GraphQueryCellNode
  | null
  | number
  | Record<string, unknown>
  | string
  | unknown[]

export interface GraphQueryCellEdge {
  _kind: 'edge'
  id: string
  properties: Record<string, unknown>
  type: string
}

/**
 * Cell discriminators returned inside `rows` when a cell is itself a node or
 * edge.  Anything else is left as-is and rendered as JSON.
 */
export interface GraphQueryCellNode {
  _kind: 'node'
  id: string
  labels: string[]
  properties: Record<string, unknown>
}

export interface GraphQueryEdge {
  end: string
  id: string
  properties: Record<string, unknown>
  start: string
  type: string
}

export interface GraphQueryError {
  code?: string
  column?: number
  hint?: string
  line?: number
  message: string
}

export interface GraphQueryErrorEnvelope {
  error: GraphQueryError
}

export interface GraphQueryHistoryEntry {
  executedAt: number
  query: string
}

/**
 * A node, edge, or table row selected in a result card and shown in the
 * detail drawer as a flat list of key/value pairs.
 */
export interface GraphQueryInspection {
  entries: Array<[string, unknown]>
  heading: string
  id?: string
  kind: 'edge' | 'node' | 'row'
}

export interface GraphQueryNode {
  id: string
  labels: string[]
  properties: Record<string, unknown>
}

export interface GraphQueryResult {
  columns: string[]
  edges: GraphQueryEdge[]
  elapsed_ms: number
  nodes: GraphQueryNode[]
  rows: Array<Record<string, GraphQueryCell>>
}

export interface GraphSchema {
  edge_types: Array<{ count: number; type: string }>
  node_labels: Array<{ count: number; label: string }>
  property_keys: string[]
}

// A runner pool and its runners that are not offline (ADR 0022).
export type HarnessPool = Schemas['PoolResponse']

export type HarnessRunner = Schemas['RunnerResponse']

export interface IdentityConnectionPollResponse {
  return_to?: null | string
  status: 'complete' | 'pending'
}

export interface IdentityConnectionResponse {
  expires_at: null | string
  id: string
  integration_id: string
  integration_name: null | string
  integration_slug: string
  last_used_at: null | string
  metadata: Record<string, unknown>
  // Slug of the plugin backing the integration; for plugin-level joins.
  plugin: null | string
  scopes: string[]
  status: IdentityConnectionStatus
  subject: string
}

export interface IdentityConnectionStartRequest {
  return_to?: null | string
  scopes?: null | string[]
}

export interface IdentityConnectionStartResponse {
  authorization_url: string
  polling: IdentityPollingDescriptor | null
  state: string
}

export type IdentityConnectionStatus = 'active' | 'expired' | 'revoked'

export interface IdentityPollingDescriptor {
  expires_in: number
  interval: number
  user_code: string
  verification_uri: string
  verification_uri_complete: null | string
}

export type IggyTopic = Schemas['IggyTopic']

export type IggyTopics = Schemas['IggyTopics']

// Mirrors imbi_common.plugins.IncidentResult / IncidentView, returned by
// GET /organizations/{org}/projects/{id}/incidents/.
export interface IncidentResult {
  incidents: IncidentView[]
  next_cursor: null | string
  total: null | number
}

export interface IncidentView {
  created_at: string
  id: string
  resolved_at?: null | string
  service?: null | string
  status: string
  title: string
  urgency?: null | string
  url: string
}

export type Initiative = Schemas['Initiative']
export type InitiativeCoverage = Schemas['InitiativeCoverage']
export type InitiativeEvent = Schemas['InitiativeEvent']

export type InitiativeNumbers = Schemas['InitiativeNumbers']
export type InitiativeProposal = Schemas['InitiativeProposal']

export type InitiativeStage = Schemas['InitiativeStage']
export type InitiativeWrite = Schemas['InitiativeWrite']

export type InviteResult = Schemas['InviteResult']

export type ListedTicketLink = Schemas['ListedTicketLink']

// Admin local-auth (password login) toggle.
export type LocalAuthConfig = Schemas['LocalAuthRead']

export interface LogEntryResponse {
  level: null | string
  message: string
  raw: Record<string, unknown>
  service?: null | string
  timestamp: string
}

export interface LogHistogramBucket {
  count: number
  levels: Record<string, number>
  timestamp: string
}

export interface LoginRequest {
  email: string
  // TOTP or backup code; the API asks for it when MFA is on.
  mfa_code?: string
  password: string
}

export interface LogResultResponse {
  entries: LogEntryResponse[]
  next_cursor: null | string
  total: null | number
}

export type LogSourceResponse = Schemas['LogSourceResponse']

// `ignored_tools` and `extra_headers` are restored to required: the API
// declares them with `default_factory`, which Pydantic does not emit as a
// schema `default`, so the generated type calls them optional even though
// every response carries them.
export type MCPServer = Schemas['MCPServerResponse'] & {
  extra_headers: Record<string, string>
  ignored_tools: string[]
}

export type MCPServerAuthType = Schemas['MCPServerResponse']['auth_type']

// `MCPServerCreate` and `MCPServerTestConfig` stay hand-written for the same
// reason as `DocumentTemplateCreate`: openapi-typescript reads a schema
// default as a guarantee the field is present, so the generated request
// bodies demand auth_type / enabled / timeout / verify_ssl (and, for the
// test config, name and slug) that the server defaults and the admin forms
// do not send.
export interface MCPServerCreate {
  auth_type?: MCPServerAuthType
  description?: null | string
  enabled?: boolean
  extra_headers?: Record<string, string>
  icon?: null | string
  ignored_tools?: string[]
  name: string
  oauth_client_id?: null | string
  oauth_client_secret?: null | string
  oauth_client_secret_ref?: null | string
  oauth_scope?: null | string
  oauth_token_url?: null | string
  slug: string
  static_header?: null | string
  static_value?: null | string
  static_value_ref?: null | string
  timeout?: number
  tool_prefix?: null | string
  url: string
  verify_ssl?: boolean
}

export type MCPServerStatus = Schemas['MCPServerResponse']['status']

// Body for POST /mcp-servers/test (test an unsaved config). name/slug are
// optional server-side; the URL and auth fields are what matter.
export type MCPServerTestConfig = Omit<MCPServerCreate, 'name' | 'slug'> & {
  name?: string
  slug?: string
}

export type MCPServerTestResult = Schemas['MCPServerTestResult']

export type MCPServerUpdate = Schemas['MCPServerUpdate']

export type MemberInvite = Schemas['MemberInvite']

export type MergeCheck = Schemas['MergeCheck']

export type MfaSetup = Schemas['MFASetupResponse']

export interface MfaStatus {
  backup_codes_remaining: number
  enabled: boolean
  has_password: boolean
}

export type OperationsLogEntryType = (typeof OPERATIONS_LOG_ENTRY_TYPES)[number]

export interface OperationsLogFilters {
  entry_type?: OperationsLogEntryType
  environment_slug?: string
  has_environment?: boolean
  performed_by?: string
  project_slug?: string
  since?: string
  ticket_slug?: string
  until?: string
}

// Raw record returned by the /organizations/{org_slug}/operations-log/ API.
// `plugin_slug` is augmented here pending an openapi snapshot refresh against
// the upstream `imbi-api` change — the backend already returns it.
export type OperationsLogRecord = Schemas['OperationLogResponse'] & {
  plugin_slug?: string
}

// Organization types
export type Organization = Schemas['OrganizationBlueprintResponse']

// `OrganizationCreate` stays hand-written: the generated
// `OrganizationRequest` requires `updated_at`/`description`/`icon` be
// present (nullable), which the UI create form doesn't send.
export interface OrganizationCreate {
  description?: null | string
  field_groups?: Schemas['FieldGroup'][]
  icon?: null | string
  name: string
  slack_team_id?: null | string
  slug: string
  timezone?: string
}

export type OrganizationMember = Schemas['OrganizationMember']

export type OrgMembership = Schemas['OrgMembership']

export type PackageEnvironmentChip = Schemas['EnvironmentChip']

// JSON Patch operation (RFC 6902)
export type PatchOperation = Schemas['PatchOperation']

// Admin User Management Types (matching API schema)
export type Permission = Schemas['Permission']

export interface PluginAssignmentResponse {
  default: boolean
  identity_plugin_id?: null | string
  /** The Integration slug, which routes take as `source`. */
  integration_slug?: null | string
  label: string
  options: Record<string, unknown>
  plugin_id: string
  plugin_slug: string
  plugin_type: PluginType
  // Parent integration so the UI can show which integration
  // powers the tab.
  service_icon?: null | string
  service_name?: null | string
  source: 'merged' | 'project' | 'project_type'
  supports_deployment_sync?: boolean
  supports_histogram?: boolean
  supports_history?: boolean
  supports_lifecycle_sync?: boolean
}

// A materialized edge from /edges/{rel_type}.
export interface PluginEdge {
  properties: Record<string, unknown>
  rel_type: string
  target: PluginEntity
  target_label: string
}

export interface PluginEdgeLabel {
  from_labels: string[]
  name: string
  properties?: Record<string, string>
  to_labels: string[]
}

export interface PluginEdgePut {
  properties?: Record<string, unknown>
  target_id: string
  target_label: string
}

// Generic plugin entity (a graph node declared by a plugin's
// vertex_labels manifest entry).  Shape varies per plugin model_ref;
// the host returns whatever Pydantic.model_dump() produced.
export type PluginEntity = Record<string, unknown> & { id: string }

export interface PluginEntityCreate {
  [key: string]: unknown
}
export interface PluginOptionDef {
  choices?: null | string[]
  default?: boolean | null | number | string
  description: null | string
  label: string
  name: string
  required: boolean
  type: 'boolean' | 'integer' | 'mapping' | 'secret' | 'string'
}
// A plugin assignment is keyed by the plugin's type. Mirrors
// imbi_common.plugins.PluginType (the full manifest set).
export type PluginType =
  | 'analysis'
  | 'configuration'
  | 'deployment'
  | 'errors'
  | 'identity'
  | 'incidents'
  | 'lifecycle'
  | 'logs'
  | 'webhook'

export interface PluginVertexLabel {
  // Resolved (override-or-manifest) operator-facing display fields.
  description?: null | string
  display_name?: null | string
  indexes?: { fields: string[]; unique: boolean }[]
  model_ref: string
  name: string
  nav_label?: null | string
  // Operator-set values for the override fields (null/missing = inherit
  // from the manifest default).
  overrides?: {
    description?: null | string
    display_name?: null | string
    nav_label?: null | string
  }
}

export type PMAgent = Schemas['PMAgent']

export type PMMessage = Schemas['PMMessage']
export type PoolShares = Schemas['PoolShares']

// `deprecated` is surfaced on the neighbour summary by the relationships
// endpoint so the UI can flag deprecated dependencies.
export type ProblemPackageRow = Schemas['ProblemPackageRow']
export type ProblemPackagesResponse = Schemas['ProblemPackagesResponse']

export type ProjectGraphResponse = Schemas['ProjectGraphResponse']

export type ProjectRelationship = Schemas['ProjectRelationship']

export type ProjectRelationshipsResponse =
  Schemas['ProjectRelationshipsResponse']

export type ProposalAction = Schemas['ProposalAction']
export type ProposalCounts = Schemas['ProposalCounts']
export type ProposalFilters = NonNullable<
  operations['count_initiative_proposals_api_organizations__org_slug__initiatives__key__proposals_counts_get']['parameters']['query']
>

// Releases tab (build-and-release-only projects). Commit/tag data is read
// from ClickHouse; release notes come from the graph Release nodes.
export interface RecentCommit {
  author?: null | string
  /** Imbi user email the author resolves to via identity attribution. */
  author_email?: null | string
  authored_at: string
  ci_status: DeploymentCommitCiStatus
  /** Per-commit drift verdict; `null`/absent means CI never answered,
   *  which readers fail closed on (rendered as drifted). */
  drift_detected?: boolean | null
  message: string
  sha: string
  short_sha: string
  /** Name of the tag pointing directly at this commit, if any. */
  tag?: null | string
  url?: null | string
}
export interface Release {
  committish: string
  created_at: string
  created_by: string
  description?: null | string
  id: string
  links: ReleaseLink[]
  project_id: string
  tag?: null | string
  title: string
  updated_at?: null | string
}
export interface ReleaseBlocker {
  created_at?: null | string
  created_by?: null | string
  description: string
  /** Handle an outside process files its blocker under, so it can find
   * and resolve the same one later. */
  external_ref?: null | string
  id: string
  resolution_note?: null | string
  resolved_at?: null | string
  resolved_by?: null | string
  status: 'open' | 'resolved'
  type: BlockerType
}
export interface ReleaseBlockerCreateRequest {
  description: string
  external_ref?: null | string
  type: BlockerType
}

export interface ReleaseBlockRequest {
  reason: string
}

export interface ReleaseBlockResponse {
  blocked: boolean
  blocked_at?: null | string
  blocked_by?: null | string
  blocked_reason?: null | string
  tag: string
}

/**
 * A release's CI status, which has one state a commit's does not:
 * `not_applicable`, for a project with no environments and therefore no
 * synced deployment history to read a status from. `unknown` there
 * claimed a question had been asked and come back empty when nothing had
 * been asked at all, which is what made a green build look unverified
 * (#211).
 */
export type ReleaseCiStatus = 'not_applicable' | DeploymentCommitCiStatus
export interface ReleaseDependenciesResponse {
  components: ReleaseDependencyComponent[]
  release_id: string
}

export interface ReleaseDependencyComponent {
  description?: null | string
  ecosystem: string
  groups: string[]
  hashes: Record<string, string>
  identifiers: ReleaseDependencyIdentifier[]
  license?: null | string
  name: string
  purl_name: string
  scope?: null | ReleaseDependencyScope
  supplier?: null | string
  version: string
}

export interface ReleaseDependencyIdentifier {
  kind: string
  value: string
}

export type ReleaseDependencyScope = 'excluded' | 'optional' | 'required'

export interface ReleaseDrift {
  commits: RecentCommit[]
  commits_since_tag: number
  head_sha: null | string
  latest_tag: null | string
  latest_tag_at: null | string
  latest_tag_sha: null | string
  suggested_bump: SemverBump
  suggested_tag: string
}

export interface ReleaseHistoryEntry {
  author?: null | string
  /** Imbi user email of the release author (the resolved `created_by`). */
  author_email?: null | string
  /** Blocked releases are refused by deploy and promote with a 409. */
  blocked?: boolean
  blocked_at?: null | string
  blocked_by?: null | string
  blocked_reason?: null | string
  /** Every open blocker on the release; the `blocked_*` fields above
   * mirror the newest of them. */
  blockers?: ReleaseBlocker[]
  /**
   * Set when an operator cut this release over a *failing* CI run and
   * acknowledged it. `ci_status` below is the commit's state right now;
   * these record what was known, and decided, at promote time — the two
   * diverge once a re-run turns the commit green after the fact.
   */
  ci_override_at?: null | string
  ci_override_by?: null | string
  ci_status: ReleaseCiStatus
  /**
   * CI's drift verdict for the release's own commit, ingested from git
   * notes on `refs/notes/imbi-drift`. `null` means no note has been
   * seen yet — notes arrive asynchronously on a separate ref.
   */
  drift_detected?: boolean | null
  notes_markdown?: null | string
  package_url?: null | string
  published_at?: null | string
  release_url?: null | string
  sha: string
  short_sha: string
  tag: string
  /**
   * `false` when Imbi holds a Release record for the tag but the tag has
   * not been synced from the repository: a release still being cut or one
   * whose build failed before the tag was pushed. Its `sha` is the
   * record's committish and it has no `tag_url`.
   */
  tag_synced?: boolean
  tag_url?: null | string
  title?: null | string
}

export interface ReleaseLink {
  label?: null | string
  type: string
  url: string
}

// `Role`/`RoleDetail`/`RoleCreate` stay hand-written: the generated
// `Role-Output` is a single flat shape, while the UI separates a summary
// (`Role`) from the detailed (`RoleDetail`) and create (`RoleCreate`) forms.
export interface Role {
  description?: null | string
  name: string
  platform?: boolean
  slug: string
  updated_at?: null | string
}

export interface RoleCreate {
  description?: null | string
  name: string
  priority?: number
  slug: string
}

export interface RoleDetail extends Role {
  is_system: boolean
  parent_role?: null | Role
  permissions: Permission[]
  priority: number
}
// `RoleUser` stays hand-written: no generated counterpart (the
// /roles/{slug}/users endpoint returns a flattened user projection).
export interface RoleUser {
  avatar_url?: null | string
  created_at: string
  display_name: string
  email: string
  is_active: boolean
  is_admin: boolean
  is_service_account: boolean
  last_login?: null | string
}
// `SchemaProperty` is UI-only — a form-builder projection derived from a
// JSON Schema property descriptor.
export interface SchemaProperty {
  colorAge?: Record<string, string>
  colorMap?: Record<string, string>
  colorRange?: Record<string, string>
  defaultValue?: string
  description?: string
  // Human-readable display transform applied to the rendered value
  // (serialized as `x-display.format`; see DISPLAY_FORMATS).
  displayFormat?: string
  editable?: boolean
  enumValues?: string[]
  format?: string
  iconAge?: Record<string, string>
  iconMap?: Record<string, string>
  iconRange?: Record<string, string>
  id: string
  itemsEnumValues?: string[]
  itemsFormat?: string
  itemsPattern?: string
  itemsType?: 'boolean' | 'integer' | 'number' | 'string'
  maximum?: number
  maxLength?: number
  minimum?: number
  minLength?: number
  multipleOf?: number
  name: string
  pattern?: string
  required: boolean
  // `x-ui.summary`: a Ticket custom field whose value shows on ticket rows.
  summary?: boolean
  type: 'array' | 'boolean' | 'integer' | 'number' | 'object' | 'string'
  // `x-ui` keys that the editor has no control for (for example `group`,
  // `order`, `required`). Kept so that a save does not remove them.
  xUiExtra?: Record<string, unknown>
}

export type SemverBump = 'major' | 'minor' | 'patch'

// Service Account types
export type ServiceAccount = Schemas['ServiceAccountResponse']

// A service account is made in the selected organization, which owns it.
export type ServiceAccountCreate = Schemas['OrgServiceAccountCreate']

// Part of the dashboard system-health types; see DashboardStatus.
export type ServiceStatus = Schemas['ServiceStatus']

export type Tag = Schemas['TagResponse']

// A named release/deploy tag-format policy. Mirrors `imbi_common.models.
// TagFormat`; carried as a list on both organizations and project types.
export type TagFormat = Schemas['TagFormat']

export type TagRef = Schemas['TagRef']

export type TaskHighlight = Schemas['TaskHighlight']

// Team types
export type Team = Schemas['TeamBlueprintResponse']

// `TeamCreate` stays hand-written (same reason as `OrganizationCreate`).
export interface TeamCreate {
  [key: string]: unknown
  description?: null | string
  icon?: null | string
  name: string
  slack_channel?: null | string
  slug: string
}

export type TeamKey = Schemas['TeamKey']

// `TeamMember` has no generated counterpart.
export interface TeamMember {
  avatar_url?: null | string
  created_at: string
  display_name: string
  email: string
  is_active: boolean
  is_admin: boolean
  is_service_account: boolean
  last_login?: null | string
}

// Mirror of the backend `TeamMembership` model returned on
// GET /users/me. Lets the UI offer membership-scoped filters (e.g. the
// "My Teams" toggle on the projects list) without extra requests.
export interface TeamMembership {
  organization_slug: string
  team_name: string
  team_slug: string
}

export type TeamReviewQueue = Schemas['TeamReviewQueue']

// Tickets (ADR 0020, ADR 0028): the work of one agent, its event log, and the
// requests that wait on a person.
export type Ticket = Schemas['AgentTaskResponse']

export type TicketAttachment = Schemas['TicketAttachment']

export type TicketCounts = Schemas['AgentTaskCounts']

export type TicketCreate = Schemas['AgentTaskCreate']

export type TicketDecision = Schemas['TicketDecision']

export type TicketDetail = Schemas['AgentTaskDetail']

export type TicketEvent = Schemas['AgentTaskEventResponse']

export type TicketFilterable = Schemas['FilterableAttribute']

export type TicketHandOff = Omit<Schemas['TicketHandOff'], 'only_unassigned'> &
  Partial<Pick<Schemas['TicketHandOff'], 'only_unassigned'>>

export type TicketLabel = Schemas['TicketLabelCount']

export type TicketLink = Schemas['TicketLink']

export type TicketLinkSet = Schemas['TicketLinkSet']

export type TicketListItem = Schemas['AgentTaskListItem']

export type TicketOverride = Schemas['TicketOverride']

export type TicketPosition = Schemas['AgentTaskPosition']

// The tasks related to a task, and the projects it touches (F13).
export type TicketProject = Schemas['AssociatedProject']

export type TicketRelated = Schemas['RelatedTask']

export type TicketRelations = Schemas['AgentTaskRelations']

export type TicketReopen = Schemas['TicketReopen']

export type TicketResolve = Schemas['AgentTaskRequestResolve']

export type TicketRetry = Schemas['AgentTaskRetry']

export type TicketsMoved = Schemas['TicketsMoved']

export type TicketStatus = Ticket['status']

export type TicketStatusSet = Schemas['TicketStatusSet']

export type TicketSubject = Schemas['TicketSubjectResponse']

// The value of a summary field of a ticket, which ticket rows show.
export type TicketSummaryField = Schemas['SummaryField']

// The To do list of the caller: the tickets that wait on them, in order.
export type TicketTodo = Schemas['TodoResponse']
export type TicketTodoItem = Schemas['TodoTicket']

export type TicketType = Ticket['type']

// A unit of work in the run view of the ticket list: a workflow run and
// its tickets, or a ticket without a run and its descendants.
export type TicketUnit = Schemas['TicketUnit']

export type TicketUnitItem = Schemas['TicketUnitItem']

/** Only the fields sent change. */
export type TicketUpdate = Partial<Schemas['TicketUpdate']>

export type TicketWaiting = Schemas['AgentTaskWaiting']

export type TodoProposal = Schemas['TodoProposal']

export type TokenResponse = Schemas['TokenResponse']

// Upload types
export type Upload = Schemas['UploadResponse']

export interface UseAuthReturn {
  error: Error | null
  isAuthenticated: boolean
  isLoading: boolean
  login: (credentials: LoginRequest) => Promise<void>
  loginWithOAuth: (providerId: string) => void
  logout: () => Promise<void>
  refreshToken: () => Promise<void>
  user: null | UserResponse
}

// `UserResponse` stays hand-written: it's a UI-side extension of `User`
// (inherits `username`, `user_type`, etc.). `permissions`, `is_admin`,
// `organizations`, and `teams` are populated by GET /users/me (the backend's
// CurrentUserResponse); other optional fields (`groups`, `roles`) are not
// yet exposed by the API.
export interface UserResponse extends User {
  avatar_url?: null | string
  created_at?: string
  groups?: string[]
  is_active?: boolean
  is_admin?: boolean
  is_service_account?: boolean
  last_login?: null | string
  organizations?: CurrentUserOrgMembership[]
  permissions?: string[]
  roles?: string[]
  teams?: TeamMembership[]
  updated_at?: string
}

export type Webhook = Schemas['WebhookResponse']

export type WebhookCreate = Schemas['WebhookCreate']

// Webhook types
export type WebhookRule = Schemas['WebhookRuleResponse']

export type WebhookSignature = Schemas['WebhookSignature']

export type WorkNext = Schemas['WorkNextResponse']
