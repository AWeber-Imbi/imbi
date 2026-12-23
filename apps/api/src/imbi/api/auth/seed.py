"""Permission and role seeding for authentication system."""

import logging
import typing

import nanoid

from imbi.api.auth import internal_services
from imbi.common import graph
from imbi.common.auth import permissions as common_permissions

LOGGER = logging.getLogger(__name__)

# Standard permissions for all resource types
STANDARD_PERMISSIONS: list[tuple[str, str, str, str]] = [
    # User management
    ('user:create', 'user', 'create', 'Create new users'),
    ('user:read', 'user', 'read', 'View user information'),
    ('user:update', 'user', 'update', 'Update user information'),
    ('user:delete', 'user', 'delete', 'Delete users'),
    # Role management
    ('role:create', 'role', 'create', 'Create new roles'),
    ('role:read', 'role', 'read', 'View role information'),
    ('role:update', 'role', 'update', 'Update role information'),
    ('role:delete', 'role', 'delete', 'Delete roles'),
    # Organization management
    (
        'organization:create',
        'organization',
        'create',
        'Create organizations',
    ),
    (
        'organization:read',
        'organization',
        'read',
        'View organizations',
    ),
    (
        'organization:update',
        'organization',
        'update',
        'Update organizations',
    ),
    (
        'organization:delete',
        'organization',
        'delete',
        'Delete organizations',
    ),
    (
        'organization:members:manage',
        'organization',
        'members:manage',
        'Add, invite, and remove organization members and change their roles',
    ),
    # Team management
    ('team:create', 'team', 'create', 'Create teams'),
    ('team:read', 'team', 'read', 'View teams'),
    ('team:update', 'team', 'update', 'Update teams'),
    ('team:delete', 'team', 'delete', 'Delete teams'),
    # Blueprint management
    ('blueprint:read', 'blueprint', 'read', 'View blueprints'),
    ('blueprint:write', 'blueprint', 'write', 'Create/update blueprints'),
    (
        'blueprint:delete',
        'blueprint',
        'delete',
        'Delete blueprints',
    ),
    # Project management
    ('project:create', 'project', 'create', 'Create projects'),
    ('project:read', 'project', 'read', 'View projects'),
    ('project:write', 'project', 'write', 'Update projects'),
    ('project:delete', 'project', 'delete', 'Delete projects'),
    # Link definition management
    (
        'link_definition:create',
        'link_definition',
        'create',
        'Create link definitions',
    ),
    (
        'link_definition:read',
        'link_definition',
        'read',
        'View link definitions',
    ),
    (
        'link_definition:write',
        'link_definition',
        'write',
        'Update link definitions',
    ),
    (
        'link_definition:delete',
        'link_definition',
        'delete',
        'Delete link definitions',
    ),
    # MCP server management
    (
        'mcp_server:create',
        'mcp_server',
        'create',
        'Create MCP servers',
    ),
    (
        'mcp_server:read',
        'mcp_server',
        'read',
        'View MCP servers',
    ),
    (
        'mcp_server:update',
        'mcp_server',
        'update',
        'Update MCP servers',
    ),
    (
        'mcp_server:delete',
        'mcp_server',
        'delete',
        'Delete MCP servers',
    ),
    # Only the imbi-assistant and imbi-slackbot service roles have it:
    # it reads the secrets of an MCP server's bindings.
    (
        'mcp_server:credential',
        'mcp_server',
        'credential',
        'Get the secret values of MCP servers that use secret bindings',
    ),
    # AI provider and model catalog. ``credentials`` is deliberately
    # separate from ``update``: adjusting a model's temperature must not
    # imply the right to replace the organization's production API key.
    (
        'ai_model:create',
        'ai_model',
        'create',
        'Create AI providers and models',
    ),
    (
        'ai_model:read',
        'ai_model',
        'read',
        'View AI providers and models',
    ),
    (
        'ai_model:update',
        'ai_model',
        'update',
        'Update AI providers and models',
    ),
    (
        'ai_model:delete',
        'ai_model',
        'delete',
        'Delete AI providers and models',
    ),
    (
        'ai_model:credentials',
        'ai_model',
        'credentials',
        'Set or remove AI provider credentials',
    ),
    (
        'ai_provider:token',
        'ai_provider',
        'token',
        'Call AI models through imbi-api (only the imbi-assistant and '
        'imbi-slackbot service accounts can call them)',
    ),
    # Prompt CMS. ``promote`` is separate from ``update``: moving a
    # label changes what every consumer of that label runs, without
    # any change to a prompt body.
    ('prompt:create', 'prompt', 'create', 'Create prompts'),
    ('prompt:read', 'prompt', 'read', 'View prompts and their versions'),
    (
        'prompt:update',
        'prompt',
        'update',
        'Edit prompts and save new versions',
    ),
    (
        'prompt:promote',
        'prompt',
        'promote',
        'Move prompt labels and set the default label',
    ),
    ('prompt:delete', 'prompt', 'delete', 'Delete prompts'),
    # A run spends provider credit, so it is not part of ``read``.
    (
        'prompt:run',
        'prompt',
        'run',
        'Run saved generative prompts against their AI model',
    ),
    (
        'prompt:evaluate',
        'prompt',
        'evaluate',
        'Record evaluation results against prompt versions',
    ),
    # Environment management
    (
        'environment:create',
        'environment',
        'create',
        'Create environments',
    ),
    (
        'environment:read',
        'environment',
        'read',
        'View environments',
    ),
    (
        'environment:update',
        'environment',
        'update',
        'Update environments',
    ),
    (
        'environment:delete',
        'environment',
        'delete',
        'Delete environments',
    ),
    # Project type management
    (
        'project_type:create',
        'project_type',
        'create',
        'Create project types',
    ),
    (
        'project_type:read',
        'project_type',
        'read',
        'View project types',
    ),
    (
        'project_type:update',
        'project_type',
        'update',
        'Update project types',
    ),
    (
        'project_type:delete',
        'project_type',
        'delete',
        'Delete project types',
    ),
    # Integration management
    (
        'integration:create',
        'integration',
        'create',
        'Create integrations',
    ),
    (
        'integration:read',
        'integration',
        'read',
        'View integrations',
    ),
    (
        'integration:update',
        'integration',
        'update',
        'Update integrations',
    ),
    (
        'integration:delete',
        'integration',
        'delete',
        'Delete integrations',
    ),
    # Run a plugin workflow step with the credentials of an Integration
    # (ADR 0032). Only the imbi-workflows service role has it.
    (
        'integration:workflow-step:run',
        'integration',
        'workflow-step:run',
        'Run the workflow steps of an integration plugin',
    ),
    # Webhook management
    ('webhook:create', 'webhook', 'create', 'Create webhooks'),
    ('webhook:read', 'webhook', 'read', 'View webhooks'),
    ('webhook:update', 'webhook', 'update', 'Update webhooks'),
    ('webhook:delete', 'webhook', 'delete', 'Delete webhooks'),
    # Upload management
    ('upload:create', 'upload', 'create', 'Upload files'),
    (
        'upload:read',
        'upload',
        'read',
        'View and download uploads',
    ),
    ('upload:delete', 'upload', 'delete', 'Delete uploads'),
    # Service account management
    (
        'service_account:create',
        'service_account',
        'create',
        'Create service accounts',
    ),
    (
        'service_account:read',
        'service_account',
        'read',
        'View service accounts',
    ),
    (
        'service_account:update',
        'service_account',
        'update',
        'Update service accounts',
    ),
    (
        'service_account:delete',
        'service_account',
        'delete',
        'Delete service accounts',
    ),
    (
        'service_account:manage',
        'service_account',
        'manage',
        'Create, change and delete the service accounts of the '
        'organization, with their keys and credentials',
    ),
    # Operations log management
    (
        'operations_log:create',
        'operations_log',
        'create',
        'Create operations log entries',
    ),
    (
        'operations_log:read',
        'operations_log',
        'read',
        'View operations log entries',
    ),
    (
        'operations_log:update',
        'operations_log',
        'update',
        'Update operations log entries',
    ),
    (
        'operations_log:delete',
        'operations_log',
        'delete',
        'Delete operations log entries',
    ),
    # Component (SBoM package) governance.  ``component:write`` covers
    # deprecating/forbidding a package or one of its versions, recording
    # advisories against a version, and adding notes.  No default role
    # below ``admin`` is granted it -- a mark made here steers every team
    # off of a package, so who else may make one is a deployment-time
    # decision.  ``admin`` holds it like every other standard permission,
    # via the ``DEFAULT_ROLES`` grant below.
    (
        'component:read',
        'component',
        'read',
        'View package governance and the package reports',
    ),
    (
        'component:write',
        'component',
        'write',
        'Mark packages, record advisories, and add package notes',
    ),
    # Release periods: admin only (granted to no other default role)
    (
        'release_period:read',
        'release_period',
        'read',
        'View release periods',
    ),
    (
        'release_period:write',
        'release_period',
        'write',
        'Create, update, and delete release periods',
    ),
    (
        'release_approval:read',
        'release_approval',
        'read',
        'View pending and granted release approvals',
    ),
    (
        'release_approval:write',
        'release_approval',
        'write',
        'Approve and revoke changes during a release period',
    ),
    # Tag management
    ('tag:create', 'tag', 'create', 'Create tags'),
    ('tag:read', 'tag', 'read', 'View tags'),
    ('tag:write', 'tag', 'write', 'Update tags'),
    ('tag:delete', 'tag', 'delete', 'Delete tags'),
    # Document management
    (
        'document:create',
        'document',
        'create',
        'Create project documents',
    ),
    ('document:read', 'document', 'read', 'View project documents'),
    (
        'document:write',
        'document',
        'write',
        'Update project documents',
    ),
    (
        'document:delete',
        'document',
        'delete',
        'Delete project documents',
    ),
    (
        'document:analytics:read',
        'document',
        'analytics:read',
        'View aggregate document read analytics',
    ),
    # Deliberately separate from the aggregate above: a named list of who
    # read what and for how long is a different kind of data from a count,
    # and is additionally gated by the organization's
    # ``document_analytics_identities`` setting.
    (
        'document:analytics:read_identities',
        'document',
        'analytics:read_identities',
        'View which people read a document',
    ),
    # Comment management
    (
        'comment:create',
        'comment',
        'create',
        'Create document comments',
    ),
    (
        'comment:write',
        'comment',
        'write',
        'Update document comments',
    ),
    (
        'comment:delete',
        'comment',
        'delete',
        'Delete document comments',
    ),
    # Auth provider (login-eligible ServiceApplication) management
    (
        'auth_providers:read',
        'auth_providers',
        'read',
        'View login auth provider configuration',
    ),
    (
        'auth_providers:write',
        'auth_providers',
        'write',
        'Create, update, and delete login auth provider configuration',
    ),
    # Scoring policy management
    (
        'scoring_policy:read',
        'scoring_policy',
        'read',
        'View scoring policies',
    ),
    (
        'scoring_policy:write',
        'scoring_policy',
        'write',
        'Create/update scoring policies',
    ),
    (
        'scoring_policy:delete',
        'scoring_policy',
        'delete',
        'Delete scoring policies',
    ),
    (
        'scoring_policy:rescore',
        'scoring_policy',
        'rescore',
        'Trigger rescore for a single project',
    ),
    (
        'scoring_policy:rescore_all',
        'scoring_policy',
        'rescore_all',
        'Trigger bulk project rescore',
    ),
    # Document template management
    (
        'document_template:create',
        'document_template',
        'create',
        'Create document templates',
    ),
    (
        'document_template:read',
        'document_template',
        'read',
        'View document templates',
    ),
    (
        'document_template:write',
        'document_template',
        'write',
        'Update document templates',
    ),
    (
        'document_template:delete',
        'document_template',
        'delete',
        'Delete document templates',
    ),
    # Agent definitions
    ('agent:create', 'agent', 'create', 'Create agents'),
    ('agent:read', 'agent', 'read', 'View agents and their versions'),
    ('agent:write', 'agent', 'write', 'Update and restore agents'),
    ('agent:delete', 'agent', 'delete', 'Delete agents'),
    # Tickets (ADR 0020, ADR 0028). Before ADR 0028 the names were
    # `agent_task:*` (see RENAMED_PERMISSIONS).
    ('ticket:read', 'ticket', 'read', 'View tickets and their events'),
    ('ticket:create', 'ticket', 'create', 'Create tickets'),
    (
        'ticket:manage',
        'ticket',
        'manage',
        'Pause, resume, cancel, and reassign tickets',
    ),
    (
        'ticket:resolve',
        'ticket',
        'resolve',
        'Answer feedback requests and resolve approvals of tickets',
    ),
    (
        'ticket:check',
        'ticket',
        'check',
        'Report checks on the work of tickets',
    ),
    # Granted to no non-admin default role.
    ('ticket:delete', 'ticket', 'delete', 'Delete closed tickets'),
    # Initiatives (ADR 0038). The level, the process, a cancel, and the
    # weights change which work goes first or who approves it, so no
    # non-admin default role has them.
    ('initiative:read', 'initiative', 'read', 'View initiatives'),
    (
        'initiative:write',
        'initiative',
        'write',
        'Create and edit initiatives',
    ),
    (
        'initiative:level',
        'initiative',
        'level',
        'Set the level of an initiative',
    ),
    (
        'initiative:process',
        'initiative',
        'process',
        'Change the guidance, the stages, and the approval setting of an '
        'initiative',
    ),
    (
        'initiative:override',
        'initiative',
        'override',
        'Move a ticket past the approver of a stage, with a reason',
    ),
    (
        'initiative:cancel',
        'initiative',
        'cancel',
        'Cancel an initiative',
    ),
    (
        'initiative:weights',
        'initiative',
        'weights',
        'Change the weights of the initiative levels, and turn on, turn'
        ' off, or pause the PM agent',
    ),
    (
        'initiative:plan',
        'initiative',
        'plan',
        'Claim and finish the work of the PM agent, for imbi-pm',
    ),
    (
        'initiative:promote',
        'initiative',
        'promote',
        'Claim and finish the promotions of the stages of processes, for '
        'imbi-workflows',
    ),
    # Agent memory (ADR 0036). Without these, a person has their own
    # folder only.
    ('memory:read', 'memory', 'read', 'View agent memory'),
    ('memory:write', 'memory', 'write', 'Edit and revert agent memory'),
    (
        'memory:admin',
        'memory',
        'admin',
        'Edit the files of agents, and remove memory with its history',
    ),
    # Workflows (ADR 0021)
    (
        'workflow:read',
        'workflow',
        'read',
        'View workflows, their versions, and their runs',
    ),
    ('workflow:create', 'workflow', 'create', 'Create workflows'),
    (
        'workflow:write',
        'workflow',
        'write',
        'Edit, activate, and pause workflows',
    ),
    ('workflow:delete', 'workflow', 'delete', 'Delete workflows'),
    (
        'workflow:run',
        'workflow',
        'run',
        'Start manual and test runs of workflows, and cancel runs',
    ),
    # Granted to no non-admin default role.
    (
        'workflow:recover',
        'workflow',
        'recover',
        'Resolve workflow side effects with an unknown outcome, and retry'
        ' their steps',
    ),
    # Swarms (ADR 0029). An active swarm version runs shell commands
    # and Python callables as its agent in each selected repository.
    (
        'swarm:read',
        'swarm',
        'read',
        'View swarms, their versions, runs, and project runs',
    ),
    (
        'swarm:write',
        'swarm',
        'write',
        'Edit, activate, and delete swarms. An activated version runs '
        'shell commands and Python callables as the agent in each '
        'selected repository',
    ),
    (
        'swarm:run',
        'swarm',
        'run',
        'Start, pause, resume, cancel, and retry swarm runs',
    ),
    # Granted to no non-admin default role.
    (
        'swarm:push_default_branch',
        'swarm',
        'push_default_branch',
        'Activate a swarm version that clones and pushes to the default '
        'branch with no pull request',
    ),
    # Granted to no non-admin default role.
    (
        'swarm_source:write',
        'swarm_source',
        'write',
        'Add, sync, and remove swarm sources, and change the swarm '
        'settings of the organization',
    ),
    # Runner pools (ADR 0022). Only platform administrators
    # (`is_admin`) change pools. That is not a permission, because an
    # organization administrator could grant a permission to a role.
    (
        'harness_pool:read',
        'harness_pool',
        'read',
        'View the runner pools and runners that serve the organization',
    ),
    (
        'agent_platform_config:write',
        'agent_platform_config',
        'write',
        'Change the base agent configuration and the plugin marketplaces',
    ),
    (
        'egress_destination:read',
        'egress_destination',
        'read',
        'View the egress destinations (internal hosts) that runner pods '
        'of the organization may reach',
    ),
    # Granted to no non-admin default role: a destination opens the
    # internal network to the runner pods.
    (
        'egress_destination:write',
        'egress_destination',
        'write',
        'Create, change, and delete egress destinations',
    ),
    # Secrets broker (ADR 0022). Granted to no non-admin default role.
    (
        'secret_provider:read',
        'secret_provider',
        'read',
        'View secret providers',
    ),
    (
        'secret_provider:write',
        'secret_provider',
        'write',
        'Create, change, delete, and test secret providers',
    ),
    (
        'secret_binding:read',
        'secret_binding',
        'read',
        'View secret bindings',
    ),
    (
        'secret_binding:write',
        'secret_binding',
        'write',
        'Create, change, delete, and validate secret bindings',
    ),
    (
        'secret_grant:read',
        'secret_grant',
        'read',
        'View secret grants and evaluate them',
    ),
    (
        'secret_grant:write',
        'secret_grant',
        'write',
        'Create, change, and delete secret grants',
    ),
    (
        'secret_resolution:read',
        'secret_resolution',
        'read',
        'View secret resolutions',
    ),
    (
        'secret_resolution:manage',
        'secret_resolution',
        'manage',
        'Release secret resolutions and revoke provider leases',
    ),
    (
        'secret_audit:read',
        'secret_audit',
        'read',
        'View secret audit events',
    ),
    # Plugin management
    (
        'admin:plugins:read',
        'admin',
        'plugins:read',
        'View installed plugins',
    ),
    (
        'admin:plugins:manage',
        'admin',
        'plugins:manage',
        'Install and uninstall plugins',
    ),
    # Global maintenance operations
    (
        'admin:maintenance:read',
        'admin',
        'maintenance:read',
        'View global maintenance operations',
    ),
    (
        'admin:maintenance:manage',
        'admin',
        'maintenance:manage',
        'Run and cancel global maintenance operations',
    ),
    (
        'admin:maintenance:marketplace-sync',
        'admin',
        'maintenance:marketplace-sync',
        'Start the marketplace-sync maintenance operation',
    ),
    (
        'admin:maintenance:cve-sync',
        'admin',
        'maintenance:cve-sync',
        'Start the cve-sync maintenance operation',
    ),
    (
        'admin:maintenance:ai-model-calls-prune',
        'admin',
        'maintenance:ai-model-calls-prune',
        'Start the ai-model-calls-prune maintenance operation',
    ),
    (
        'admin:maintenance:plugin-step-calls-prune',
        'admin',
        'maintenance:plugin-step-calls-prune',
        'Start the plugin-step-calls-prune maintenance operation',
    ),
    (
        'admin:maintenance:org-purge',
        'admin',
        'maintenance:org-purge',
        'Start the org-purge maintenance operation',
    ),
    (
        'admin:maintenance:orphan-purge',
        'admin',
        'maintenance:orphan-purge',
        'Start the orphan-purge maintenance operation',
    ),
    (
        'admin:maintenance:deployment-sweep',
        'admin',
        'maintenance:deployment-sweep',
        'Start the deployment-sweep maintenance operation',
    ),
    (
        'admin:maintenance:drift-classify',
        'admin',
        'maintenance:drift-classify',
        'Start the drift-classify maintenance operation',
    ),
    (
        'admin:maintenance:drift-classify-all',
        'admin',
        'maintenance:drift-classify-all',
        'Start the drift-classify-all maintenance operation',
    ),
    (
        'admin:maintenance:deployment-state-backfill',
        'admin',
        'maintenance:deployment-state-backfill',
        'Start the deployment-state-backfill maintenance operation',
    ),
    # Project plugin access
    (
        'project:configuration:read',
        'project',
        'configuration:read',
        'Read project configuration via plugins',
    ),
    (
        'project:configuration:read_secrets',
        'project',
        'configuration:read_secrets',
        'Read secret configuration values via plugins',
    ),
    (
        'project:configuration:write',
        'project',
        'configuration:write',
        'Write project configuration via plugins',
    ),
    (
        'project:logs:read',
        'project',
        'logs:read',
        'Read project logs via plugins',
    ),
    (
        'logs:read',
        'logs',
        'read',
        'Search the logs of an organization with no project (ad-hoc)',
    ),
    (
        'error:read',
        'error',
        'read',
        'View the errors of a project from its error tracking system',
    ),
    (
        'error:sensitive:read',
        'error',
        'sensitive:read',
        'View user data, requests, variables, and replays of errors',
    ),
    (
        'project:deployment:read',
        'project',
        'deployment:read',
        'Read project deployment state via plugins',
    ),
    (
        'project:deployment:write',
        'project',
        'deployment:write',
        'Trigger deployments and promotions via plugins',
    ),
    (
        'project:commits:read',
        'project',
        'commits:read',
        'Read commit history synced via plugins',
    ),
    (
        'project:commits:write',
        'project',
        'commits:write',
        'Trigger commit-history sync via plugins',
    ),
    (
        'project:pull-requests:read',
        'project',
        'pull-requests:read',
        'Read pull request history synced via plugins',
    ),
    (
        'project:pull-requests:write',
        'project',
        'pull-requests:write',
        'Trigger pull-request sync via plugins',
    ),
    # Vector search
    (
        'search:read',
        'search',
        'read',
        'Search nodes by semantic similarity',
    ),
    # Identity plugin connections
    (
        'me:identities:manage',
        'me',
        'identities:manage',
        'Connect, refresh, and disconnect own third-party identities',
    ),
    (
        'admin:identities:read',
        'admin',
        'identities:read',
        'List identity connections across users (audit / support)',
    ),
    (
        'admin:identities:revoke',
        'admin',
        'identities:revoke',
        "Force-revoke another user's identity connection",
    ),
    # Organization event feed
    (
        'admin:events:read',
        'admin',
        'events:read',
        'List the events of the organization (audit / support)',
    ),
    # System health dashboard
    (
        'admin:dashboard:read',
        'admin',
        'dashboard:read',
        'View the admin system-health dashboard',
    ),
    # Scheduled tasks (imbi-scheduler). Entity CRUD plus two capabilities:
    # `run` covers firing on demand, and `admin` covers managing tasks the
    # caller does not own — including every `kind='system'` task.
    (
        'scheduled_task:read',
        'scheduled_task',
        'read',
        'View scheduled tasks and their run history',
    ),
    (
        'scheduled_task:create',
        'scheduled_task',
        'create',
        'Create scheduled tasks',
    ),
    (
        'scheduled_task:write',
        'scheduled_task',
        'write',
        'Update, pause, and resume scheduled tasks',
    ),
    (
        'scheduled_task:delete',
        'scheduled_task',
        'delete',
        'Delete scheduled tasks',
    ),
    (
        'scheduled_task:run',
        'scheduled_task',
        'run',
        'Run scheduled tasks on demand and cancel in-flight runs',
    ),
    (
        'scheduled_task:admin',
        'scheduled_task',
        'admin',
        "Manage other principals' and system scheduled tasks",
    ),
    # Cross-cutting capability: scheduling a task that runs as somebody else.
    # Mirrors ADR 0016's `auth:delegate` on the imbi-api side. Granted to no
    # *non-admin* default role -- `admin` receives every entry in
    # STANDARD_PERMISSIONS by construction (see the `DEFAULT_ROLES` grant
    # below), so it holds this one too.
    (
        'scheduler:impersonate',
        'scheduler',
        'impersonate',
        'Schedule tasks that run as another user',
    ),
    # Cross-cutting capability: acting with an Integration's own
    # credential (e.g. a GitHub App installation token) instead of the
    # principal's identity connection. Additive -- a service account
    # still needs the capability's own permission
    # (`project:deployment:write`, ...) on top of this one, so an
    # autonomous principal is a deliberate second grant rather than a
    # side effect of a permission many service accounts already hold.
    # Granted to no *non-admin* default role, like `scheduler:impersonate`.
    (
        'integration:act-as-service',
        'integration',
        'act-as-service',
        "Use an Integration's own credential instead of the "
        "principal's identity",
    ),
]

