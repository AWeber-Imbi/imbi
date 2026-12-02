"""The GitHub plugin — one :class:`Plugin` per package (Architecture v3).

A single :class:`GitHubPlugin` backs every GitHub Integration
(GitHub.com, a GHEC tenant, a GHES appliance — each a configured
instance). Its manifest declares the integration-level ``flavor`` /
``host`` options and the shared credential blob **once**, then binds a
handler for each capability the platform hosts:

* ``identity``        → ``identity.GitHubIdentity``
* ``deployment``      → ``deployment.GitHubDeployment``
* ``lifecycle``       → ``lifecycle.GitHubLifecycle``
* ``webhook-actions`` → :class:`GitHubWebhookActions`
* ``commit-sync``     → ``commits.GitHubCommitSync``
* ``pr-sync``         → ``pull_requests.GitHubPullRequestSync``
"""

from __future__ import annotations

import typing

from imbi.common.plugins.base import (
    ActionDescriptor,
    Capability,
    CredentialField,
    OpsLogTemplate,
    Plugin,
    PluginManifest,
    PluginOption,
    WebhookActionsCapability,
    WebhookSignature,
)
from imbi.plugins.github.commits import (
    GitHubCommitSync,
    sync_commits_descriptor,
    sync_tags_descriptor,
)
from imbi.plugins.github.deployment import GitHubDeployment
from imbi.plugins.github.doctor import GitHubDoctor
from imbi.plugins.github.identity import DEFAULT_SCOPES, GitHubIdentity
from imbi.plugins.github.lifecycle import GitHubLifecycle
from imbi.plugins.github.pull_requests import (
    GitHubPullRequestSync,
    sync_pull_request_reviews_descriptor,
    sync_pull_requests_descriptor,
)
from imbi.plugins.github.secret_provider import GitHubApp

if typing.TYPE_CHECKING:
    from collections import abc


class GitHubWebhookActions(WebhookActionsCapability):
    """Catalog of gateway-dispatched GitHub webhook actions.

    Aggregates the push-driven commit / tag sync and the PR-driven sync
    into one ``webhook-actions`` capability. The host parses
    ``WebhookRule.handler`` as ``"github#<action_name>"``, resolves the
    matching :class:`ActionDescriptor`, and invokes its callable.
    """

    @classmethod
    def actions(cls) -> list[ActionDescriptor]:
        return [
            sync_commits_descriptor,
            sync_tags_descriptor,
            sync_pull_requests_descriptor,
            sync_pull_request_reviews_descriptor,
        ]

    @classmethod
    def signature(cls) -> WebhookSignature:
        # The secret of the GitHub webhook is the Webhook.secret.
        return WebhookSignature(
            header='x-hub-signature-256', prefix='sha256=', secret='webhook'
        )

    @classmethod
    def delivery_id(
        cls, headers: abc.Mapping[str, str], body: bytes
    ) -> str | None:
        # GitHub keeps the X-GitHub-Delivery GUID on a redelivery.
        return headers.get('x-github-delivery')


# Integration-level options, asked once per Integration.
_OPTIONS: list[PluginOption] = [
    PluginOption(
        name='flavor',
        label='Flavor',
        description=(
            'github (github.com), GitHub Enterprise Cloud (ghec), or '
            'GitHub Enterprise Server (ghes).'
        ),
        type='string',
        choices=['github', 'ghec', 'ghes'],
        required=True,
    ),
    PluginOption(
        name='host',
        label='Host',
        description=(
            'Tenant host (tenant.ghe.com) for ghec or the appliance '
            'hostname for ghes; ignored for github.'
        ),
        type='string',
    ),
    PluginOption(
        name='mainline_branches',
        label='Mainline branches (space-separated)',
        description=(
            'Branch names your repos deploy from, which therefore never '
            'name a GitHub Release.  Deployment resync skips the release '
            'lookup for a deployment whose ref is one of these instead of '
            'issuing a request that is certain to 404 -- a repo deploying '
            'off its default branch would otherwise pay for one doomed '
            'lookup per deployment row.  Commas or spaces both separate; '
            'leave blank for the ``main master`` default.'
        ),
        type='string',
        required=False,
        default='main master',
    ),
    PluginOption(
        name='active_scan_limit',
        label='Active deployment scan limit',
        description=(
            'How many deployments per environment the active-state scan '
            'walks, newest-first, looking for the newest one whose latest '
            'status is success.  Each row costs one status request.  Raise '
            'it for repos whose environments see long runs of failed or '
            'superseded deploys, where the live deployment sits deeper in '
            'the history; hitting the limit reports the active deployment '
            'as unknown rather than as absent.  Values above 100 are '
            'clamped to 100, the most a single GitHub page can carry.  '
            'Leave blank for the default of 10.'
        ),
        type='integer',
        required=False,
        default=10,
    ),
    PluginOption(
        name='set_homepage',
        label='Set repository homepage',
        description=(
            "Set each repository's homepage to the project's Imbi page "
            'when the repository is created or updated.  Turn off to '
            'leave the homepage as it is on GitHub.  The project doctor '
            'skips its homepage check when this is off.'
        ),
        type='boolean',
        required=False,
        default=True,
    ),
]

