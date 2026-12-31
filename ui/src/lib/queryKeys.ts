/**
 * Centralized React Query keys for plugin-related queries.
 *
 * Inline construction drifts: a typo in one invalidate site silently
 * breaks the other.  Use these builders instead of literals.
 */
export const queryKeys = {
  adminAuthProviders: () => ['admin', 'auth-providers'] as const,
  adminLocalAuth: () => ['admin', 'local-auth'] as const,
  adminPlugin: (slug: string) => ['admin-plugin', slug] as const,
  adminPlugins: () => ['admin-plugins'] as const,
  // Nested under `agents` so a list invalidation refreshes it.
  agentDelegators: (orgSlug: string, agentId: string) =>
    ['agents', orgSlug, { subagent: agentId }] as const,
  agentMarketplaces: (orgSlug: string) =>
    ['agentMarketplaces', orgSlug] as const,
  agentPlatformConfig: (orgSlug: string) =>
    ['agentPlatformConfig', orgSlug] as const,
  agents: (orgSlug: string) => ['agents', orgSlug] as const,
  agentToolCatalog: (orgSlug: string) => ['agentToolCatalog', orgSlug] as const,
  agentUsage: (orgSlug: string, params: object) =>
    ['agentUsage', orgSlug, params] as const,
  agentVersions: (orgSlug: string, slug: string) =>
    ['agentVersions', orgSlug, slug] as const,
  aiModels: (orgSlug: string) => ['ai-models', orgSlug] as const,
  aiProviders: (orgSlug: string) => ['ai-providers', orgSlug] as const,
  anchorEdges: (
    kind: string,
    orgSlug: string,
    anchorSlug: string,
    relType: string,
  ) => ['anchor-edges', kind, orgSlug, anchorSlug, relType] as const,
  // Package governance. Keyed off the component-release id (not the
  // purl) because that is what the mutations address, so a note or
  // advisory write invalidates exactly the version it touched.
  componentAdvisories: (orgSlug: string, componentReleaseId: string) =>
    ['componentAdvisories', orgSlug, componentReleaseId] as const,
  componentNotes: (orgSlug: string, componentReleaseId: string) =>
    ['componentNotes', orgSlug, componentReleaseId] as const,
  componentSearch: (orgSlug: string, q: string, ecosystem: string) =>
    ['componentSearch', orgSlug, q, ecosystem] as const,
  componentUsage: (orgSlug: string, componentId: string) =>
    ['componentUsage', orgSlug, componentId] as const,
  defaultAIModel: (orgSlug: string, teamSlug?: string) =>
    ['defaultAIModel', orgSlug, teamSlug ?? null] as const,
  documentAnalytics: (orgSlug: string, documentId: string, trendDays = 0) =>
    ['documentAnalytics', orgSlug, documentId, trendDays] as const,
  documentEditors: (orgSlug: string, documentId: string) =>
    ['documentEditors', orgSlug, documentId] as const,
  documentLikers: (orgSlug: string, documentId: string) =>
    ['documentLikers', orgSlug, documentId] as const,
  documentReaders: (orgSlug: string, documentId: string) =>
    ['documentReaders', orgSlug, documentId] as const,
  documentVersion: (orgSlug: string, documentId: string, version: number) =>
    ['documentVersion', orgSlug, documentId, version] as const,
  documentVersions: (orgSlug: string, documentId: string) =>
    ['documentVersions', orgSlug, documentId] as const,
  egressDestinationChanges: (orgSlug: string, slug: string) =>
    ['egressDestinationChanges', orgSlug, slug] as const,
  egressDestinationChangesAll: () => ['egressDestinationChanges'] as const,
  egressDestinations: (orgSlug: string) =>
    ['egressDestinations', orgSlug] as const,
  egressDestinationsAll: () => ['egressDestinations'] as const,
  egressSyncStatus: () => ['egressSyncStatus'] as const,
  environments: (orgSlug: string) => ['environments', orgSlug] as const,
  harnessPools: (orgSlug: string) => ['harnessPools', orgSlug] as const,
  identityPlugins: (orgSlug: string) => ['identity-plugins', orgSlug] as const,
  // Without a key: every initiative of the org. Also the prefix of the
  // list, of one initiative, and of its events.
  initiatives: (orgSlug: string, ...rest: string[]) =>
    ['initiatives', orgSlug, ...rest] as const,
  integration: (orgSlug: string, slug: string) =>
    ['integration', orgSlug, slug] as const,
  integrations: (orgSlug: string) => ['integrations', orgSlug] as const,
  // Global (org-less) login providers managed on the Auth Providers screen.
  loginProviders: () => ['login-providers'] as const,
  logSources: (orgSlug: string) => ['logSources', orgSlug] as const,
  mcpServers: (orgSlug?: string) => ['mcp-servers', orgSlug] as const,
  // Without a key: all memory of the org. Also the prefix of a folder,
  // a file and its revisions.
  memory: (orgSlug: string, ...rest: string[]) =>
    ['memory', orgSlug, ...rest] as const,
  organizationMembers: (orgSlug: string) =>
    ['organizationMembers', orgSlug] as const,
  pluginEdgesByOrg: (pluginSlug: string, relType: string, orgSlug: string) =>
    ['plugin-edges-by-org', pluginSlug, relType, orgSlug] as const,
  pluginEntities: (slug: string, label: string) =>
    ['plugin-entities', slug, label] as const,
  pluginEntitySchema: (slug: string, label: string) =>
    ['plugin-entity-schema', slug, label] as const,
  pluginPackage: (slug: string) => ['plugin-package', slug] as const,
  pluginPackages: () => ['plugin-packages'] as const,
  preferences: (namespace: string) => ['preferences', namespace] as const,
  problemPackages: (orgSlug: string) => ['problemPackages', orgSlug] as const,
  // Under `projects` so a project-list invalidation refreshes it too.
  // Under the ``projects`` prefix, so each ``['projects', orgSlug]``
  // invalidation (create, edit, archive, delete) also refreshes the graph.
  projectsGraph: (orgSlug: string) => ['projects', orgSlug, 'graph'] as const,
  projectsSlim: (orgSlug: string) => ['projects', orgSlug, 'slim'] as const,
  projectTypes: (orgSlug: string) => ['projectTypes', orgSlug] as const,
  // Nested under `prompts` so invalidating the list also refreshes
  // every open prompt.
  // With an organization, the prompt that organization uses (ADR 0035).
  prompt: (namespace: string, slug: string, orgSlug?: null | string) =>
    orgSlug
      ? (['prompts', 'org', orgSlug, namespace, slug] as const)
      : (['prompts', 'default', namespace, slug] as const),
  // Nested under `prompts` so a prompt write refreshes it too.
  promptResolution: (ref: string, orgSlug: string) =>
    ['prompts', 'resolve', orgSlug, ref] as const,
  // Without an organization, also the prefix of every prompt key.
  prompts: (orgSlug?: null | string) =>
    orgSlug ? (['prompts', 'org', orgSlug] as const) : (['prompts'] as const),
  // Nested under `prompts` so a prompt write (an override made or
  // reverted) refreshes the versions too.
  promptVersions: (namespace: string, slug: string, orgSlug?: null | string) =>
    orgSlug
      ? (['prompts', 'versions', 'org', orgSlug, namespace, slug] as const)
      : (['prompts', 'versions', namespace, slug] as const),
  // Login form's view of providers (/auth/providers, public payload with
  // default_redirect). Distinct from adminAuthProviders, which lists admin
  // metadata from /admin/auth-providers — different endpoint, different shape,
  // different consumers. Mutations on the admin list must invalidate both so
  // the LoginPage picker stays in sync.
  publicAuthProviders: () => ['authProviders'] as const,
  /** Admin page data and every project's hold status: one prefix. */
  releasePeriods: (orgSlug: string) => ['releasePeriods', orgSlug] as const,
  releasePeriodStatus: (orgSlug: string, projectId: string) =>
    ['releasePeriods', orgSlug, 'status', projectId] as const,
  reviewerCandidates: (orgSlug: string) =>
    ['reviewerCandidates', orgSlug] as const,
  slackChannels: (orgSlug: string) => ['slackChannels', orgSlug] as const,
  // Every swarm query of an org is under this prefix: [slug, 'runs', id].
  swarms: (orgSlug: string, ...rest: (number | string)[]) =>
    ['swarms', orgSlug, ...rest] as const,
  // The sources of an org, and one source: [slug].
  swarmSources: (orgSlug: string, ...rest: string[]) =>
    ['swarmSources', orgSlug, ...rest] as const,
  tags: (orgSlug: string) => ['tags', orgSlug] as const,
  teamKey: (orgSlug: string, teamSlug: string) =>
    ['teamKey', orgSlug, teamSlug] as const,
  teamReviewLimit: (orgSlug: string, teamSlug: string) =>
    ['teamReviewLimit', orgSlug, teamSlug] as const,
  teams: (orgSlug: string) => ['teams', orgSlug] as const,
  // Without a short id: the prefix for every task of the org.
  ticket: (orgSlug: string, ...shortId: string[]) =>
    ['ticket', orgSlug, ...shortId] as const,
  ticketAttachments: (orgSlug: string, ...shortId: string[]) =>
    ['ticketAttachments', orgSlug, ...shortId] as const,
  ticketEvents: (orgSlug: string, ...shortId: string[]) =>
    ['ticketEvents', orgSlug, ...shortId] as const,
  ticketLabels: (orgSlug: string, q: string) =>
    ['ticketLabels', orgSlug, q] as const,
  ticketLinks: (orgSlug: string, ...shortId: string[]) =>
    ['ticketLinks', orgSlug, ...shortId] as const,
  ticketProjects: (orgSlug: string, ...shortId: string[]) =>
    ['ticketProjects', orgSlug, ...shortId] as const,
  ticketRelations: (orgSlug: string, ...shortId: string[]) =>
    ['ticketRelations', orgSlug, ...shortId] as const,
  // Without params: the prefix of every task list of the org.
  tickets: (orgSlug: string, ...params: object[]) =>
    ['tickets', orgSlug, ...params] as const,
  ticketSchema: (orgSlug: string, params: object) =>
    ['ticketSchema', orgSlug, params] as const,
  ticketSubject: (orgSlug: string, description: string) =>
    ['ticketSubject', orgSlug, description] as const,
  ticketsWaiting: (orgSlug: string) => ['ticketsWaiting', orgSlug] as const,
  // Nested under `workflows` so a list invalidation refreshes each one.
  webhooks: (orgSlug: string) => ['webhooks', orgSlug] as const,
  workflow: (orgSlug: string, slug: string) =>
    ['workflows', orgSlug, slug] as const,
  workflowOrgRuns: (orgSlug: string, days?: number, workflow?: string) =>
    days === undefined
      ? (['workflowOrgRuns', orgSlug] as const)
      : (['workflowOrgRuns', orgSlug, days, workflow ?? null] as const),
  workflowRun: (orgSlug: string, slug: string, runId: string) =>
    ['workflows', orgSlug, slug, 'runs', runId] as const,
  workflowRuns: (orgSlug: string, slug: string) =>
    ['workflows', orgSlug, slug, 'runs'] as const,
  workflows: (orgSlug: string) => ['workflows', orgSlug] as const,
  workflowSideEffectDeployments: (orgSlug: string, key: string) =>
    ['workflowSideEffects', orgSlug, 'deployments', key] as const,
  workflowSideEffects: (orgSlug: string) =>
    ['workflowSideEffects', orgSlug] as const,
  workflowStepChoices: (
    orgSlug: string,
    integration: unknown,
    step: string,
    field: string,
    params: Record<string, unknown>,
  ) =>
    ['workflowStepChoices', orgSlug, integration, step, field, params] as const,
  workflowStepTypes: (orgSlug: string) =>
    ['workflowStepTypes', orgSlug] as const,
  // Nested under `workflows` so a list invalidation refreshes it.
  workflowsUsingAgent: (orgSlug: string, agentId: string) =>
    ['workflows', orgSlug, { agent: agentId }] as const,
} as const

/**
 * Map resource names (from the assistant's refresh_data tool)
 * to React Query keys for cache invalidation.
 */
export function getQueryKeysForResource(
  resource: string,
  orgSlug?: string,
): string[][] {
  switch (resource) {
    case 'blueprints':
      return [
        ['blueprints'],
        ['blueprint'],
        ['openapi-spec'],
        ['teamSchema'],
        ['environmentSchema'],
        ['projectTypeSchema'],
      ]
    case 'environments':
      return orgSlug ? [['environments', orgSlug]] : [['environments']]
    case 'organizations':
      return [['organizations']]
    case 'project_types':
      return orgSlug
        ? [Array.from(queryKeys.projectTypes(orgSlug))]
        : [['projectTypes']]
    case 'projects':
      return [['projects']]
    case 'roles':
      return [['roles'], ['role']]
    case 'service_accounts':
      return [['serviceAccounts']]
    case 'teams':
      return orgSlug ? [['teams', orgSlug]] : [['teams']]
    case 'users':
      return [['adminUsers']]
    default:
      return []
  }
}