# Permissions retired by the ThirdPartyService -> Integration rename.
# Installs seeded before the rename retain these orphaned Permission
# nodes (and any GRANTS edges); ``cleanup_retired_permissions`` removes
# them so role grants stay clean. Their replacements are ``integration:*``.
RETIRED_PERMISSIONS: list[str] = [
    'third_party_service:create',
    'third_party_service:read',
    'third_party_service:update',
    'third_party_service:delete',
]

# Permissions renamed by ADR 0028 (tasks become tickets), old name to new
# name. ``cleanup_retired_permissions`` gives the new permission to each
# role that has the old one, custom roles included, then removes the
# old one.
RENAMED_PERMISSIONS: dict[str, str] = {
    f'agent_task:{action}': f'ticket:{action}'
    for action in ('read', 'create', 'manage', 'resolve', 'delete')
}

# Default role definitions.
#
# The 6th tuple element marks the role auto-assigned to newly-logging-in
# users that have no organization membership yet (see
# ``imbi.api.auth.membership.ensure_user_membership``). Exactly one
# entry should set this to True; ``bootstrap_auth_system`` enforces it.
DEFAULT_ROLES: list[tuple[str, str, str, int, list[str], bool]] = [
    (
        'admin',
        'Administrator',
        'Full access to the organization',
        1000,
        # All permissions, but not the platform permissions: only a
        # platform operator (`is_admin`) has those.
        [
            perm[0]
            for perm in STANDARD_PERMISSIONS
            if not common_permissions.is_platform_permission(perm[0])
        ],
        False,
    ),
    (
        'developer',
        'Developer',
        'Standard developer access to projects',
        500,
        [
            'agent:create',
            'ticket:create',
            'agent:read',
            'egress_destination:read',
            'ticket:read',
            'agent:write',
            'ticket:manage',
            'ticket:resolve',
            'initiative:read',
            'initiative:write',
            'memory:read',
            'memory:write',
            'blueprint:read',
            'workflow:create',
            'workflow:read',
            'workflow:write',
            'workflow:run',
            'swarm:read',
            'swarm:write',
            'swarm:run',
            'project:create',
            'project:read',
            'error:read',
            'error:sensitive:read',
            'project:write',
            'project:commits:read',
            'project:commits:write',
            'project:deployment:read',
            'project:deployment:write',
            'project:pull-requests:read',
            'project:pull-requests:write',
            'operations_log:read',
            'ai_model:read',
            'prompt:create',
            'prompt:read',
            'prompt:update',
            'prompt:run',
            'environment:read',
            'link_definition:read',
            'link_definition:write',
            'organization:read',
            'organization:update',
            'project_type:read',
            'role:read',
            'scheduled_task:create',
            'scheduled_task:delete',
            'scheduled_task:read',
            'scheduled_task:run',
            'scheduled_task:write',
            'scoring_policy:rescore',
            'team:read',
            'team:update',
            'user:read',
            'integration:read',
            'integration:update',
            'upload:create',
            'upload:read',
            'webhook:read',
            'webhook:update',
            'tag:create',
            'tag:read',
            'tag:write',
            'document:create',
            'document:read',
            'document:analytics:read',
            'document:write',
            'document:delete',
            'comment:create',
            'comment:write',
            'comment:delete',
            'component:read',
            'document_template:read',
            'me:identities:manage',
            'search:read',
            # Moved here from production's `default` role (2026-11-11).
            'admin:plugins:read',
            'project:configuration:read',
            'project:configuration:read_secrets',
            'project:configuration:write',
            'project:logs:read',
            'logs:read',
            'scoring_policy:read',
            'project:delete',
            'upload:delete',
            'tag:delete',
            'service_account:read',
            # The agent editor's GitHub App picker lists providers.
            'secret_provider:read',
            'secret_binding:read',
            'secret_grant:read',
            'secret_grant:write',
            'operations_log:create',
            'operations_log:update',
            'operations_log:delete',
        ],
        False,
    ),
    (
        'default',
        'Default',
        'Baseline access granted automatically on first login',
        150,
        [
            'agent:read',
            'egress_destination:read',
            'ticket:read',
            'ticket:create',
            'ticket:manage',
            'ticket:resolve',
            'initiative:read',
            'memory:read',
            'blueprint:read',
            'component:read',
            'workflow:read',
            'swarm:read',
            'document:read',
            'document:analytics:read',
            'document_template:read',
            'ai_model:read',
            'prompt:read',
            'environment:read',
            'link_definition:read',
            'me:identities:manage',
            'operations_log:read',
            'organization:read',
            'project:read',
            'error:read',
            'project:commits:read',
            'project:deployment:read',
            'project:pull-requests:read',
            'project_type:read',
            'role:read',
            'scheduled_task:read',
            'scoring_policy:rescore',
            'search:read',
            'tag:read',
            'team:read',
            'integration:read',
            'upload:read',
            'user:read',
            'webhook:read',
        ],
        True,
    ),
    (
        'readonly',
        'Read Only',
        'Read-only access to all resources',
        100,
        [
            'agent:read',
            'egress_destination:read',
            'ticket:read',
            'initiative:read',
            'memory:read',
            'blueprint:read',
            'component:read',
            'workflow:read',
            'swarm:read',
            'ai_model:read',
            'prompt:read',
            'environment:read',
            'link_definition:read',
            'operations_log:read',
            'project:read',
            'error:read',
            'project:commits:read',
            'project:deployment:read',
            'project:pull-requests:read',
            'project_type:read',
            'organization:read',
            'scheduled_task:read',
            'search:read',
            'team:read',
            'integration:read',
            'user:read',
            'role:read',
            'upload:read',
            'webhook:read',
            'tag:read',
            'document:read',
            'document:analytics:read',
            'document_template:read',
            'me:identities:manage',
        ],
        False,
    ),
    # Roles for the service accounts Imbi's own services authenticate as
    # (see :mod:`imbi.api.auth.internal_services`). Each grants only what
    # its service calls, so a compromised internal credential is not a
    # general-purpose one. Priority sits above `developer` because these
    # are infrastructure principals, not people, and neither is
    # `is_default` -- they are attached by the seed, never on first login.
    (
        common_permissions.SCHEDULER_ACCOUNT,
        'Imbi Scheduler',
        'Service role for imbi-scheduler: manage and fire scheduled '
        'tasks, and read the entities a task inspects',
        900,
        [
            'scheduled_task:read',
            'scheduled_task:create',
            'scheduled_task:write',
            'scheduled_task:delete',
            'scheduled_task:run',
            # `system` tasks belong to no user, so firing and managing
            # them is an :admin operation by definition.
            'scheduled_task:admin',
            # The marketplace-sync system task starts that one
            # maintenance operation. Not admin:maintenance:manage: a user
            # who can make a task that runs as this account could then
            # start any operation, including the purges.
            'admin:maintenance:marketplace-sync',
            # The cve-sync, ai-model-calls-prune,
            # plugin-step-calls-prune, org-purge, orphan-purge,
            # deployment-sweep, drift-classify, and
            # deployment-state-backfill system tasks, for the same
            # reason.
            'admin:maintenance:cve-sync',
            'admin:maintenance:ai-model-calls-prune',
            'admin:maintenance:plugin-step-calls-prune',
            'admin:maintenance:org-purge',
            'admin:maintenance:orphan-purge',
            'admin:maintenance:deployment-sweep',
            'admin:maintenance:drift-classify',
            'admin:maintenance:deployment-state-backfill',
            'agent:read',
            # An `api` task can start agent work with a `schedule`
            # origin (ADR 0020).
            'ticket:create',
            'ticket:read',
            # The task of a workflow's schedule trigger starts its runs
            # (ADR 0021).
            'workflow:run',
            'blueprint:read',
            'document:read',
            'document_template:read',
            'ai_model:read',
            'environment:read',
            'link_definition:read',
            'operations_log:read',
            'organization:read',
            'project:read',
            'project_type:read',
            'role:read',
            'search:read',
            'tag:read',
            'team:read',
            'integration:read',
            'upload:read',
            'user:read',
            'webhook:read',
        ],
        False,
    ),
    (
        common_permissions.GATEWAY_ACCOUNT,
        'Imbi Gateway',
        'Service role for imbi-gateway: patch projects, record '
        'releases, and attribute events to users',
        900,
        [
            # `project:write` covers releases and SBOMs too -- every
            # write endpoint imbi-gateway calls guards on it.
            'project:read',
            'project:write',
            # /users/by-identity, used to attribute an inbound event to
            # the Imbi user behind an external identity.
            'user:read',
            # The `create_agent_task` action, with a `webhook` origin
            # (ADR 0020).
            'ticket:create',
            # The `start_workflow` action, with a `webhook` origin
            # (ADR 0021).
            'workflow:run',
        ],
        False,
    ),
    (
        common_permissions.WORKFLOWS_ACCOUNT,
        'Imbi Workflows',
        'Service role for imbi-workflows: deploy and roll back the '
        'projects that workflow steps name, and keep the scheduler tasks '
        'of schedule triggers (ADR 0021)',
        900,
        [
            'project:read',
            'project:deployment:read',
            'project:deployment:write',
            # The reconciler writes the scheduler task of each schedule
            # trigger (ADR 0021, Triggers).
            'scheduled_task:read',
            'scheduled_task:create',
            'scheduled_task:write',
            'scheduled_task:delete',
            # The LLM Call step runs its saved prompt.
            'prompt:run',
            # The Search logs step reads the logs of a project.
            'project:logs:read',
            # Plugin steps run in imbi-api with the credentials of the
            # Integration of the node (ADR 0032).
            'integration:workflow-step:run',
            # It ships the promotions of the stages of processes
            # (ADR 0039).
            'initiative:promote',
            # Not `integration:act-as-service`: an operator grants it,
            # as ADR 0017 requires for every autonomous principal.
        ],
        False,
    ),
    (
        common_permissions.ASSISTANT_ACCOUNT,
        'Imbi Assistant',
        'Service role for imbi-assistant: call its AI models through '
        'imbi-api (#1046) and get the credentials of MCP servers',
        900,
        ['ai_provider:token', 'mcp_server:credential'],
        False,
    ),
    (
        common_permissions.SLACKBOT_ACCOUNT,
        'Imbi Slackbot',
        'Service role for imbi-slackbot: call its AI models through '
        'imbi-api (#1046), get the credentials of MCP servers, and start '
        'the workflow runs of Slack messages',
        900,
        ['ai_provider:token', 'mcp_server:credential', 'workflow:run'],
        False,
    ),
    (
        common_permissions.PM_ACCOUNT,
        'Imbi PM',
        'Service role for imbi-pm: claim the work of the PM agent and run '
        'its prompt (ADR 0040)',
        900,
        ['organization:read', 'initiative:plan', 'prompt:run'],
        False,
    ),
]