# The single credential store for the Integration. Every capability of
# the Integration receives this same decrypted blob. GitHub App auth
# (app_id + private_key, optional installation_id) powers the service
# capabilities (commit-sync / pr-sync); the OAuth App client credentials
# (client_id / client_secret) power the identity capability. All are
# optional so, e.g., an identity-only or App-only Integration is valid.
_CREDENTIALS: list[CredentialField] = [
    CredentialField(
        name='access_token',
        label='Personal access token',
        description=(
            'GitHub personal access token used as the bearer credential '
            'for PAT-based integrations (commit / pull-request sync, '
            'deployments, lifecycle). Leave blank when using GitHub App '
            'or OAuth authentication.'
        ),
        required=False,
        secret=True,
    ),
    CredentialField(
        name='app_id',
        label='GitHub App ID',
        description='GitHub App identifier used to mint installation tokens.',
        required=False,
        secret=False,
    ),
    CredentialField(
        name='private_key',
        label='GitHub App private key',
        description='App private key, raw PEM or base64-encoded PEM.',
        required=False,
        multiline=True,
    ),
    CredentialField(
        name='installation_id',
        label='GitHub App installation ID',
        description=(
            'Optional. When unset, the installation is discovered from the '
            'target repository.'
        ),
        required=False,
        secret=False,
    ),
    CredentialField(
        name='client_id',
        label='OAuth client ID',
        description='OAuth App client id for the identity capability.',
        required=False,
        secret=False,
    ),
    CredentialField(
        name='client_secret',
        label='OAuth client secret',
        description='OAuth App client secret for the identity capability.',
        required=False,
    ),
]

# Capability-scoped options for deployments. Only the artifact-creation
# stage is configured here -- the deploy stage takes its per-environment
# payload from the USES edge's ``env_payloads``, not from these.
_DEPLOYMENT_OPTIONS: list[PluginOption] = [
    PluginOption(
        name='artifact_workflow',
        label='Release workflow',
        description=(
            'Workflow dispatched to build the release artifact before a '
            'deployment is triggered -- a workflow file name '
            '(``release.yml``) or its numeric id.  The workflow must '
            'declare ``on: workflow_dispatch`` and exist on the default '
            "branch, or GitHub can't resolve it.  Leave blank for "
            'projects whose artifacts are built outside Imbi; promotes '
            'then deploy an artifact that must already exist.'
        ),
        type='string',
        required=False,
    ),
    PluginOption(
        name='artifact_version_input',
        label='Version input name',
        description=(
            'Name of the ``workflow_dispatch`` input the release version '
            'is passed under.  Defaults to ``version``.  Set this when '
            'the workflow names it something else (e.g. ``tag``).  Note '
            'GitHub accepts at most 10 inputs per dispatch.'
        ),
        type='string',
        required=False,
        default='version',
    ),
]

# Capability-scoped options for repository lifecycle. Values live in
# ``Integration.capabilities['lifecycle'].options`` (layered with any
# per-project-type / per-project USES-edge overrides) and arrive on
# ``ctx.capability_options``.
_LIFECYCLE_OPTIONS: list[PluginOption] = [
    PluginOption(
        name='archive_target_org',
        label='Transfer to org on archive',
        description=(
            'When set, repos are transferred to this organization before '
            'being archived.  Useful for moving sunset projects into a '
            'dedicated "archive" org so they no longer count against your '
            "primary org's repo quota or surface in default searches.  "
            'Leave blank to archive in place.  Requires admin permission '
            'on both the source repo and the destination organization.'
        ),
        type='string',
        required=False,
    ),
    PluginOption(
        name='create_org',
        label='Default org for repo creation',
        description=(
            'Org used by project creation (and the relocate-target '
            'preview) when no per-project-type override matches in '
            '``org_mapping``.  Supports the template variables '
            '``${project_slug}``, ``${org_slug}``, ``${team_slug}``, '
            '``${project_type_slug}``, ``${project_id}``.  Leave blank '
            'to skip create / relocate when no mapping matches.'
        ),
        type='string',
        required=False,
    ),
    PluginOption(
        name='create_visibility',
        label='Visibility for created repos',
        description=(
            'Visibility applied to repos created by project creation.  '
            'Leave blank to follow the Integration flavor: ``internal`` '
            'on a GHEC tenant or GHES appliance, ``public`` on '
            'github.com, which has no internal visibility.  Set a value '
            'to override -- note that an org forbidding public repos '
            'rejects ``public`` with a 422.'
        ),
        type='string',
        choices=['private', 'internal', 'public'],
        required=False,
    ),
    PluginOption(
        name='org_mapping',
        label='Project-type to org overrides',
        description=(
            'Per-project-type-slug overrides for the target GitHub org.  '
            'The first ``project_type_slug`` that has a mapping wins '
            'over ``create_org``.  Use this when different project types '
            'live in different orgs (e.g. ``api`` → ``aweber-services``, '
            '``library`` → ``aweber-libs``).'
        ),
        type='mapping',
        required=False,
    ),
]

