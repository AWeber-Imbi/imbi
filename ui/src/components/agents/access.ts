import {
  type SecretBinding,
  type SecretGrant,
  type SecretGrantCreate,
  type SecretProvider,
  SETUP_PURPOSES,
} from '@/components/admin/secrets/types'

// The rules of the Access tab, without React: which grants apply to an
// agent, and the grant that gives it one GitHub App purpose.

type DeliveryMode = SecretGrantCreate['delivery_modes'][number]

/** A binding of an enabled github_app provider: a GitHub App. */
export function isGitHubAppBinding(
  _binding: SecretBinding,
  provider?: SecretProvider,
): boolean {
  return provider?.type === 'github_app' && provider.enabled
}

/** What the agent's GitHub App binding is for, and how it is delivered. */
export const GITHUB_PURPOSES: {
  label: string
  mode: DeliveryMode
  purpose: string
}[] = [
  {
    label: 'Clone the project repositories',
    mode: 'file_descriptor',
    purpose: 'workspace_checkout',
  },
  {
    label: 'Read pull requests, issues, and CI run logs',
    mode: 'environment',
    purpose: 'github_read',
  },
  {
    label: 'Push, and open pull requests and issues',
    mode: 'environment',
    purpose: 'github_write',
  },
  {
    label: 'Publish check runs and commit statuses',
    mode: 'environment',
    purpose: 'github_status',
  },
  {
    label: 'Fetch plugins from private marketplaces',
    mode: 'file_descriptor',
    purpose: 'marketplace_fetch',
  },
]

// RETIRED_PURPOSES in the broker, which refuses them.
const RETIRED_PURPOSES = ['mcp_server']

export interface AccessRow {
  binding: SecretBinding
  grant: SecretGrant
}

/** One row for each binding of each grant, less the GitHub App binding. */
export function accessRows(
  grants: SecretGrant[],
  bindings: SecretBinding[],
  githubBindingId: null | string,
): AccessRow[] {
  const byId = new Map(bindings.map((b) => [b.id, b]))
  return grants.flatMap((grant) =>
    grant.binding_ids
      .filter((id) => id !== githubBindingId)
      .flatMap((id) => {
        const binding = byId.get(id)
        return binding ? [{ binding, grant }] : []
      }),
  )
}

/** The enabled grants that name the agent. The broker needs one. */
export function agentGrants(
  grants: SecretGrant[],
  agentId: string,
): SecretGrant[] {
  return grants.filter((g) => g.enabled && g.agent_ids.includes(agentId))
}

export function bindingOf(
  bindings: SecretBinding[],
  reference: string,
): SecretBinding | undefined {
  const [bindingReference] = reference.split('#')
  return bindings.find((binding) => binding.reference === bindingReference)
}

export function canSupplyRunner(binding: SecretBinding): boolean {
  return (
    binding.enabled &&
    !binding.provider_key_usage &&
    binding.allowed_delivery_modes.includes('file_descriptor')
  )
}

/** The first grant that allows the binding for the purpose and mode. */
export function coveringGrant(
  grants: SecretGrant[],
  bindingId: string,
  purpose: string,
  mode: string,
): SecretGrant | undefined {
  return grants.find(
    (g) =>
      g.binding_ids.includes(bindingId) &&
      g.purposes.includes(purpose) &&
      g.delivery_modes.includes(mode),
  )
}

/** Whether a grant allows the binding for the purpose and mode. */
export function covers(
  grants: SecretGrant[],
  bindingId: string,
  purpose: string,
  mode: string,
): boolean {
  return coveringGrant(grants, bindingId, purpose, mode) !== undefined
}

export function coversEveryProject(
  grants: SecretGrant[],
  bindingId: string,
  purpose: string,
  mode: string,
): boolean {
  return covers(
    grants.filter((grant) => grant.project_ids.length === 0),
    bindingId,
    purpose,
    mode,
  )
}

export function fieldReferences(bindings: SecretBinding[]): string[] {
  return bindings.flatMap((binding) =>
    binding.allowed_fields.length
      ? binding.allowed_fields.map((field) => `${binding.reference}#${field}`)
      : [binding.reference],
  )
}

/** A grant for one agent, one binding, one purpose, and one mode. */
export function grantFor(
  agent: { id: string; name: string },
  binding: SecretBinding,
  purpose: string,
  mode: DeliveryMode,
): SecretGrantCreate {
  return {
    agent_ids: [agent.id],
    binding_ids: [binding.id],
    delivery_modes: [mode],
    description: `${agent.name}: ${purpose} with ${binding.reference}`,
    enabled: true,
    max_ttl_seconds: Math.min(900, binding.max_ttl_seconds),
    project_ids: [],
    purposes: [purpose],
    workflow_ids: [],
  }
}

/**
 * The grant of one agent alone, one binding, and one mode, for any project:
 * in the agent's grants, the one that a new purpose goes on.
 */
export function ownGrant(
  grants: SecretGrant[],
  bindingId: string,
  mode: string,
): SecretGrant | undefined {
  return grants.find(
    (g) =>
      g.agent_ids.length === 1 &&
      g.workflow_ids.length === 0 &&
      g.binding_ids.length === 1 &&
      g.binding_ids[0] === bindingId &&
      g.delivery_modes.length === 1 &&
      g.delivery_modes[0] === mode &&
      g.project_ids.length === 0,
  )
}

/**
 * The purposes to suggest for an agent grant: the GitHub App purposes
 * and every purpose of the organization's grants, less the runner's
 * setup purposes and the retired ones.
 */
export function purposeSuggestions(grants: SecretGrant[]): string[] {
  const excluded = new Set<string>([...SETUP_PURPOSES, ...RETIRED_PURPOSES])
  const purposes = [
    ...GITHUB_PURPOSES.map((p) => p.purpose),
    ...grants.flatMap((g) => g.purposes),
  ]
  return [...new Set(purposes)].filter((p) => !excluded.has(p)).sort()
}