# Invariant: exactly one seeded role is the auto-assignment target so
# ``ensure_user_membership`` can resolve it unambiguously. Enforced at
# module import time so a misconfigured DEFAULT_ROLES table fails fast
# rather than producing silent permission gaps in production.
if sum(role[5] for role in DEFAULT_ROLES) != 1:
    raise RuntimeError(
        'Exactly one DEFAULT_ROLES entry must set is_default=True'
    )

# The roles of the internal service accounts. The seed sets
# ``platform = true`` on them, so their platform permissions (for
# example the scheduler's ``admin:maintenance:*``) count.
PLATFORM_ROLES: frozenset[str] = frozenset(
    s.role_slug for s in internal_services.INTERNAL_SERVICES
)


async def cleanup_retired_permissions(db: graph.Graph) -> int:
    """Detach-delete retired and renamed permissions.

    Installs seeded before the ThirdPartyService -> Integration rename
    retain orphaned ``third_party_service:*`` :class:`Permission` nodes and
    any GRANTS edges pointing at them. Remove them so role grants stay
    clean. A role that has a :data:`RENAMED_PERMISSIONS` name gets the new
    name first, so it keeps its access. Must run after
    ``seed_permissions``, which makes the new names. Idempotent: a no-op
    once the retired nodes are gone.
    """
    names = RETIRED_PERMISSIONS + list(RENAMED_PERMISSIONS)
    placeholders = ', '.join(f'{{r_{i}}}' for i in range(len(names)))
    params: dict[str, typing.Any] = {
        f'r_{i}': name for i, name in enumerate(names)
    }
    count_query: str = (
        'UNWIND [' + placeholders + '] AS name '
        'MATCH (p:Permission {{name: name}}) '
        'RETURN count(p) AS removed'
    )
    records = await db.execute(count_query, params, columns=['removed'])
    removed = 0
    if records:
        raw = graph.parse_agtype(records[0].get('removed'))
        removed = int(raw or 0)
    if removed:
        for old, new in RENAMED_PERMISSIONS.items():
            await db.execute(
                'MATCH (r:Role)-[:GRANTS]->(:Permission {{name: {old}}}) '
                'MATCH (p:Permission {{name: {new}}}) '
                'MERGE (r)-[:GRANTS]->(p) '
                'RETURN count(p) AS granted',
                {'old': old, 'new': new},
                columns=['granted'],
            )
        delete_query: str = (
            'UNWIND [' + placeholders + '] AS name '
            'MATCH (p:Permission {{name: name}}) '
            'DETACH DELETE p'
        )
        await db.execute(delete_query, params)
        LOGGER.info('Removed %d retired permissions', removed)
    return removed