# Capability-scoped options for the identity capability.
_IDENTITY_OPTIONS: list[PluginOption] = [
    PluginOption(
        name='default_scopes',
        label='Default scopes (space-separated)',
        type='string',
    ),
]

_LIFECYCLE_EVENTS: list[str] = [
    'created',
    'updated',
    'archived',
    'unarchived',
    'deleted',
    'relocated',
]

# Templates for the operations-log JSON payload the API writes from
# ``_record_deployment_event`` in imbi-api: ``{action, plugin_slug,
# run_url, release_url, from_environment}``.  Row-level fields
# ``version`` and ``environment`` are also in scope.
_OPS_LOG_TEMPLATES: dict[str, OpsLogTemplate] = {
    'deploy': OpsLogTemplate(
        label='Deployed {{version}} to {{environment}}',
        summary='deployed',
    ),
    'redeploy': OpsLogTemplate(
        label='Re-deployed {{version}} to {{environment}}',
        summary='re-deployed',
    ),
    'promote': OpsLogTemplate(
        label=(
            'Promoted {{from_environment}} to {{environment}} as {{version}}.'
        ),
        summary='promoted',
    ),
    'resync': OpsLogTemplate(
        label='Recorded {{version}} deploy in {{environment}}',
        summary='recorded a deploy in',
    ),
}


class GitHubPlugin(Plugin):
    """One plugin per package; the manifest is the complete declaration."""

    manifest = PluginManifest(
        slug='github',
        name='GitHub',
        icon='si-github',
        description=(
            'GitHub integration for identity, deployments, repository '
            'lifecycle, and commit / pull-request history sync across '
            'github.com, GHEC, and GHES.'
        ),
        auth_type='oauth2',
        options=_OPTIONS,
        credentials=_CREDENTIALS,
        capabilities=[
            Capability(
                kind='identity',
                label='Sign in with GitHub',
                description='GitHub OAuth App identity provider.',
                options=_IDENTITY_OPTIONS,
                default_enabled=False,
                project_scoped=False,
                hints={
                    'login_capable': True,
                    'default_scopes': DEFAULT_SCOPES,
                    'widget_text': (
                        'Connect to enable functionality such as '
                        'pull-request visibility, project creation, and '
                        'deployments.'
                    ),
                },
                handler=GitHubIdentity,
            ),
            Capability(
                kind='deployment',
                label='Deployments',
                description=(
                    'Drive GitHub Deployments and record GitHub Releases '
                    'so environment protection rules apply server-side, '
                    'and dispatch the release workflow that builds the '
                    'artifact a deployment needs.'
                ),
                options=_DEPLOYMENT_OPTIONS,
                hints={'supports_deployment_sync': True},
                handler=GitHubDeployment,
            ),
            Capability(
                kind='lifecycle',
                label='Repository lifecycle',
                description=(
                    'Create, rename, archive, transfer, or delete the '
                    'matching repository on project lifecycle changes.'
                ),
                options=_LIFECYCLE_OPTIONS,
                hints={
                    'supports_lifecycle_sync': True,
                    'lifecycle_events': _LIFECYCLE_EVENTS,
                },
                handler=GitHubLifecycle,
            ),
            Capability(
                kind='webhook-actions',
                label='Webhook actions',
                description=(
                    'Gateway-dispatched commit, tag, and pull-request '
                    'sync from GitHub webhook deliveries.'
                ),
                handler=GitHubWebhookActions,
            ),
            Capability(
                kind='commit-sync',
                label='Commit history sync',
                description=(
                    'Ingest commit and tag history into ClickHouse for '
                    'analytics.'
                ),
                handler=GitHubCommitSync,
            ),
            Capability(
                kind='pr-sync',
                label='Pull request sync',
                description=(
                    'Ingest pull-request history into ClickHouse for '
                    'analytics.'
                ),
                handler=GitHubPullRequestSync,
            ),
            Capability(
                kind='analysis',
                label='Project doctor',
                description=(
                    'Validate the GitHub repository link (EXISTS_IN edge) '
                    'against the live GitHub API — identifier, canonical '
                    'URL shape, dashboard / github-repository links, and '
                    "the repository homepage pointing at the project's "
                    'Imbi page — and offer one-click repairs.'
                ),
                handler=GitHubDoctor,
            ),
        ],
        ops_log_templates=_OPS_LOG_TEMPLATES,
        secret_providers=[GitHubApp],
    )