async def seed_permissions(db: graph.Graph) -> int:
    """Seed standard permissions in a single batched query."""
    maps: list[str] = []
    params: dict[str, typing.Any] = {}
    for i, (name, resource_type, action, description) in enumerate(
        STANDARD_PERMISSIONS
    ):
        maps.append(
            f'{{{{name: {{p_n_{i}}}, resource_type: {{p_rt_{i}}},'
            f' action: {{p_a_{i}}}, description: {{p_d_{i}}}}}}}'
        )
        params[f'p_n_{i}'] = name
        params[f'p_rt_{i}'] = resource_type
        params[f'p_a_{i}'] = action
        params[f'p_d_{i}'] = description

    query: str = (
        'UNWIND [' + ', '.join(maps) + '] AS perm '
        'OPTIONAL MATCH (existing:Permission {{name: perm.name}}) '
        'WITH perm, existing '
        'MERGE (p:Permission {{name: perm.name}}) '
        'SET p.resource_type = perm.resource_type, '
        'p.action = perm.action, '
        'p.description = perm.description '
        'RETURN sum(CASE WHEN existing IS NULL THEN 1 ELSE 0 END) '
        'AS created'
    )
    records = await db.execute(query, params, columns=['created'])
    created_count = 0
    if records:
        raw = graph.parse_agtype(records[0].get('created'))
        created_count = int(raw or 0)
    LOGGER.info('Seeded %d permissions', created_count)
    return created_count


async def seed_default_roles(db: graph.Graph) -> int:
    """Seed default roles, then their GRANTS edges.

    Must run after ``seed_permissions``: the grant query below does a
    ``MATCH (gp:Permission {{name: grant.perm}})`` that will silently
    produce no GRANTS edges if any referenced permission is missing.
    ``bootstrap_auth_system`` enforces this ordering.

    The grants are a *second* statement, not a trailing ``UNWIND`` on the
    role query. Appending ``RETURN created LIMIT 1`` to that pipeline made
    AGE stop pulling rows after the first one, so exactly one GRANTS edge
    was ever written -- every seeded role came up with no permissions at
    all, and every principal holding one resolved an empty permission set.
    The count aggregate in the grant query forces the whole UNWIND to be
    consumed instead.
    """
    role_maps: list[str] = []
    grant_maps: list[str] = []
    params: dict[str, typing.Any] = {}
    for i, (
        slug,
        name,
        description,
        priority,
        permission_names,
        is_default,
    ) in enumerate(DEFAULT_ROLES):
        role_maps.append(
            f'{{{{slug: {{r_s_{i}}}, name: {{r_n_{i}}},'
            f' description: {{r_d_{i}}}, priority: {{r_p_{i}}},'
            f' is_default: {{r_dflt_{i}}}, platform: {{r_pf_{i}}}}}}}'
        )
        params[f'r_s_{i}'] = slug
        params[f'r_n_{i}'] = name
        params[f'r_d_{i}'] = description
        params[f'r_p_{i}'] = priority
        params[f'r_dflt_{i}'] = is_default
        params[f'r_pf_{i}'] = slug in PLATFORM_ROLES
        for j, perm_name in enumerate(permission_names):
            grant_maps.append(
                f'{{{{slug: {{r_s_{i}}}, perm: {{g_{i}_{j}}}}}}}'
            )
            params[f'g_{i}_{j}'] = perm_name

    query: str = (
        'UNWIND [' + ', '.join(role_maps) + '] AS role '
        'OPTIONAL MATCH (existing:Role {{slug: role.slug}}) '
        'WITH role, existing '
        'MERGE (r:Role {{slug: role.slug}}) '
        'SET r.name = role.name, '
        'r.description = role.description, '
        'r.priority = role.priority, '
        'r.is_default = role.is_default, '
        'r.platform = role.platform, '
        'r.is_system = true '
        'RETURN sum(CASE WHEN existing IS NULL THEN 1 ELSE 0 END) '
        'AS created'
    )
    records = await db.execute(query, params, columns=['created'])
    created_count = 0
    if records:
        raw = graph.parse_agtype(records[0].get('created'))
        created_count = int(raw or 0)

    grant_query: str = (
        'UNWIND [' + ', '.join(grant_maps) + '] AS grant '
        'MATCH (gr:Role {{slug: grant.slug}}) '
        'MATCH (gp:Permission {{name: grant.perm}}) '
        'MERGE (gr)-[:GRANTS]->(gp) '
        'RETURN count(gp) AS granted'
    )
    grant_records = await db.execute(grant_query, params, columns=['granted'])
    granted = 0
    if grant_records:
        raw = graph.parse_agtype(grant_records[0].get('granted'))
        granted = int(raw or 0)
    LOGGER.info(
        'Seeded %d default roles with %d permission grants',
        created_count,
        granted,
    )
    return created_count


async def seed_default_organization(
    db: graph.Graph,
    slug: str = 'default',
    name: str = 'Default',
) -> bool:
    """Seed the organization.

    Creates the organization using MERGE to ensure idempotency.

    Args:
        db: Graph database connection.
        slug: Organization slug (default: 'default').
        name: Organization display name (default: 'Default').

    Returns:
        True if the organization was newly created, False if it
        already existed.

    """
    # Check if the organization already exists
    check_query: typing.LiteralString = (
        'OPTIONAL MATCH '
        '(existing:Organization {{slug: {slug}}}) '
        'RETURN existing IS NULL AS is_new'
    )
    check_records = await db.execute(
        check_query,
        {'slug': slug},
        columns=['is_new'],
    )
    is_new = False
    if check_records:
        raw = graph.parse_agtype(check_records[0].get('is_new'))
        is_new = bool(raw)

    # Merge the organization node. coalesce() gives an id to an
    # organization that an earlier setup created without one.
    description = f'{name} organization'
    merge_query: typing.LiteralString = (
        'MERGE (o:Organization {{slug: {slug}}}) '
        'SET o.id = coalesce(o.id, {id}), '
        'o.name = {name}, '
        'o.description = {description} '
        'RETURN o'
    )
    await db.execute(
        merge_query,
        {
            'slug': slug,
            'id': nanoid.generate(),
            'name': name,
            'description': description,
        },
    )

    if is_new:
        LOGGER.info('Created organization: %s (%s)', name, slug)
    else:
        LOGGER.info('Organization already exists: %s', slug)
    return is_new


async def revoke_platform_grants(db: graph.Graph) -> int:
    """Remove the platform permissions from roles without ``platform``.

    The seed only adds grants, so an install seeded when the ``admin``
    role had all permissions keeps its platform grants. Custom roles can
    have them too. ``load_principal_permissions`` ignores these grants,
    and this function removes them. Idempotent.
    """
    records = await db.execute(
        'MATCH (r:Role)-[g:GRANTS]->(p:Permission) '
        'WHERE (r.platform IS NULL OR r.platform <> true) '
        'AND (p.name IN {names} OR p.name STARTS WITH {prefix}) '
        'DELETE g '
        'RETURN count(g) AS revoked',
        {
            'names': sorted(common_permissions.PLATFORM_PERMISSIONS),
            'prefix': common_permissions.PLATFORM_PERMISSION_PREFIX,
        },
        columns=['revoked'],
    )
    revoked = (
        int(graph.parse_agtype(records[0]['revoked']) or 0) if records else 0
    )
    if revoked:
        LOGGER.info(
            'Removed %d platform grants from non-platform roles', revoked
        )
    return revoked


async def seed_permissions_and_roles(db: graph.Graph) -> dict[str, int]:
    """Seed permissions, prune retired permissions, then seed default
    roles.

    Organization-independent half of :func:`bootstrap_auth_system`, so a
    deployment that only needs to pick up newly declared permissions can
    run it without re-seeding an organization or touching users. The
    call order is load-bearing: ``cleanup_retired_permissions`` and
    ``seed_default_roles`` MATCH the ``Permission`` nodes they grant, so
    ``seed_permissions`` must run first or roles silently come up
    without their GRANTS edges. Idempotent.

    Args:
        db: Graph database connection.

    Returns:
        dict with keys:
            - 'retired': Number of retired permissions removed
            - 'permissions': Number of permissions created
            - 'roles': Number of roles created

    """
    permissions_created = await seed_permissions(db)
    retired = await cleanup_retired_permissions(db)
    roles_created = await seed_default_roles(db)
    await revoke_platform_grants(db)
    return {
        'retired': retired,
        'permissions': permissions_created,
        'roles': roles_created,
    }


async def bootstrap_auth_system(
    db: graph.Graph,
    org_slug: str = 'default',
    org_name: str = 'Default',
) -> dict[str, int | bool]:
    """Complete bootstrap of the authentication system.

    Seeds the organization, permissions, and default roles.
    This operation is idempotent and can be run multiple times
    safely.

    Args:
        db: Graph database connection.
        org_slug: Organization slug (default: 'default').
        org_name: Organization display name (default: 'Default').

    Returns:
        dict with keys:
            - 'organization': Whether the org was created
            - 'permissions': Number of permissions created
            - 'roles': Number of roles created

    """
    LOGGER.info('Starting authentication system bootstrap')

    org_created = await seed_default_organization(db, org_slug, org_name)
    seeded = await seed_permissions_and_roles(db)
    permissions_created = seeded['permissions']
    roles_created = seeded['roles']

    result: dict[str, int | bool] = {
        'organization': org_created,
        'permissions': permissions_created,
        'roles': roles_created,
    }

    LOGGER.info(
        'Bootstrap complete: org created=%s, %d permissions, %d roles',
        org_created,
        permissions_created,
        roles_created,
    )

    return result


async def check_if_seeded(db: graph.Graph) -> bool:
    """Check if the authentication system has been fully seeded.

    Verifies that all standard permissions, default roles, and
    at least one organization exist before reporting the system
    as seeded.  This prevents a partial seed (e.g. permissions
    created but roles missing) from being treated as complete.

    Parameters:
        db: Graph database connection.

    Returns:
        bool: True if the full seed is present, False otherwise.
    """
    query: typing.LiteralString = """
    OPTIONAL MATCH (p:Permission)
    WITH count(p) AS perm_count
    OPTIONAL MATCH (r:Role)
    WITH perm_count, count(r) AS role_count
    OPTIONAL MATCH (o:Organization)
    RETURN perm_count, role_count, count(o) AS org_count
    """
    records = await db.execute(
        query,
        columns=['perm_count', 'role_count', 'org_count'],
    )
    if not records:
        return False
    perm_count = graph.parse_agtype(
        records[0].get('perm_count'),
    )
    role_count = graph.parse_agtype(
        records[0].get('role_count'),
    )
    org_count = graph.parse_agtype(
        records[0].get('org_count'),
    )
    expected_perms = len(STANDARD_PERMISSIONS)
    expected_roles = len(DEFAULT_ROLES)
    return (
        (perm_count or 0) >= expected_perms
        and (role_count or 0) >= expected_roles
        and (org_count or 0) > 0
    )
