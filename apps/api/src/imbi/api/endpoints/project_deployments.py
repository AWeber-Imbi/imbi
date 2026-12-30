"""Project deployment plugin endpoints.

Pass-through endpoints that resolve the project's ``plugin_type='deployment'``
plugin and call its handler methods.  Covers ref / commit discovery,
comparison, ``deploy`` / ``redeploy`` workflow dispatch (Phase 1), and
the ``promote`` flow with AI-drafted release notes plus tag + Release
upsert (Phase 2).

See ``docs/deployments-plan.md`` for the full design.
"""

import asyncio
import collections.abc
import datetime
import functools
import hashlib
import importlib.resources
import json
import logging
import re
import textwrap
import typing

import fastapi
import httpx
import nanoid
import pydantic
from valkey import asyncio as valkey

from imbi.api import (
    blueprint_values,
    component_facts,
    deploy_approvals,
    release_periods,
    stage_approvals,
)
from imbi.api.auth import autonomous, permissions, principals
from imbi.api.commit_sync import queue as commit_sync_queue
from imbi.api.commit_sync import service as commit_sync_service
from imbi.api.deployment_sync import queue as deployment_sync_queue
from imbi.api.deployment_sync import service as deployment_sync_service
from imbi.api.endpoints import _local_time
from imbi.api.endpoints._helpers import (
    deployed_operation_log,
    fetch_or_404,
    lookup_project_links,
    lookup_project_organization_id,
    lookup_project_owner,
    lookup_project_slugs,
    lookup_project_type_slugs,
    persist_link_writeback,
)
from imbi.api.endpoints.releases import (
    CLEAR_PROMOTE_OF_R,
    AppendOutcome,
    ReleaseEnvironmentEdgeResponse,
    append_deployment_event,
    claim_release_tag,
    release_lock_key,
)
from imbi.api.identity import attribution
from imbi.api.identity.host_integration import (
    attach_identity,
    call_with_identity_retry,
)
from imbi.api.llm.dependencies import InjectAnthropicClient
from imbi.api.plugins import (
    call_with_timeout,
    host_retry_after,
    release_dispatch,
)
from imbi.api.plugins.resolution import ResolvedCapability, resolve_capability
from imbi.api.release_promote import queue as release_promote_queue
from imbi.api.release_promote import service as release_promote_service
from imbi.api.scoring import OptionalValkeyClient
from imbi.api.scoring import queue as score_queue
from imbi.api.workflows import release_trigger, run_store, shipped
from imbi.api.workflows import tickets as workflow_tickets
from imbi.common import (
    blueprints,
    clickhouse,
    graph,
    iggy,
    llm,
    versioning,
)
from imbi.common import deployments as deployment_nodes
from imbi.common import environments as environment_chains
from imbi.common import models as common_models
from imbi.common.plugins import base as plugin_base
from imbi.common.plugins import decrypt_integration_credentials
from imbi.common.plugins import errors as plugin_errors
from imbi.common.plugins.base import (
    Commit,
    CompareResult,
    DeploymentCapability,
    DeploymentRun,
    EnvironmentDeploymentState,
    PluginContext,
    Ref,
    RemoteDeployment,
    RemoteRelease,
)

LOGGER = logging.getLogger(__name__)

# Tags the release-notes backfill will fetch in one pass. Bounded because
# each one is a remote API call, and only tags missing notes are counted --
# a first sync of a long-lived repo tops out here and the next sync picks up
# where it left off.
_NOTES_BACKFILL_CAP = 25

#: A commit's author as an *identity*: the source host's user (a stable
#: handle the identity connections can resolve) when the sync recorded one,
#: otherwise the raw git author email. Rows attribute to one Imbi user only
#: when they agree on a single value, so the preference order matters.
_AUTHOR_EMAIL_SQL = (
    "coalesce(nullIf(author_user, ''), nullIf(author_email, ''))"
)

#: Every synced tag for a project. Deliberately unfiltered by timestamp:
#: callers rank the full candidate set by the tagged commit's place in
#: the synced history, so a late-synced tag must still be able to reach
#: the head of the list.
_PROJECT_TAGS_SQL = (
    'SELECT name, sha, tagged_at, recorded_at FROM tags FINAL '
    'WHERE project_id = {project_id:String}'
)

project_deployments_router = fastapi.APIRouter(tags=['Project: Deployments'])


# ---------------------------------------------------------------------------
# Request/response models
# ---------------------------------------------------------------------------


class DeployActionRequest(pydantic.BaseModel):
    """Body for ``POST /deployments`` with ``action='deploy'|'redeploy'``."""

    action: typing.Literal['deploy', 'redeploy']
    environment: str
    committish: str
    ref_label: str | None = None
    inputs: dict[str, str] | None = None
    #: Operator acknowledgement that ``committish`` has a failing CI run.
    #: Without it a red commit is refused with a 409; with it the deploy
    #: proceeds (see :func:`_assert_ci_not_failing`).  A rollback is a
    #: ``redeploy``, so it is gated the same way: the gate asks about the
    #: ref being shipped, not about why it is being shipped, and a
    #: rollback onto a red ref costs one acknowledgement.  Only ``fail``
    #: is gated -- ``unknown`` means CI never ran or the token cannot
    #: read check-runs, which must not stand in for a failure.
    acknowledge_ci_failure: bool = False


#: A tag that a Release can claim: not empty and not only whitespace,
#: which both count as no tag.  The value is not changed.
ReleaseTag = typing.Annotated[str, pydantic.StringConstraints(pattern=r'\S')]


class PromoteActionRequest(pydantic.BaseModel):
    """Body for ``POST /deployments`` with ``action='promote'``.

    Cuts a new tag at ``from_committish`` (the build being promoted),
    then dispatches the workflow with the tag as the ref.  The GitHub
    Release is *not* created here -- it is the ratification of a
    successful rollout, published later through
    ``POST /deployments/releases/{tag}/publish`` (see
    :func:`publish_release`).
    """

    action: typing.Literal['promote']
    from_environment: str
    to_environment: str
    from_committish: str
    tag: ReleaseTag
    release_name: str | None = None
    release_notes_markdown: str = ''
    prerelease: bool = False
    #: Operator acknowledgement that ``from_committish`` has a failing CI
    #: run.  Without it a red commit is refused with a 409; with it the
    #: promote proceeds and the override is recorded (see
    #: :func:`_assert_ci_not_failing`).  Only ``fail`` is gated -- an
    #: ``unknown`` status means CI never ran or the token cannot read
    #: check-runs, which must not stand in for a failure.
    acknowledge_ci_failure: bool = False


DeploymentRequestBody = typing.Annotated[
    DeployActionRequest | PromoteActionRequest,
    pydantic.Field(discriminator='action'),
]


class DeploymentTriggerResponse(pydantic.BaseModel):
    """Response shape for a successful deploy/redeploy/promote action."""

    run: DeploymentRun
    plugin_id: str
    plugin_slug: str
    recorded: bool = False
    release_url: str | None = None
    tag: str | None = None
    # Human-readable narrative for any non-fatal failure encountered
    # while running the per-environment promote steps (e.g. the GitHub
    # Deployments POST returned 422 because the repo's ``on: deployment``
    # workflow isn't wired up yet).  The promote itself still records a
    # DeploymentEvent; the UI surfaces this as an amber inline note.
    warning: str | None = None
    #: Set only on the dispatch-driven promote path (the project has a
    #: Release workflow configured).  ``'building'`` means the response
    #: went out while the release build was still running and the
    #: Deployment does not exist yet -- the UI polls
    #: ``GET /deployments/promote-status`` from here rather than treating
    #: ``run`` as a live rollout.  ``None`` marks the legacy path, where
    #: the Deployment was created inline and ``run`` is already real.
    phase: typing.Literal['building'] | None = None
    #: The dispatched workflow run, when there is one.
    artifact_run_id: str | None = None
    artifact_run_url: str | None = None
    #: ``False`` when the build was dispatched but no watcher could be
    #: enqueued (Valkey down).  The build still runs; Imbi just won't
    #: finish the promote on its own, so the UI must say so.
    watched: bool = True


class DraftReleaseNotesRequest(pydantic.BaseModel):
    """Body for ``POST /deployments/draft-release-notes``."""

    base_sha: str
    head_sha: str
    last_tag: str | None = None
    #: Draft again and replace the saved draft, instead of returning it.
    regenerate: bool = False


SemverBump = typing.Literal['major', 'minor', 'patch']


class DraftReleaseNotes(pydantic.BaseModel):
    """The structured payload Claude returns for a release-notes draft."""

    bump: SemverBump
    version: str
    reasoning: str
    notes_markdown: str


class DraftReleaseNotesResponse(pydantic.BaseModel):
    """Response shape for the release-notes drafting endpoint."""

    bump: SemverBump
    version: str
    reasoning: str
    notes_markdown: str
    degraded: bool = False
    degraded_reason: llm.DegradedReason | None = None
    commits_considered: int = 0


class ResyncProjectError(pydantic.BaseModel):
    """One non-fatal failure encountered during a resync."""

    project_id: str | None = None
    environment: str | None = None
    detail: str


class ResyncSummary(pydantic.BaseModel):
    """Aggregate counts returned by a resync run.

    ``observed`` is the number of remote deployments the plugin returned;
    ``releases_created`` / ``releases_updated`` count distinct
    ``Release`` nodes affected; ``events_recorded`` counts the
    ``DeploymentEvent`` rows actually appended (dedupe-suppressed rows
    do not count); ``events_skipped`` counts rows the dedupe path
    short-circuited.
    """

    projects: int = 0
    observed: int = 0
    releases_created: int = 0
    releases_updated: int = 0
    events_recorded: int = 0
    events_skipped: int = 0
    errors: list[ResyncProjectError] = []
    #: How many environments fell into each active-state difference
    #: category (see :func:`_classify_active_state`).  ``None`` when the
    #: plugin cannot report currency or the comparison itself failed.
    #: Observation only -- nothing is written from it.
    active_state: dict[str, int] | None = None


class PromotionOption(pydantic.BaseModel):
    """One promotion gap for the popover.

    Pairs a from-env (whose current SHA we'd promote) with a to-env
    (the target).  ``commits_pending`` is the size of the
    ``from..to`` compare; ``None`` means we couldn't ask the plugin
    (e.g. no current release on either side).
    """

    from_environment: str
    to_environment: str
    from_version: str | None = None
    to_version: str | None = None
    from_sha: str | None = None
    to_sha: str | None = None
    commits_pending: int | None = None
    #: Whether a userless principal may promote into the to-env. Lets an
    #: autonomous caller enumerate what it may touch and log "staging is
    #: not autonomous-enabled, skipping" instead of generating a 403
    #: every poll cycle.
    to_allow_autonomous: bool = False


class CommitCheckStatus(pydantic.BaseModel):
    """Live rolled-up CI status for one commit.

    Backs the promote / release forms' pre-flight warning.  Read live from
    the plugin rather than from the synced ``commits`` table because it is
    the same call the promote gate itself makes -- a banner sourced from
    the (possibly lagging) sync could tell the operator the commit is
    green and then have the promote refused.
    """

    committish: str
    ci_status: plugin_base.CheckStatus = 'unknown'


class RecentCommit(pydantic.BaseModel):
    """A commit row read from the ClickHouse ``commits`` table.

    Powers the Releases-tab commit picker / drift list.  ``ci_status``
    is the rolled-up check state captured at sync time (``'unknown'``
    when not yet hydrated).  The table carries no PR number, so none is
    surfaced here.
    """

    sha: str
    short_sha: str
    message: str
    author: str | None = None
    #: Email of the Imbi user the commit author resolves to via identity
    #: attribution (``commits.author_user``), falling back to the git
    #: author's own email when the author maps to no active identity
    #: connection; ``None`` when neither is recorded. Lets the UI link the
    #: author to their profile, render their Gravatar, and -- since the git
    #: *name* varies per commit (a squash merge records the source host's
    #: profile name, a local commit whatever git config holds) -- show one
    #: person under one name down a commit list.
    author_email: str | None = None
    authored_at: datetime.datetime
    ci_status: str = 'unknown'
    url: str | None = None
    #: Per-commit drift verdict from the ClickHouse ``commit_drift``
    #: table; ``None`` when CI never answered for this commit.  Readers
    #: fail closed: only an explicit ``False`` renders as "no drift".
    drift_detected: bool | None = None
    #: Name of the tag pointing directly at this commit (the highest
    #: semver when several do), from the ClickHouse ``tags`` table;
    #: ``None`` for the untagged majority of commits.
    tag: str | None = None


class ReleaseDriftResponse(pydantic.BaseModel):
    """Commits awaiting a release: the delta between the latest tag and HEAD.

    Computed entirely from the ClickHouse ``commits`` / ``tags`` tables.
    ``commits`` is newest-first and capped; ``commits_since_tag`` is the
    exact count (uncapped).  ``suggested_tag`` / ``suggested_bump`` are a
    cheap conventional-commit heuristic the UI can override.
    """

    latest_tag: str | None = None
    latest_tag_sha: str | None = None
    latest_tag_at: datetime.datetime | None = None
    head_sha: str | None = None
    commits_since_tag: int = 0
    commits: list[RecentCommit] = []
    suggested_bump: SemverBump = 'patch'
    suggested_tag: str = 'v0.1.0'


#: What is holding a release up. Phase 1 treats these as labels only:
#: nothing behaves differently per type.
BlockerType = typing.Literal[
    'build-failure',
    'drift',
    'product-review',
    'qa',
    'deploy-order',
    'dependency',
    'manual',
]

#: Free text on a blocker -- the reason it exists or the note explaining
#: how it was resolved. Required to be non-empty wherever it is required
#: at all: whoever hits the 409 needs to know why without going to ask.
BlockerText = typing.Annotated[
    str,
    pydantic.StringConstraints(
        strip_whitespace=True, min_length=1, max_length=500
    ),
]


class ReleaseBlocker(pydantic.BaseModel):
    """One thing standing between a release and shipping."""

    id: str
    type: BlockerType = 'manual'
    description: str
    #: The handle an outside process files its blocker under, so the same
    #: process can find and resolve it later without having stored an
    #: Imbi id.
    external_ref: str | None = None
    status: typing.Literal['open', 'resolved'] = 'open'
    created_at: datetime.datetime | None = None
    created_by: str | None = None
    resolved_at: datetime.datetime | None = None
    resolved_by: str | None = None
    resolution_note: str | None = None


class ReleaseHistoryEntry(pydantic.BaseModel):
    """One published release: a ClickHouse tag joined to its Release node."""

    tag: str
    sha: str
    short_sha: str
    published_at: datetime.datetime | None = None
    author: str | None = None
    #: Email of the Imbi user who cut the release (the ``Release`` node's
    #: ``created_by`` principal); ``None`` for tags with no Imbi-resolved
    #: author. Lets the UI link the author to their profile + Gravatar.
    author_email: str | None = None
    #: ``'pass' | 'fail' | 'warn' | 'unknown' | 'not_applicable'``.
    #: ``'not_applicable'`` means nothing could answer for this release --
    #: a project with no environments has no synced deployment history to
    #: read a status from, no CI attributes naming this commit, and no
    #: usable check-runs answer.  Distinct from ``'unknown'``, which
    #: claims the question was asked and came back empty (#211).
    ci_status: str = 'unknown'
    title: str | None = None
    notes_markdown: str | None = None
    release_url: str | None = None
    tag_url: str | None = None
    package_url: str | None = None
    #: ``False`` when Imbi holds a ``Release`` node for the tag but the
    #: tag itself has not been synced from the repository: a release
    #: still being cut or one whose build failed before the tag was
    #: pushed.  Such an entry's ``sha`` is the node's committish and it
    #: has no ``tag_url``.
    tag_synced: bool = True
    #: ``True`` when the release has at least one open blocker. Deploys
    #: and promotes targeting it are refused with a 409. The
    #: ``blocked_*`` fields mirror the newest open blocker so callers
    #: written against the single-reason shape keep working; ``blockers``
    #: is the full list.
    blocked: bool = False
    blocked_reason: str | None = None
    blocked_by: str | None = None
    blocked_at: datetime.datetime | None = None
    blockers: list[ReleaseBlocker] = []
    #: Set when the release was cut over a *failing* CI run that an
    #: operator explicitly acknowledged (ENG-102).  ``ci_status`` above is
    #: the commit's CI state as it stands *now*; this is the record of what
    #: was known, and decided, at promote time -- the two differ once a
    #: re-run turns the commit green after the fact.
    ci_override_by: str | None = None
    ci_override_at: datetime.datetime | None = None
    #: CI's drift verdict for the release's own commit, ingested from
    #: git notes on ``refs/notes/imbi-drift``.  ``None`` means no note
    #: has been seen yet -- a real state, because CI pushes notes
    #: asynchronously to a separate ref.
    drift_detected: bool | None = None


class ReleaseBlockRequest(pydantic.BaseModel):
    """Body for ``POST /deployments/releases/{tag}/block``."""

    model_config = pydantic.ConfigDict(extra='forbid')

    reason: BlockerText


class ReleaseBlockResponse(pydantic.BaseModel):
    """Block state for a release after a block / unblock."""

    tag: str
    blocked: bool
    blocked_reason: str | None = None
    blocked_by: str | None = None
    blocked_at: datetime.datetime | None = None


class BlockerCreateRequest(pydantic.BaseModel):
    """Body for ``POST /deployments/releases/{tag}/blockers``."""

    model_config = pydantic.ConfigDict(extra='forbid')

    type: BlockerType = 'manual'
    description: BlockerText
    #: Supplying one makes creation idempotent: a second post with the
    #: same reference updates the open blocker already filed under it
    #: instead of stacking another onto the release.
    external_ref: (
        typing.Annotated[
            str,
            pydantic.StringConstraints(
                strip_whitespace=True, min_length=1, max_length=200
            ),
        ]
        | None
    ) = None


class BlockerUpdateRequest(pydantic.BaseModel):
    """Body for ``PATCH .../releases/{tag}/blockers/{blocker_id}``.

    Both fields are optional; omitting one leaves it as it stands.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    type: BlockerType | None = None
    description: BlockerText | None = None


class BlockerResolveRequest(pydantic.BaseModel):
    """Body for ``POST .../blockers/{blocker_id}/resolve``."""

    model_config = pydantic.ConfigDict(extra='forbid')

    resolution_note: BlockerText | None = None


class ReleasePublishRequest(pydantic.BaseModel):
    """Body for ``POST /deployments/releases/{tag}/publish``.

    Every field is optional: the release title and notes come from the
    ``Release`` node being ratified, so a caller that knows only the tag
    (the gateway, reacting to a successful deployment) posts an empty
    body.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    prerelease: bool = False


class ReleasePublishResponse(pydantic.BaseModel):
    """Result of ratifying a ``Release`` on the remote."""

    tag: str
    published: bool
    release_url: str | None = None
    warning: str | None = None


class ReleaseCutRequest(pydantic.BaseModel):
    """Body for ``POST /deployments/releases/cut``.

    Cuts a git tag + GitHub release at ``committish`` with no deployment
    step -- the build-and-release-only (library / image) flow.
    """

    committish: str
    tag: ReleaseTag
    release_name: str | None = None
    release_notes_markdown: str = ''
    prerelease: bool = False
    #: Same gate as the promote path; see
    #: :attr:`PromoteActionRequest.acknowledge_ci_failure`.
    acknowledge_ci_failure: bool = False


class ReleaseCutResponse(pydantic.BaseModel):
    """Response shape for a successful ``releases/cut`` action."""

    tag: str
    release_url: str | None = None
    committish: str
    recorded: bool = False
    warning: str | None = None
    #: Set when the project has a Release workflow configured, in which
    #: case the tag and the remote Release do not exist yet -- the
    #: dispatched build creates them.  ``release_url`` is therefore
    #: ``None`` here, and the UI polls
    #: ``GET /deployments/promote-status`` instead of linking straight to
    #: a release.  ``None`` marks the inline path, where both already
    #: exist by the time this returns.
    phase: typing.Literal['building'] | None = None
    artifact_run_id: str | None = None
    artifact_run_url: str | None = None
    watched: bool = True


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _resolve_and_context(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    *,
    source: str | None = None,
    environment: str | None = None,
    best_effort_identity: bool = False,
    caller: permissions.AuthContext | None = None,
) -> tuple[ResolvedCapability, PluginContext, dict[str, str]]:
    """Common boilerplate: resolve plugin, attach identity, build creds.

    The identity/service-credential fork is keyed on the **principal**,
    not the call site.  When ``auth`` carries no user there can be no
    ``IdentityConnection`` -- the record is keyed ``{integration_id,
    user_id}`` and only the interactive OAuth flow ever writes one -- so
    a missing connection is expected rather than an error, and
    credential resolution falls back to the Integration's own service
    credentials (a PAT or a GitHub App installation token).  Answering a
    machine with ``401 identity_required`` would be a category error:
    that challenge exists to make a browser render a Connect button.

    An *authenticated* userless principal pays for that fallback with
    the gates in :mod:`imbi.api.auth.autonomous` --
    ``integration:act-as-service``, enforced here so every deployment
    endpoint inherits it rather than each remembering to.  Membership in
    the organization that owns the project is checked before this, by
    ``PROJECT_MEMBER`` on the project routes (#1138).  Imbi's own
    in-process workers are exempt (see
    :func:`~imbi.api.auth.autonomous.is_autonomous`).

    ``best_effort_identity`` remains for callers that want the fallback
    even with a user present (the resync / backfill / promote-watcher
    paths), and is now a superset of, rather than a substitute for, the
    userless branch.
    """
    resolved = await resolve_capability(db, project_id, 'deployment', source)

    # Before any plugin work or credential decryption: a principal that
    # may not act here should learn so from one graph read.
    for principal in (auth, caller):
        if principal is not None and autonomous.is_autonomous(principal):
            autonomous.require_act_as_service(
                principal, integration_id=resolved.integration_id
            )

    project_slug, team_slug, org_id = await lookup_project_owner(
        db, project_id
    )
    project_links = await lookup_project_links(db, project_id)
    project_type_slugs = await lookup_project_type_slugs(db, project_id)
    # Per-env payload pulled off the USES_PLUGIN edge (plan: release-train
    # env flags).  The env_payloads dict is keyed by env slug and the
    # value is shallow-merged into GitHub Deployment ``payload`` (workflow
    # inputs) at trigger time.  Empty dict when there is no env in scope
    # or no per-env payload is configured -- plugin authors should treat
    # absent keys as "no extra inputs".
    environment_config: dict[str, typing.Any] = {}
    if environment and resolved.env_payloads:
        environment_config = dict(resolved.env_payloads.get(environment, {}))
    ctx = PluginContext(
        project_id=project_id,
        project_slug=project_slug,
        org_slug=org_slug,
        org_id=org_id,
        team_slug=team_slug,
        environment=environment,
        integration_slug=resolved.integration_slug,
        assignment_options=resolved.capability_options,
        integration_options=resolved.integration_options,
        capability_options=resolved.capability_options,
        environment_config=environment_config,
        project_links=project_links,
        project_type_slugs=project_type_slugs,
    )
    # Not named ``userless``: it is deliberately true for the backfill
    # and resync paths, which pass ``best_effort_identity`` with a real
    # user present.  What it selects is the *service-credential*
    # fallback, not the absence of a user -- ``autonomous.is_userless``
    # answers that question, and only it drives the gates above.
    service_fallback = best_effort_identity or autonomous.is_userless(auth)
    if service_fallback:
        ctx = await _attach_identity_best_effort(db, ctx, resolved, auth)
    else:
        ctx = await attach_identity(db, ctx, resolved, auth)

    if ctx.identity and ctx.identity.access_token:
        credentials: dict[str, str] = {
            'access_token': ctx.identity.access_token,
        }
    else:
        credentials = decrypt_integration_credentials(
            resolved.encrypted_credentials
        )
        if not _has_service_credentials(
            credentials, allow_app=service_fallback
        ):
            # The one row of the error contract that stays a 5xx: a
            # missing credential is one operator action away from being
            # fixed, so a retry is not unreasonable.
            raise fastapi.HTTPException(
                status_code=503,
                detail={
                    'error': 'no_service_credential',
                    'message': (
                        'No deployment credentials available: bind an '
                        'identity or configure a service-account token.'
                    ),
                    'integration_id': resolved.integration_id,
                },
            )
    return resolved, ctx, credentials


async def _attach_identity_best_effort(
    db: graph.Graph,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    auth: permissions.AuthContext,
) -> PluginContext:
    """Attach the actor's identity when available, else proceed without.

    Resync backfills historical remote activity and must not hard-fail
    when the acting principal (or a headless sweep) has no per-user
    identity connection.  On ``identity_required`` we keep the actor
    stamped and let the caller fall back to the Integration's service
    credentials.
    """
    try:
        return await attach_identity(db, ctx, resolved, auth)
    except fastapi.HTTPException as exc:
        detail: object = exc.detail
        if not (
            isinstance(detail, dict)
            and typing.cast('dict[str, object]', detail).get('error')
            == 'identity_required'
        ):
            raise
        LOGGER.debug(
            'No identity connection for the deployment integration on '
            'project %s; falling back to service credentials',
            ctx.project_id,
        )
        actor_user_id = auth.user.id if auth.user else None
        return ctx.model_copy(update={'actor_user_id': actor_user_id})


def _has_service_credentials(
    credentials: dict[str, str], *, allow_app: bool
) -> bool:
    """Whether *credentials* carry a usable non-identity secret.

    A PAT (``access_token``/``token``) always qualifies.  GitHub App
    credentials (``app_id`` + ``private_key``) qualify only when
    ``allow_app`` is set -- a call that has already elected the service
    fallback, where minting an installation token is the intended
    behaviour rather than a silent substitute for the user's own token.
    It is not a security boundary on its own: a PAT configured on the
    same Integration qualifies unconditionally, so ``allow_app`` only
    decides whether an App-credentialed Integration can do what a
    PAT-credentialed one already does on that path.  The boundary is
    ``autonomous.is_userless`` and the gates it drives.
    """
    if credentials.get('access_token') or credentials.get('token'):
        return True
    return allow_app and bool(
        credentials.get('app_id') and credentials.get('private_key')
    )


async def _resolve_tag_formats(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    *,
    include_project: bool = True,
) -> list[common_models.TagFormat]:
    """Resolve the effective release/deploy tag-format policy.

    The most specific level that configures ``tag_formats`` applies:
    the project itself, then its type(s) (unioned across types), then
    the organization. When none configures any, the result is empty --
    meaning "no restriction" (see ``versioning.matches_tag_formats``).
    A level whose stored formats are all malformed is skipped.  Set
    ``include_project`` to ``False`` for what the project inherits.
    """
    query: typing.LiteralString = (
        'MATCH (o:Organization {{slug: {org_slug}}})'
        ' OPTIONAL MATCH (p:Project)-[:OWNED_BY]->(:Team)-[:BELONGS_TO]->(o)'
        ' WHERE p.id = {project_id}'
        ' OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)-[:BELONGS_TO]->(o)'
        ' WITH o, p, collect(pt.tag_formats) AS pt_formats'
        ' RETURN o.tag_formats AS org_formats, pt_formats,'
        ' p.tag_formats AS project_formats'
    )
    try:
        records = await db.execute(
            query,
            {'org_slug': org_slug, 'project_id': project_id},
            columns=['org_formats', 'pt_formats', 'project_formats'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug('Tag-format lookup failed', exc_info=True)
        return []
    if not records:
        return []

    record = records[0]
    pt_raw = graph.parse_agtype(record.get('pt_formats'))
    pt_entries: list[object] = []
    if isinstance(pt_raw, list):
        for entry in typing.cast(list[object], pt_raw):
            if isinstance(entry, list):
                pt_entries.extend(typing.cast(list[object], entry))

    # A level whose stored formats are all malformed must inherit the
    # next level's gate, not disable enforcement.
    for raw in (
        graph.parse_agtype(record.get('project_formats'))
        if include_project
        else None,
        pt_entries,
        graph.parse_agtype(record.get('org_formats')),
    ):
        formats = _validate_tag_formats(raw)
        if formats:
            return formats
    return []


def _validate_tag_formats(raw: object) -> list[common_models.TagFormat]:
    """Validate a stored format list, dropping (and logging) bad entries."""
    formats: list[common_models.TagFormat] = []
    if not isinstance(raw, list):
        return formats
    for entry in typing.cast(list[object], raw):
        try:
            formats.append(common_models.TagFormat.model_validate(entry))
        except pydantic.ValidationError:
            LOGGER.warning('Skipping invalid stored tag format: %r', entry)
    return formats


class _EnvFlags(typing.NamedTuple):
    """Release-train flags resolved from an ``Environment`` node.

    ``found`` is ``False`` when the environment slug doesn't match any
    node in the graph; callers raise 404 in that case rather than
    accidentally treating the env as deploy-and-promote-disabled.
    """

    found: bool
    can_deploy: bool
    can_promote: bool
    #: Opt-in, so the safe answer is also the default -- an env whose
    #: flags a caller constructs by hand grants an autonomous principal
    #: nothing.
    allow_autonomous: bool = False


async def _load_env_flags(
    db: graph.Graph,
    *,
    org_slug: str,
    env_slug: str,
) -> _EnvFlags:
    """Fetch the release-train flags for one env slug.

    Scoped to the organization so multi-org data with overlapping
    environment slugs (e.g. ``prod`` in two orgs) never reads flags
    from the wrong org.

    Defaults conservative-but-permissive when the stored node predates
    the env-flag migration: ``can_deploy=True`` (no surprise lockouts)
    and ``can_promote=False`` / ``allow_autonomous=False`` (opt-in,
    matching the model defaults).
    """
    query: typing.LiteralString = """
    MATCH (e:Environment {{slug: {env_slug}}})
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    RETURN e.can_deploy AS can_deploy, e.can_promote AS can_promote,
           e.allow_autonomous AS allow_autonomous
    """
    rows = await db.execute(
        query,
        {'env_slug': env_slug, 'org_slug': org_slug},
        ['can_deploy', 'can_promote', 'allow_autonomous'],
    )
    if not rows:
        return _EnvFlags(
            found=False,
            can_deploy=True,
            can_promote=False,
            allow_autonomous=False,
        )
    can_deploy = graph.parse_agtype(rows[0].get('can_deploy'))
    can_promote = graph.parse_agtype(rows[0].get('can_promote'))
    allow_autonomous = graph.parse_agtype(rows[0].get('allow_autonomous'))
    return _EnvFlags(
        found=True,
        can_deploy=True if can_deploy is None else bool(can_deploy),
        can_promote=False if can_promote is None else bool(can_promote),
        allow_autonomous=bool(allow_autonomous),
    )


def _is_already_exists_error(exc: BaseException) -> bool:
    """Return True when exc is a GitHub 422 "already exists" rejection.

    The remote states this two different ways.  ``POST /git/refs`` for a
    tag that is already there answers with a bare
    ``{"message": "Reference already exists"}``, but ``POST /releases``
    for a tag that already carries one answers with the generic
    ``{"message": "Validation Failed", "errors": [{"resource":
    "Release", "code": "already_exists", "field": "tag_name"}]}`` -- so
    the per-error codes have to be inspected as well, or a re-publish of
    an already-ratified release reads as a hard failure instead of the
    idempotent no-op it is.
    """
    if not isinstance(exc, httpx.HTTPStatusError):
        return False
    if exc.response.status_code != 422:
        return False
    try:
        payload = exc.response.json()
    except Exception:  # noqa: BLE001
        return False
    if not isinstance(payload, dict):
        return False
    body = typing.cast(dict[str, typing.Any], payload)
    if 'already exists' in str(body.get('message') or '').lower():
        return True
    errors = body.get('errors')
    if not isinstance(errors, list):
        return False
    return any(
        str(
            typing.cast(dict[str, typing.Any], error).get('code') or ''
        ).lower()
        == 'already_exists'
        for error in typing.cast(list[object], errors)
        if isinstance(error, dict)
    )


def _promote_warning(step: str, exc: BaseException) -> str:
    """Sanitized client-facing warning for a failed promote step.

    Keeps the step name and the exception class for actionability
    (e.g., ``RuntimeError``, ``ClientResponseError``) but withholds
    the raw exception message, which can carry plugin internals.
    Full detail is preserved in logs via ``LOGGER.exception``.
    """
    return f'{step} failed ({type(exc).__name__}); see server logs.'


def _handler(resolved: ResolvedCapability) -> DeploymentCapability:
    """Instantiate and type-narrow the plugin handler."""
    return typing.cast(DeploymentCapability, resolved.capability_cls())


async def _compare_refs(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    *,
    base: str,
    head: str,
) -> CompareResult:
    """``handler.compare`` with the source host's failures mapped to HTTP.

    The host refusing this comparison is a 422, because a retry gets the
    same answer: GitHub's 404 (a ref, or the repo, it cannot find) or 422
    (a comparison it will not compute).  Any other host or transport
    failure is the host failing to answer: 503, with the host's own wait
    as ``Retry-After`` (see :func:`host_retry_after`).
    """
    try:
        return await call_with_timeout(
            handler.compare(ctx, credentials, base=base, head=head)
        )
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (404, 422):
            # GitHub's 404 body is the same "Not Found" for a missing ref,
            # a malformed ref, and an unreachable repo.
            reason = (
                'the source host does not have one of these refs'
                if status == 404
                else 'the source host rejected the comparison'
            )
            raise fastapi.HTTPException(
                status_code=422,
                detail=f'Cannot compare {base}...{head}: {reason}',
            ) from exc
        LOGGER.warning(
            'compare %s...%s for project=%s failed with %s',
            base,
            head,
            ctx.project_id,
            status,
        )
        raise fastapi.HTTPException(
            status_code=503,
            detail=f'Could not reach the source host to compare {base}...'
            f'{head}',
            headers={'Retry-After': host_retry_after(exc.response)},
        ) from exc
    except httpx.HTTPError as exc:
        LOGGER.warning(
            'compare %s...%s for project=%s failed: %r',
            base,
            head,
            ctx.project_id,
            exc,
        )
        raise fastapi.HTTPException(
            status_code=503,
            detail=f'Could not reach the source host to compare {base}...'
            f'{head}',
            headers={'Retry-After': '5'},
        ) from exc


async def _resolve_ci_status(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    committish: str,
) -> plugin_base.CheckStatus:
    """Roll up the CI check-runs status for *committish*.

    Never raises: a plugin that has no CI concept, a token that cannot read
    check-runs, and a transport error all answer ``'unknown'``.  That is
    the whole point -- the caller gates on ``'fail'`` alone, so a failure
    to *ask* must never read as a failing build.
    """
    try:
        return await call_with_timeout(
            handler.get_check_status(
                ctx,
                _resolve_credentials(ctx, credentials),
                committish=committish,
            )
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug(
            'get_check_status failed for %s on project %s; treating the CI '
            'status as unknown',
            committish,
            ctx.project_id,
            exc_info=True,
        )
        return 'unknown'


async def _assert_ci_not_failing(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    auth: permissions.AuthContext,
    *,
    committish: str,
    acknowledged: bool,
    action: str,
) -> plugin_base.CheckStatus:
    """Refuse a promote / release off a red commit unless acknowledged.

    Returns the observed status so the caller can record it alongside the
    release.  This is a warning, not a block: an operator who has seen the
    failure and decided to ship anyway sets ``acknowledged`` and the
    override is recorded (:func:`_set_release_ci_override`).

    An autonomous principal cannot make that acknowledgement -- it
    asserts a human reviewed the failing checks, and none did.  Refused
    up front, before the status is even resolved, so the answer does not
    depend on what CI happens to say this second.

    ``committish`` must be the commit on the default branch, never the tag
    being cut.  Tag-triggered workflow runs skip the test jobs, so a tag
    has no meaningful check status of its own -- gating on it would ask a
    question whose answer is always ``unknown``.

    Only ``'fail'`` gates.  ``'warn'`` (a cancelled or stale run) is not a
    failing build, and ``'unknown'`` means CI never ran or the token lacks
    the scope to look -- treating either as a failure would refuse most
    promotes.
    """
    autonomous.require_no_ci_override(
        auth, acknowledged=acknowledged, committish=committish
    )
    status = await _resolve_ci_status(handler, ctx, credentials, committish)
    if status != 'fail':
        return status
    short = versioning.short_committish(committish)
    if not acknowledged:
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'CI failed for commit {short}. Review the failing checks '
                f'before you {action} it; to {action} it anyway, resubmit '
                'with acknowledge_ci_failure=true.'
            ),
        )
    LOGGER.warning(
        'CI failure overridden: project=%s action=%s commit=%s actor=%s',
        ctx.project_id,
        action,
        short,
        ctx.actor_user_id,
    )
    return status


def _require_deployment_sync_support(resolved: ResolvedCapability) -> None:
    """Raise 400 unless the plugin opts into deployment resync.

    Shared by the enqueue endpoint and the worker-side
    :func:`resync_for_project` so the gate cannot silently diverge.
    """
    deployment_capability = resolved.entry.manifest.get_capability(
        'deployment'
    )
    supports_deployment_sync = bool(
        deployment_capability
        and deployment_capability.hints.get('supports_deployment_sync')
    )
    if not supports_deployment_sync:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Plugin {resolved.plugin_slug!r} does not support '
                'deployment resync.'
            ),
        )


def _resolve_credentials(
    ctx: PluginContext, fallback: dict[str, str]
) -> dict[str, str]:
    """Pick the deployment-call credentials for ``ctx``.

    Prefers the per-user identity's bearer token (so the API call is
    attributed to the human and refreshes apply) and falls back to the
    service-account PAT bound to the plugin instance.  Recomputed
    inside :func:`call_with_identity_retry`'s closure so a refreshed
    identity surfaces the new access token on retry.
    """
    if ctx.identity is not None and ctx.identity.access_token:
        return {'access_token': ctx.identity.access_token}
    return fallback


async def _record_deployment_audit(
    *,
    db: graph.Graph,
    project_id: str,
    project_slug: str,
    environment_slug: str,
    recorded_by: str,
    action: str,
    tag: str | None,
    committish: str,
    plugin_slug: str,
    run_url: str | None,
    external_run_id: str | None = None,
    release_url: str | None = None,
    from_environment: str | None = None,
    ci_status: str = 'unknown',
    ci_override: bool = False,
    credential: str | None = None,
    organization_id: str | None = None,
) -> None:
    """Write a deployment audit row to the ``operations_log``.

    Mirrors the configuration audit pattern in
    ``project_configuration._record_configuration_event`` so the
    project's history pane surfaces deploys/promotes the same way
    it surfaces config changes.  Audit failures intentionally
    propagate so a bad write never silently desyncs the log.

    ``OperationLog.version`` is populated with ``tag if tag else
    committish`` — a single human-friendly display string that the
    operations-log UI can render directly.  ``committish`` is *also*
    recorded as ``commit_sha`` in the audit JSON so the UI can correlate
    a tagged promotion with the untagged deploy of the same commit.

    ``ci_status`` / ``ci_override`` carry the promote-time CI decision
    (ENG-102).  Deploys leave them at their defaults: a deploy ships a
    commit some earlier promote or release already gated, so the CI
    question is not this row's to answer.

    ``credential`` names the Integration credential the plugin acted
    with when it was not the actor's own -- read off
    ``PluginContext.credential_note`` after the call, so an autonomous
    deploy records the App installation that carried it out alongside
    the service account that asked for it.

    ``organization_id`` is looked up from the project when it is not
    given. A caller that writes the row after an external change, in
    the request, looks it up first, so a failed lookup stops the request
    before the change.

    A row with no environment records a release action, as a
    ``Released`` row. For a project that is not a library, a cut or a
    publish is a step of a deployment, which its ``Deployed`` row
    records, so it writes no row. A blocker delete always writes one:
    it erases a record, so the erasure must stay visible.

    When the delivery lookup for a cut or a publish fails, the row is
    not written. The failure is logged at ERROR with the action and the
    tag, so an operator can find the missing ``Released`` row.
    """
    if not environment_slug and action in ('release', 'publish'):
        try:
            delivery = await _project_delivery(db, project_id)
        except Exception:
            LOGGER.exception(
                'Could not resolve the delivery of project %s; the %s '
                'operations-log row for tag %s was not written',
                project_id,
                action,
                tag,
            )
            return
        if not delivery.releases_only:
            return
    if organization_id is None:
        organization_id = await lookup_project_organization_id(db, project_id)
    entry = deployed_operation_log(
        project_id=project_id,
        organization_id=organization_id,
        project_slug=project_slug,
        environment_slug=environment_slug,
        recorded_by=recorded_by,
        performed_by=recorded_by,
        action=action,
        version=tag or committish,
        commit_sha=committish,
        plugin_slug=plugin_slug,
        run_url=run_url,
        release_url=release_url,
        from_environment=from_environment,
        external_run_id=external_run_id,
        ci_status=ci_status,
        ci_override=ci_override,
        credential=credential,
    )
    # A row with no environment records a release action (cut, publish,
    # blocker delete), not a rollout. Nothing will ever close it, so it
    # is complete when it is written.
    if not environment_slug:
        entry.completed_at = entry.occurred_at
    row = entry.model_dump(by_alias=True, mode='python')
    row['is_deleted'] = 1 if entry.is_deleted else 0
    await iggy.publish_rows('operations_log', 'deployments', [row])


async def _announce_release(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    project_slug: str,
    tag: str,
    committish: str,
    release_url: str | None,
    performed_by: str | None,
) -> None:
    """Tell the ``release_recorded`` workflow trigger that the tag of a
    release exists (:func:`imbi.api.workflows.release_trigger.announce`).

    Only a releasable project (a library) announces: a deployable
    project's release starts ``deployment_recorded`` runs when it
    deploys. A failure is logged, and the release stays.
    """
    try:
        delivery = await _project_delivery(db, project_id)
    except Exception:
        LOGGER.exception(
            'Could not resolve the delivery of project %s; release %s '
            'starts no release_recorded runs',
            project_id,
            tag,
        )
        return
    if not delivery.releases_only:
        return
    await release_trigger.announce(
        db,
        release_trigger.Recorded(
            org_slug=org_slug,
            project_id=project_id,
            project_slug=project_slug,
            tag=tag,
            committish=versioning.short_committish(committish),
            release_url=release_url,
            performed_by=performed_by,
            timestamp=datetime.datetime.now(datetime.UTC),
        ),
    )


# ---------------------------------------------------------------------------
# Resync helpers
# ---------------------------------------------------------------------------


_SEMVER_REF_RE = re.compile(r'^v?\d+\.\d+\.\d+(?:[-+].*)?$')


def _resync_release_identity(
    observed: RemoteDeployment,
) -> tuple[str | None, str]:
    """Pick ``(tag, committish)`` to record for an observed deployment.

    Mirrors the CEL expression the gateway uses on
    ``imbi.gateway.actions.create_release``: semver-shaped ``ref``
    becomes the tag; the committish is always the first 7 chars of
    the commit SHA. Keeping the rules aligned means a project whose
    webhooks recover later produces the same ``(tag, committish)``
    pair the gateway would have created, so deduplication stays
    consistent.
    """
    tag: str | None = None
    if observed.ref and _SEMVER_REF_RE.match(observed.ref):
        tag = observed.ref
    return tag, observed.sha[:7].lower()


async def _load_resync_environments(
    db: graph.Graph,
    *,
    project_id: str,
) -> list[str]:
    """Return the environment slugs the project is wired up to deploy to.

    Source of truth is the project's ``DEPLOYED_IN`` edges (the same
    ones the promotion-options endpoint walks).  Order by ``sort_order``
    so the plugin sees the project's preferred order when it fans out.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})-[:DEPLOYED_IN]->(e:Environment)
    RETURN e.slug AS slug, e.sort_order AS sort_order
    """
    rows = await db.execute(
        query,
        {'project_id': project_id},
        ['slug', 'sort_order'],
    )

    def _order(row: dict[str, typing.Any]) -> tuple[int, str]:
        order = graph.parse_agtype(row.get('sort_order'))
        slug = str(graph.parse_agtype(row.get('slug')) or '')
        # ``sort_order`` is nullable on Environment; rows missing it
        # sort after the ones that do, then break ties on slug so the
        # ordering is deterministic even with NULLs.
        order_int = int(order) if isinstance(order, int | float) else 1_000_000
        return order_int, slug

    return [
        str(graph.parse_agtype(row.get('slug')))
        for row in sorted(rows, key=_order)
        if graph.parse_agtype(row.get('slug'))
    ]


async def _release_id_for(
    db: graph.Graph,
    *,
    project_id: str,
    committish: str,
    tag: str | None,
) -> str | None:
    """Return the ``Release.id`` matching ``(project, tag)``.

    Acts as both an existence probe and a lookup for the release-id
    the caller needs to pass to ``append_deployment_event`` and the
    deployment-audit writer. The tag is the identity when there is one
    — the commit it points at moves when the release workflow bumps the
    version — so ``committish`` only identifies an untagged release.
    AGE doesn't expose NULL equality, so nullable comparisons are
    COALESCEd through a sentinel.
    """
    # Fetch all matching ids so a duplicate ``(project, tag)`` row is
    # visible in the logs instead of being silently masked by
    # ``LIMIT 1``.  Every tag write now takes ``release_lock_key``, so
    # only duplicates written before that remain, until
    # ``release-duplicate-merge`` runs.
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
    WHERE (COALESCE({tag}, '') <> '' AND r.tag = {tag})
       OR (COALESCE({tag}, '') = ''
           AND r.committish = {committish}
           AND COALESCE(r.tag, '') = '')
    RETURN r.id AS rid
    """
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'committish': committish,
            'tag': tag,
        },
        ['rid'],
    )
    if not rows:
        return None
    if len(rows) > 1:
        LOGGER.warning(
            'Multiple Release nodes for project=%s tag=%r committish=%s; '
            'using the first',
            project_id,
            tag,
            committish,
        )
    rid = graph.parse_agtype(rows[0].get('rid'))
    return str(rid) if rid else None


async def _existing_tag_for_committish(
    db: graph.Graph,
    *,
    project_id: str,
    committish: str,
) -> str | None:
    """Return a tag already recorded for ``committish`` on this project.

    The resync path uses this to reconcile a deployment whose ``ref`` was
    a raw SHA (so ``_resync_release_identity`` derives no tag) onto the
    existing tagged ``Release`` node -- the one the release-history UI
    reads, keyed by tag -- rather than spawning a duplicate untagged node
    the UI never surfaces.  Returns ``None`` when no tagged release exists
    for the commit, and raises ``ValueError`` when the commit carries more
    than one distinct tag -- a retagged commit is ambiguous, so we fail the
    observation rather than silently attaching notes to the wrong release.

    ``promoted_committish`` is matched alongside ``committish`` because a
    promote heals the node onto the commit its tag resolves to (the
    version bump), while a resync of the *testing* deployment that
    preceded it still carries the promoted commit.  Matching only the
    current committish would strand those late observations on an
    untagged sibling.  A Release whose own ``committish`` is the commit
    wins over one that only carries it as ``promoted_committish``: the
    commit then matches both the Release built on it and the one
    promoted from it, and that is not a retag.
    """
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
    WHERE r.tag IS NOT NULL
      AND (r.committish = {committish}
           OR r.promoted_committish = {committish})
    RETURN r.tag AS tag, r.committish = {committish} AS exact
    """
    rows = await db.execute(
        query,
        {'project_id': project_id, 'committish': committish},
        ['tag', 'exact'],
    )
    tags: set[str] = set()
    exact_tags: set[str] = set()
    for row in rows:
        tag = graph.parse_agtype(row.get('tag'))
        if tag:
            tags.add(str(tag))
            if graph.parse_agtype(row.get('exact')) is True:
                exact_tags.add(str(tag))
    tags = exact_tags or tags
    if len(tags) == 1:
        return tags.pop()
    if len(tags) > 1:
        raise ValueError(
            'Multiple tagged Releases match this deployment committish'
        )
    return None


async def _adopt_untagged_release(
    db: graph.Graph,
    *,
    project_id: str,
    committish: str,
    tag: str,
) -> str | None:
    """Put ``tag`` on the untagged Release already holding this commit.

    Testing only ever receives the default branch's HEAD, never a tag,
    so the Release node carrying a commit's testing history is untagged
    (the resync creates it, keyed on the committish).  A promote of that
    same commit used to create a *second*, tagged node, and the two were
    only ever related through the shared committish -- a link the
    promote's own heal then severs by moving the tagged node onto the
    version-bump commit.

    Adopting the existing node instead keeps one Release carrying the
    whole testing-to-production trajectory.  It is safe only because the
    tag is the identity: every later correlation finds the node by tag,
    so which node receives the tag is free to choose.

    Returns the adopted ``Release.id``, or ``None`` when there is nothing
    to adopt: a Release already carries the tag (the upsert matches it),
    no untagged node holds this commit, or more than one does -- tagging
    every match would put the same tag on several nodes, which is the
    duplicate this exists to avoid.  In every one of those the caller's
    upsert goes on to create the tagged node, as it did before adoption
    existed.

    The probe and the write are :func:`claim_release_tag`, the
    same claim a tagged create makes, in one transaction under
    :func:`release_lock_key`.
    """
    committish = versioning.short_committish(committish)

    async def work(execute: graph.CypherExecute) -> str | None:
        claim = await claim_release_tag(
            execute, project_id=project_id, tag=tag, committish=committish
        )
        return claim.id if claim is not None and claim.adopted else None

    return await db.locked(release_lock_key(project_id), work)


async def _best_effort[T](
    call: collections.abc.Awaitable[T], label: str
) -> T | None:
    """Await an *optional* plugin call, degrading any failure to ``None``.

    The shared contract for capability methods a plugin need not implement:
    ``NotImplementedError``, a remote error, or a timeout all yield ``None``
    so the caller falls back rather than failing the write it is enriching.
    """
    try:
        return await call_with_timeout(call)
    except NotImplementedError:
        return None
    except Exception:  # noqa: BLE001
        LOGGER.warning('%s failed', label, exc_info=True)
        return None


async def _get_release_notes(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    tag: str,
) -> str | None:
    """Best-effort fetch of the remote release body for ``tag``.

    Wraps the deployment capability's optional ``get_release_notes`` so
    callers can enrich a ``Release`` node's notes when they know the tag
    but not the body (a webhook-created release, a SHA-ref resync).  Any
    failure -- the capability doesn't implement it, the remote 404s/403s,
    a timeout -- degrades to ``None`` so a notes lookup never blocks the
    surrounding write.
    """
    return await _best_effort(
        handler.get_release_notes(ctx, credentials, tag),
        f'get_release_notes tag={tag}',
    )


async def _get_release(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    tag: str,
) -> RemoteRelease | None:
    """Best-effort fetch of the remote release for ``tag``.

    The metadata-carrying counterpart to :func:`_get_release_notes`, with
    the same degradation contract: a capability that doesn't implement it,
    a remote 404/403, or a timeout all yield ``None`` so a caller can fall
    back to the notes-only path rather than failing its write.
    """
    return await _best_effort(
        handler.get_release(ctx, credentials, tag), f'get_release tag={tag}'
    )


async def _remote_principal(
    login: str | None,
    subject: str | None,
    resolve_user: collections.abc.Callable[
        [str], collections.abc.Awaitable[str | None]
    ]
    | None,
) -> str | None:
    """Who to credit a remote actor to, as a stored principal.

    Prefers the Imbi user the actor's remote subject resolves to (an email,
    matching what the in-product flows record) and falls back to the remote
    login.  ``None`` when the remote credits nobody, leaving the caller's own
    default in place.  Resolution is best-effort: a failing identity lookup
    degrades to the login rather than failing the write being attributed.
    """
    if subject and resolve_user is not None:
        try:
            email = await resolve_user(subject)
        except Exception:  # noqa: BLE001 - attribution is best-effort
            LOGGER.warning(
                'failed to resolve remote subject=%s', subject, exc_info=True
            )
            email = None
        if email:
            return email
    return login or None


async def fetch_release_notes_for_tag(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    auth: permissions.AuthContext,
) -> str | None:
    """Resolve the project's deployment capability and fetch ``tag``'s notes.

    Used by the release-create path to enrich a ``Release`` created from a
    deployment webhook, whose payload carries no release body.  Best-effort:
    a project without a deployment capability, missing service credentials,
    or a remote error all yield ``None`` so release creation is never
    blocked on the notes lookup.
    """
    try:
        resolved, ctx, credentials = await _resolve_and_context(
            db, org_slug, project_id, auth, best_effort_identity=True
        )
    except fastapi.HTTPException:
        return None
    handler = _handler(resolved)
    return await _get_release_notes(
        handler, ctx, _resolve_credentials(ctx, credentials), tag
    )


async def resolve_committish_for_tag(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    auth: permissions.AuthContext,
) -> str | None:
    """Resolve ``tag`` to the short committish it points at.

    The release-create path uses this when a caller supplies a tag but no
    commit -- a source host's ``release`` webhook names the tag and the
    branch it was cut from, never the SHA.  The lookup goes through the
    deployment capability rather than the ClickHouse ``tags`` table
    because the two race: the ``release`` delivery lands before commit
    sync records the tag (32s apart on the delivery that motivated this),
    so the table is reliably empty at exactly the moment this is called.
    The remote, by contrast, has the tag by definition -- it is what it
    just announced.

    ``None`` means the answer is *no commit*, and the caller may reject
    the release on it: the remote positively reported the ref does not
    exist (HTTP 404/422), no deployment capability is bound to the
    project at all, or the plugin does not implement
    ``resolve_committish``.  Every other failure raises instead -- the
    same distinction ``resolve_remote_tags`` draws between ``'absent'``
    and ``'error'``, and for the same reason: a caller that refuses a
    release on ``None`` must never read unreachability as absence.  A
    timed-out, rate-limited, unauthorized or uncredentialed lookup
    would otherwise turn a "retry shortly" into a terminal "your tag is
    invalid".  Both the capability resolution and the call itself can
    fail either way, so both are sorted, not just the call.
    """
    try:
        resolved, ctx, credentials = await _resolve_and_context(
            db, org_slug, project_id, auth, best_effort_identity=True
        )
    except fastapi.HTTPException as exc:
        # Only 404 -- "no integration provides the deployment
        # capability" -- means this project has no way to name a
        # commit.  The other answers here are failures to *ask*: a
        # missing service credential is a deliberate, retryable 503
        # (see ``_resolve_and_context``), a 403 is an authorization
        # problem, and a 400 means the capability is bound more than
        # once and needs ``?source=``.  Reporting any of those as an
        # absent tag is the same mistake as swallowing the timeout.
        if exc.status_code == 404:
            return None
        raise
    handler = _handler(resolved)
    try:
        commit = await call_with_timeout(
            handler.resolve_committish(
                ctx, _resolve_credentials(ctx, credentials), tag
            )
        )
    except NotImplementedError:
        return None
    except plugin_errors.PluginRateLimited:
        raise
    except fastapi.HTTPException:
        # ``call_with_timeout`` raises 503 + ``Retry-After`` on timeout.
        raise
    except httpx.HTTPStatusError as exc:
        # 404 is the remote saying "no such ref"; GitHub answers 422 for
        # a ref it cannot even parse.  Everything else (403, 5xx) is the
        # remote failing to answer, not answering "no".
        if exc.response.status_code in (404, 422):
            return None
        LOGGER.warning(
            'committish lookup for project=%s tag=%s failed with %s',
            project_id,
            tag,
            exc.response.status_code,
        )
        raise fastapi.HTTPException(
            status_code=503,
            detail=f'Could not reach the source host to resolve {tag!r}',
            headers={'Retry-After': '5'},
        ) from exc
    except httpx.HTTPError as exc:
        # Transport-level: connect, read, protocol.  Transient, so it
        # must not read as "the tag does not exist" either.
        LOGGER.warning(
            'committish lookup for project=%s tag=%s failed: %r',
            project_id,
            tag,
            exc,
        )
        raise fastapi.HTTPException(
            status_code=503,
            detail=f'Could not reach the source host to resolve {tag!r}',
            headers={'Retry-After': '5'},
        ) from exc
    await persist_link_writeback(db, ctx)
    return versioning.short_committish(commit.sha)


async def backfill_release_notes(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    limit: int = _NOTES_BACKFILL_CAP,
) -> int:
    """Give synced tags that have no notes a ``Release`` node with them.

    A tag cut outside imbi -- a release script, CI, the source host's own
    UI -- reaches the ``tags`` table through commit sync but never gets a
    ``Release`` node, so the Deployments tab lists it with no title and
    "No release notes".  For the newest ``limit`` such tags this asks the
    deployment capability for the remote release and upserts the node from
    it: body, title, URL, and the release's *remote* author, resolved
    through the project's identity connections to an Imbi user where one
    matches.  Returns the number of tags enriched.

    Best-effort throughout: a project with no deployment capability, a
    plugin that implements neither ``get_release`` nor
    ``get_release_notes``, or a tag with no remote release each yield
    nothing rather than raising.  The upsert never clobbers notes that are
    already there.
    """
    tag_rows = await clickhouse.query(
        _PROJECT_TAGS_SQL, {'project_id': project_id}
    )
    if not tag_rows:
        return 0
    nodes = await _release_nodes_by_tag(db, org_slug, project_id)
    missing = [
        row
        for row in tag_rows
        if row.get('sha')
        and not (nodes.get(str(row['name'])) or {}).get('description')
    ]
    if not missing:
        return 0
    missing.sort(
        key=lambda r: versioning.release_tag_order_key(
            str(r['name']), r.get('tagged_at') or r.get('recorded_at')
        ),
        reverse=True,
    )
    try:
        resolved, ctx, credentials = await _resolve_and_context(
            db, org_slug, project_id, auth, best_effort_identity=True
        )
    except fastapi.HTTPException:
        return 0
    handler = _handler(resolved)
    creds = _resolve_credentials(ctx, credentials)
    # Resolve the remote's release author to an Imbi user the same way the
    # deployment resync resolves a deployer, so a release reads as the person
    # who cut it rather than as the login that happens to appear upstream.
    integration_ids = await attribution.identity_integration_ids_for_project(
        db, project_id
    )
    resolve_user = attribution.make_user_resolver(db, integration_ids)
    enriched = 0
    for row in missing[:limit]:
        tag = str(row['name'])
        release = await _get_release(handler, ctx, creds, tag)
        notes = (
            release.body_markdown
            if release
            else await _get_release_notes(handler, ctx, creds, tag)
        )
        if not notes:
            continue
        author = (
            await _remote_principal(
                release.author, release.author_subject, resolve_user
            )
            if release
            else None
        )
        try:
            await _upsert_release_node(
                db,
                project_id=project_id,
                tag=tag,
                committish=str(row['sha']),
                title=(release.name if release and release.name else tag),
                notes_markdown=notes,
                release_url=release.html_url if release else None,
                created_by=author or auth.principal_name,
            )
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'release-notes backfill failed for project=%s tag=%s',
                project_id,
                tag,
                exc_info=True,
            )
            continue
        enriched += 1
    return enriched


async def reconcile_release_committishes(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
) -> int:
    """Point each tagged ``Release`` at the commit its synced tag names.

    The ``tags`` table is what the repository says a tag resolves to;
    the node's committish is what Imbi believed when it wrote the node.
    The two part ways when a tag is re-promoted from a new commit after
    its first build failed (the node keeps the first promote's commit
    -- the upsert never overwrites one) or when a tag is moved upstream.
    Nothing on the resync paths rewrites a committish, so a stale node
    outlives every sync until this runs: it heals each disagreeing node
    through :func:`_set_release_committish_if_unchanged`, which keeps
    the commit it moves away from as ``promoted_committish`` and
    declines when the node moved on since it was read.  Returns the
    number of nodes healed.

    Only tagged nodes with a synced row are considered; a node whose tag
    ClickHouse has not seen has nothing to be reconciled against.
    """
    tag_rows = await clickhouse.query(
        _PROJECT_TAGS_SQL, {'project_id': project_id}
    )
    if not tag_rows:
        return 0
    nodes = await _release_nodes_by_tag(db, org_slug, project_id)
    healed = 0
    for row in tag_rows:
        sha = row.get('sha')
        node = nodes.get(str(row['name']))
        if not sha or not node or not node.get('id'):
            continue
        actual = versioning.short_committish(str(sha))
        recorded = node.get('committish')
        if recorded and versioning.short_committish(str(recorded)) == actual:
            continue
        LOGGER.info(
            'commit-sync: tag %s on project %s points at %s, not the '
            'recorded commit %s; updating the Release committish',
            row['name'],
            project_id,
            actual,
            recorded,
        )
        await _set_release_committish_if_unchanged(
            db,
            release_id=str(node['id']),
            committish=actual,
            expected_committish=str(recorded) if recorded else None,
        )
        healed += 1
    return healed


async def resync_for_project(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    source: str | None = None,
    limit: int = 1,
    reconcile: bool = False,
) -> ResyncSummary:
    """Resync remote deployments for a single project.

    Resolves the project's deployment plugin, asks it for the most
    recent ``limit`` deployments per environment, upserts ``Release``
    nodes for any observed versions that are missing, writes a
    ``Deployment`` node per observed deployment (dedup'd by
    ``external_run_id``).  Returns counts + a per-environment error list
    so the host can surface partial results rather than failing the
    whole call on one bad env.

    No ``operations_log`` audit row is written: resync backfills
    historical remote activity, so attributing it to the resync operator
    would poison ``performed_by`` attribution.

    ``limit`` controls how many recent deployments per environment the
    plugin returns.  The default (1) keeps webhook-lapse catch-up cheap;
    a larger value drives a deeper backfill that both fills in missing
    historical ``DeploymentEvent`` rows and re-resolves ``performed_by``
    on already-stored events (dedup'd by ``external_run_id``), which is
    how stale actor attribution gets corrected.

    When the plugin can report which deployment is *active*
    (``get_environment_state``) the run finishes with a comparison of
    the event-derived candidate and the remote's answer -- see
    :func:`_reconcile_active_state`.  ``reconcile`` decides whether that
    stage also imports an active deployment that Imbi never recorded;
    with it unset the stage only logs, which is what every caller but
    the maintenance sweep wants.
    """
    summary = ResyncSummary(projects=1)
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        auth,
        source=source,
        best_effort_identity=True,
    )
    _require_deployment_sync_support(resolved)
    environments = await _load_resync_environments(db, project_id=project_id)
    if not environments:
        return summary
    handler = _handler(resolved)

    async def _fetch(c: PluginContext) -> list[RemoteDeployment]:
        # No per-call plugin timeout: a deep backfill (limit=100 across
        # several environments) legitimately takes minutes of remote API
        # calls, and every caller is a background worker (the
        # deployment-sync queue or the maintenance sweep).
        return await handler.list_recent_deployments(
            c,
            _resolve_credentials(c, credentials),
            environments=environments,
            limit=limit,
        )

    try:
        observations = await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_fetch, attached=True
        )
    except NotImplementedError as exc:
        # Manifest advertised sync but the implementation didn't.
        # Surface as a 400 so the operator notices rather than logging
        # silently and reporting an empty resync.
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Plugin {resolved.plugin_slug!r} advertises '
                'supports_deployment_sync but did not implement '
                'list_recent_deployments.'
            ),
        ) from exc
    await persist_link_writeback(db, ctx)
    summary.observed = len(observations)
    # Resolve the remote deployer to an Imbi user (via the identity
    # plugins on the same service) so ``performed_by`` matches in-product
    # deploys and the user_activity queries that key on the email. Built
    # once and reused across every observed deployment.
    integration_ids = await attribution.identity_integration_ids_for_project(
        db, project_id
    )
    resolve_user = attribution.make_user_resolver(db, integration_ids)

    async def _fetch_notes(tag: str) -> str | None:
        # Enrichment for deployments whose ref was a raw SHA (so the
        # plugin couldn't populate ``release_notes`` from the ref): once
        # the tag is known, ask the remote for the release body by tag.
        return await _get_release_notes(
            handler, ctx, _resolve_credentials(ctx, credentials), tag
        )

    # Track identities we've already touched so ``releases_created`` /
    # ``releases_updated`` are counted once per distinct
    # ``(committish, tag)`` pair -- the same tag promoted across
    # multiple environments is one Release node, not N.
    seen_identities: set[tuple[str, str | None]] = set()

    async def _apply(observed: RemoteDeployment) -> None:
        # Also used to import an active deployment that fell outside the
        # recent-event window, so failures are recorded the same way
        # wherever the observation came from.
        try:
            await _apply_remote_deployment(
                db,
                org_slug=org_slug,
                project_id=project_id,
                plugin_slug=resolved.plugin_slug,
                recorded_by=auth.principal_name,
                observed=observed,
                summary=summary,
                seen_identities=seen_identities,
                resolve_user=resolve_user,
                fetch_notes=_fetch_notes,
            )
        except Exception as exc:
            LOGGER.exception(
                'Resync apply failed for project=%s env=%s',
                project_id,
                observed.environment,
            )
            # Keep the full traceback in logs (above) but only return
            # the exception class to clients so plugin internals and
            # database error text aren't leaked through the API.
            summary.errors.append(
                ResyncProjectError(
                    project_id=project_id,
                    environment=observed.environment,
                    detail=(
                        f'Resync apply failed ({type(exc).__name__}); '
                        'see server logs.'
                    ),
                )
            )

    for observed in observations:
        await _apply(observed)
    await _reconcile_active_state(
        db,
        project_id=project_id,
        handler=handler,
        ctx=ctx,
        resolved=resolved,
        auth=auth,
        credentials=credentials,
        environments=environments,
        summary=summary,
        apply=_apply,
        applied_run_ids={o.external_run_id for o in observations},
        reconcile=reconcile,
    )
    return summary


async def _apply_remote_deployment(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    plugin_slug: str,
    recorded_by: str,
    observed: RemoteDeployment,
    summary: ResyncSummary,
    seen_identities: set[tuple[str, str | None]],
    resolve_user: collections.abc.Callable[
        [str], collections.abc.Awaitable[str | None]
    ]
    | None = None,
    fetch_notes: collections.abc.Callable[
        [str], collections.abc.Awaitable[str | None]
    ]
    | None = None,
) -> None:
    """Persist one observed remote deployment.

    Writes the ``Release`` node + ``Deployment`` node.  No
    ``operations_log`` audit row is written here -- resync backfills
    historical activity, and attributing it to the resync operator
    poisons ``argMax(performed_by, occurred_at)`` queries.  The node's
    ``performed_by`` carries the
    original deployer when the plugin can resolve one.

    ``seen_identities`` is mutated to track which
    ``(committish, tag)`` pairs have already been counted against
    ``releases_created`` / ``releases_updated`` during this resync,
    so a tag promoted across multiple environments is counted as one
    Release node, not N.

    ``fetch_notes`` (optional) resolves a release body by tag; it is used
    to enrich notes when the deployment ``ref`` was a raw SHA, so the
    plugin couldn't populate ``release_notes`` from the ref itself.
    """
    tag, committish = _resync_release_identity(observed)
    # A deployment whose ref was a raw SHA carries no semver tag.  Reconcile
    # onto the existing tagged Release for this commit (the node the UI
    # reads, keyed by tag) instead of spawning a duplicate untagged node.
    if tag is None:
        try:
            tag = await _existing_tag_for_committish(
                db, project_id=project_id, committish=committish
            )
        except ValueError:
            LOGGER.warning(
                'Resync for project=%s env=%s committish=%s: several'
                ' tagged Releases carry that commit; not recorded',
                project_id,
                observed.environment,
                committish,
            )
            return
    # Prefer notes the plugin already fetched from the deployment ref; when
    # absent but the tag is now known, ask the remote for the body by tag.
    notes = observed.release_notes
    if not notes and tag is not None and fetch_notes is not None:
        notes = await fetch_notes(tag)
    title = observed.description or observed.ref or tag or committish
    identity = (committish, tag)
    first_time_this_resync = identity not in seen_identities
    existed = (
        await _release_id_for(
            db,
            project_id=project_id,
            committish=committish,
            tag=tag,
        )
        is not None
    )
    # Attribute the deploy to an Imbi user when the remote subject
    # resolves; otherwise keep the raw remote login for display.
    performed_by = await _remote_principal(
        observed.creator, observed.creator_subject, resolve_user
    )
    release_id = await _upsert_release_node(
        db,
        project_id=project_id,
        tag=tag,
        committish=committish,
        title=title,
        notes_markdown=notes or observed.description or '',
        release_url=observed.deployment_url,
        # Credit whoever the remote says deployed it, not the resync
        # worker's own principal: this is a release Imbi observed rather
        # than one it performed, and ``created_by`` is what the release
        # history shows as the author.
        created_by=performed_by or recorded_by,
    )
    if first_time_this_resync:
        seen_identities.add(identity)
        if existed:
            summary.releases_updated += 1
        else:
            summary.releases_created += 1
    result = await append_deployment_event(
        db,
        org_slug=org_slug,
        project_id=project_id,
        release_id=release_id,
        env_slug=observed.environment,
        status=observed.status,
        note=f'resync via {plugin_slug}',
        external_run_id=observed.external_run_id,
        external_run_url=observed.run_url,
        timestamp=observed.created_at,
        performed_by=performed_by,
    )
    if isinstance(result, str):
        # Either the Release upsert didn't take or the env slug isn't
        # wired up in this org -- record as an error so the operator
        # has a thread to pull rather than a silently swallowed row.
        summary.errors.append(
            ResyncProjectError(
                project_id=project_id,
                environment=observed.environment,
                detail=(
                    f'Could not attach DeploymentEvent for release '
                    f'{release_id!r} (committish={committish!r} '
                    f'tag={tag!r}) -- release or environment not '
                    f'found.'
                ),
            )
        )
        return
    _edge, outcome = result
    # Outcome comes straight from ``append_deployment_event``: a real
    # write (``appended`` / ``updated``) bumps ``events_recorded``; a
    # ``noop`` (dedupe matched an identical row) bumps
    # ``events_skipped`` so a replay against an idle remote doesn't
    # masquerade as fresh activity.
    if outcome == 'noop':
        summary.events_skipped += 1
    else:
        summary.events_recorded += 1
    # Intentionally no operations_log audit row here: resync backfills
    # historical remote deployments, so attributing them to the resync
    # operator poisons ``argMax(performed_by, occurred_at)`` lookups
    # (e.g. the "Current Deployments" column on /projects). The
    # ``Deployment`` node already carries the original creator via
    # ``performed_by``; in-product deploy/promote
    # actions still get their own audit row written by their handlers.


# ---------------------------------------------------------------------------
# Active-state observation and reconciliation
# ---------------------------------------------------------------------------


#: What one environment's two answers -- the newest successful
#: ``Deployment`` attempt and the provider's active deployment -- add up
#: to.  ``derived_matches_remote`` is the healthy case; every other value
#: names one specific disagreement so a production run can be counted by
#: category instead of read line by line.
_ActiveStateCategory = typing.Literal[
    'derived_matches_remote',
    'derived_disagrees_with_remote',
    'remote_unknown',
    'remote_none',
    'remote_error',
    'deployment_missing_locally',
    'release_missing_locally',
]


class _DerivedDeployment(typing.NamedTuple):
    """The newest successful ``Deployment`` attempt in one environment."""

    timestamp: str
    external_run_id: str | None
    release_id: str | None


async def _reconcile_active_state(
    db: graph.Graph,
    *,
    project_id: str,
    handler: DeploymentCapability,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    auth: permissions.AuthContext,
    credentials: dict[str, str],
    environments: list[str],
    summary: ResyncSummary,
    apply: collections.abc.Callable[
        [RemoteDeployment], collections.abc.Awaitable[None]
    ],
    applied_run_ids: set[str],
    reconcile: bool,
) -> None:
    """Compare what the remote says is active with what Imbi stores.

    Logs one line per environment naming the event-derived candidate
    (the newest ``Deployment`` attempt whose latest status is
    ``success``), the provider's active deployment, and the resulting
    difference category -- which is how often, and in which direction,
    the two disagree.

    With *reconcile* set the stage also imports the active deployment
    when it fell outside the recent-event window (``apply`` persists it
    exactly as an observation would -- the deployment actually serving
    the environment was otherwise never recorded at all), and a provider
    that could not report the active deployment lands on
    ``summary.errors``.  With it unset nothing is written and the stage
    is an observation on its own.

    Every failure of the comparison itself degrades to a warning: it is
    diagnostic, so a provider outage or a bad comparison must leave the
    resync outcome exactly as it was.  A plugin that does not implement
    ``get_environment_state`` is not a failure at all -- the hook is
    optional and the resync keeps its attempt-list-only behavior.
    """

    async def _observe(c: PluginContext) -> list[EnvironmentDeploymentState]:
        # Wrapped like every other capability call on this path: a GitHub
        # App installation token can expire mid-resync, and without the
        # retry the scan 401s, every environment resolves ``error``, and
        # reconciliation stays degraded for the project until some other
        # code path happens to refresh the identity.
        return await handler.get_environment_state(
            c, _resolve_credentials(c, credentials), environments
        )

    try:
        states = await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_observe, attached=True
        )
    except NotImplementedError:
        return
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Active-state observation failed for project=%s',
            project_id,
            exc_info=True,
        )
        return
    if reconcile:
        for state in states:
            if (
                state.active is not None
                and state.active.external_run_id not in applied_run_ids
            ):
                await apply(state.active)
    # The local reads are per-project, so losing them leaves nothing to
    # compare against and the whole stage degrades.
    try:
        derived = await _derived_success_deployments(db, project_id=project_id)
        known_run_ids = await _known_deployment_run_ids(
            db,
            project_id=project_id,
            run_ids=[
                state.active.external_run_id
                for state in states
                if state.active is not None
            ],
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Active-state comparison could not read local state for '
            'project=%s',
            project_id,
            exc_info=True,
        )
        return
    counts: dict[str, int] = {}
    for state in states:
        # Per environment, not around the loop: a release lookup that
        # fails for one environment used to abandon every environment
        # after it and drop the counts already collected.  Each
        # environment is an independent comparison, so one bad row
        # degrades itself alone.
        try:
            candidate = derived.get(state.environment)
            tag: str | None = None
            committish: str | None = None
            remote_release_id: str | None = None
            if state.active is not None:
                # Resolve the remote's active deployment the way
                # ``_apply_remote_deployment`` would, so "no local
                # Release" means the same thing in both paths.
                tag, committish = _resync_release_identity(state.active)
                if tag is None:
                    tag = await _existing_tag_for_committish(
                        db, project_id=project_id, committish=committish
                    )
                remote_release_id = await _release_id_for(
                    db, project_id=project_id, committish=committish, tag=tag
                )
            category = _classify_active_state(
                resolution=state.active_resolution,
                derived_release_id=(
                    candidate.release_id if candidate else None
                ),
                remote_release_id=remote_release_id,
                remote_run_id=(
                    state.active.external_run_id
                    if state.active is not None
                    else None
                ),
                known_run_ids=known_run_ids,
            )
            counts[category] = counts.get(category, 0) + 1
            LOGGER.info(
                'Active-state shadow project=%s env=%s category=%s '
                'resolution=%s derived_release=%s derived_run=%s '
                'remote_release=%s remote_tag=%s remote_committish=%s '
                'remote_run=%s',
                project_id,
                state.environment,
                category,
                state.active_resolution,
                candidate.release_id if candidate else None,
                candidate.external_run_id if candidate else None,
                remote_release_id,
                tag,
                committish,
                state.active.external_run_id if state.active else None,
            )
            if reconcile and state.active_resolution == 'error':
                # A provider outage during a reconciliation run must be
                # visible, not read as a clean pass.
                summary.errors.append(
                    ResyncProjectError(
                        project_id=project_id,
                        environment=state.environment,
                        detail=(
                            'Provider could not report the active deployment.'
                        ),
                    )
                )
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'Active-state comparison failed for project=%s env=%s',
                project_id,
                state.environment,
                exc_info=True,
            )
            continue
    summary.active_state = counts


def _classify_active_state(
    *,
    resolution: typing.Literal['found', 'none', 'unknown', 'error'],
    derived_release_id: str | None,
    remote_release_id: str | None,
    remote_run_id: str | None,
    known_run_ids: set[str],
) -> _ActiveStateCategory:
    """Name the one disagreement an environment shows.

    Resolution comes first: ``unknown`` (the bounded scan stopped early)
    and ``error`` (the provider call failed) carry no opinion about
    what is active, so comparing against them would manufacture drift.
    ``remote_error`` is not one of the plan's categories -- the contract
    grew the resolution after the phase list was written -- but folding
    it into ``remote_unknown`` would hide a provider outage inside a
    number that means "scan too shallow".

    Then the local record: a remote active deployment Imbi never
    recorded, or one whose version resolves to no ``Release``, is a
    missing-data problem rather than a wrong current release.  Only once
    both exist does the event-derived candidate get compared.
    """
    if resolution == 'error':
        return 'remote_error'
    if resolution == 'unknown':
        return 'remote_unknown'
    # ``found`` without an active deployment breaks the contract's
    # invariant; read it as "nothing active" rather than trusting it.
    if resolution == 'none' or remote_run_id is None:
        return 'remote_none'
    if remote_run_id not in known_run_ids:
        return 'deployment_missing_locally'
    if remote_release_id is None:
        return 'release_missing_locally'
    if derived_release_id != remote_release_id:
        return 'derived_disagrees_with_remote'
    return 'derived_matches_remote'


async def _derived_success_deployments(
    db: graph.Graph,
    *,
    project_id: str,
) -> dict[str, _DerivedDeployment]:
    """Newest ``success`` ``Deployment`` per environment for the project.

    Filtering on the node's latest status is what keeps a failed or
    superseded newest attempt from claiming to be current.

    ``ORDER BY`` inside ``WITH`` does not survive AGE's aggregation, so
    the newest timestamp is taken with ``max()`` and matched back; ties
    break on the run id here rather than in Cypher.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment)
          -[:TARGETS]->(e:Environment)
    WHERE d.status = 'success'
    WITH p, e, max(COALESCE(d.updated_at, d.created_at)) AS ts
    MATCH (p)<-[:BELONGS_TO]-(d2:Deployment)-[:TARGETS]->(e)
    WHERE d2.status = 'success'
      AND COALESCE(d2.updated_at, d2.created_at) = ts
    OPTIONAL MATCH (r:Release)-[:HAS_DEPLOYMENT]->(d2)
    RETURN e.slug AS slug,
           ts AS ts,
           d2.external_run_id AS external_run_id,
           CASE WHEN r IS NULL THEN null ELSE r.id END AS release_id
    """
    rows = await db.execute(
        query,
        {'project_id': project_id},
        ['slug', 'ts', 'external_run_id', 'release_id'],
    )
    newest: dict[str, _DerivedDeployment] = {}
    for row in rows:
        slug = graph.parse_agtype(row.get('slug'))
        if not isinstance(slug, str):
            continue
        run_id = graph.parse_agtype(row.get('external_run_id'))
        release_id = graph.parse_agtype(row.get('release_id'))
        entry = _DerivedDeployment(
            str(graph.parse_agtype(row.get('ts')) or ''),
            str(run_id) if run_id else None,
            str(release_id) if release_id else None,
        )
        current = newest.get(slug)
        if current is None or _derived_rank(entry) > _derived_rank(current):
            newest[slug] = entry
    return newest


def _derived_rank(entry: _DerivedDeployment) -> tuple[str, tuple[int, str]]:
    """Sort key for tied attempts: newest first, then the run id.

    The tuple itself cannot be compared -- ``external_run_id`` is
    nullable and ``None`` does not order against a string.

    The run id goes through the same
    :func:`~imbi.common.deployments.run_id_rank` the current-release
    reader uses, so a tied timestamp breaks identically in both.
    Ranking it as plain text here sorted ``'9'`` above ``'10'`` and let
    the two readers pick different attempts, which then surfaced as a
    ``derived_disagrees_with_remote`` that was not real.
    """
    return entry.timestamp, deployment_nodes.run_id_rank(entry.external_run_id)


async def _known_deployment_run_ids(
    db: graph.Graph,
    *,
    project_id: str,
    run_ids: list[str],
) -> set[str]:
    """Which of *run_ids* the project already has a ``Deployment`` for."""
    if not run_ids:
        return set()
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})<-[:BELONGS_TO]-(d:Deployment)
    WHERE d.external_run_id IN {run_ids}
    RETURN d.external_run_id AS external_run_id
    """
    rows = await db.execute(
        query,
        {'project_id': project_id, 'run_ids': run_ids},
        ['external_run_id'],
    )
    known: set[str] = set()
    for row in rows:
        run_id = graph.parse_agtype(row.get('external_run_id'))
        if isinstance(run_id, str):
            known.add(run_id)
    return known


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@project_deployments_router.get('/refs')
async def list_refs(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    kind: typing.Literal['default', 'branch', 'tag', 'all'] = 'all',
    q: str | None = None,
    source: str | None = None,
) -> list[Ref]:
    """List branches, tags, or the default ref for the project's repo."""
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)
    refs = await call_with_timeout(
        handler.list_refs(ctx, credentials, kind=kind, query=q)
    )
    await persist_link_writeback(db, ctx)
    return refs


@project_deployments_router.get('/refs/{ref:path}/commits')
async def list_commits(
    org_slug: str,
    project_id: str,
    ref: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    limit: int = 25,
    source: str | None = None,
) -> list[Commit]:
    """List recent commits on a branch / tag / SHA."""
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)
    commits = await call_with_timeout(
        handler.list_commits(ctx, credentials, ref=ref, limit=limit)
    )
    await asyncio.gather(
        persist_link_writeback(db, ctx),
        _annotate_commits(project_id, commits),
    )
    return commits


@project_deployments_router.get('/commits/{committish}')
async def resolve_commit(
    org_slug: str,
    project_id: str,
    committish: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    source: str | None = None,
) -> Commit:
    """Resolve a SHA / branch / tag / ``refs/pull/N/head``."""
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)
    commit = await call_with_timeout(
        handler.resolve_committish(ctx, credentials, committish)
    )
    await asyncio.gather(
        persist_link_writeback(db, ctx),
        _annotate_commits(project_id, [commit]),
    )
    return commit


@project_deployments_router.get('/compare')
async def compare_refs(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    base: str = fastapi.Query(...),
    head: str = fastapi.Query(...),
    source: str | None = None,
) -> CompareResult:
    """Compare two refs (``base..head``)."""
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    result = await _compare_refs(
        _handler(resolved), ctx, credentials, base=base, head=head
    )
    await asyncio.gather(
        persist_link_writeback(db, ctx),
        _annotate_commits(project_id, result.commits),
    )
    return result


@project_deployments_router.get('/check-status')
async def get_commit_check_status(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    committish: str = fastapi.Query(...),
    source: str | None = None,
) -> CommitCheckStatus:
    """Roll up the CI check-runs status for one commit.

    The pre-flight read behind the promote / release forms' CI warning.  It
    is deliberately the *same* call the promote gate makes
    (:func:`_assert_ci_not_failing`) rather than a read of the synced
    ``commits`` table, so what the operator is shown and what the gate
    enforces cannot disagree.

    Never errors on the plugin's behalf: an unreachable or unauthorized
    check-runs API answers ``'unknown'``, which is also the status that
    does not gate a promote.
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    status = await _resolve_ci_status(
        _handler(resolved), ctx, credentials, committish
    )
    await persist_link_writeback(db, ctx)
    return CommitCheckStatus(committish=committish, ci_status=status)


@project_deployments_router.post('', status_code=202)
async def trigger_deployment(
    org_slug: str,
    project_id: str,
    body: DeploymentRequestBody,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
    source: str | None = None,
    idempotency_key: typing.Annotated[
        str | None, fastapi.Header(alias='Idempotency-Key', max_length=256)
    ] = None,
) -> DeploymentTriggerResponse:
    """Trigger a deploy / redeploy / promote.

    For ``deploy`` / ``redeploy``, dispatches the workflow with the
    chosen committish; if the committish (or its ``ref_label``) matches
    an existing ``Release`` version on the project, also records a
    ``Deployment`` node for it.

    For ``promote``: cuts a tag at ``from_committish``, creates a
    release with the supplied notes on the remote, dispatches the
    workflow against the tag for ``to_environment``, upserts the
    matching ``Release`` node, and records the deployment event.

    With an ``Idempotency-Key`` header, a repeat of the key by the same
    principal returns the first response and does not act again
    (ADR 0021). A repeat while the first call has no result gets
    ``409 outcome_unknown``: the deployment may or may not have started.
    """
    trigger = functools.partial(
        _trigger_deployment,
        db,
        org_slug,
        project_id,
        auth,
        body,
        background=background,
        source=source,
        valkey_client=valkey_client,
    )
    if idempotency_key is None:
        return await trigger()

    async def call() -> dict[str, typing.Any]:
        return (await trigger()).model_dump(mode='json')

    return DeploymentTriggerResponse.model_validate(
        await run_store().once(
            auth.principal_name, 'deployment', idempotency_key, call
        )
    )


async def _trigger_deployment(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    body: DeploymentRequestBody,
    *,
    background: fastapi.BackgroundTasks,
    source: str | None,
    valkey_client: typing.Any,
) -> DeploymentTriggerResponse:
    await _require_delivery_enabled(db, project_id)
    if body.action == 'promote':
        return await _handle_promote(
            db,
            org_slug,
            project_id,
            auth,
            body,
            background=background,
            source=source,
            valkey_client=valkey_client,
        )
    return await _handle_deploy(
        db,
        org_slug,
        project_id,
        auth,
        body,
        background=background,
        source=source,
    )


class DeploymentResyncEnqueueResponse(pydantic.BaseModel):
    """Result of enqueueing a deployment resync."""

    enqueued: bool


async def _project_in_org(
    db: graph.Graph, org_slug: str, project_id: str
) -> bool:
    """True when *org_slug* owns *project_id*."""
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    RETURN p.id AS id
    """
    rows = await db.execute(
        query, {'project_id': project_id, 'org_slug': org_slug}, ['id']
    )
    return bool(rows)


class UnattachedDeploymentBody(pydantic.BaseModel):
    """A deployment observed for a project whose release is unknown."""

    model_config = pydantic.ConfigDict(extra='forbid')

    status: typing.Literal[
        'pending', 'in_progress', 'success', 'failed', 'rolled_back'
    ]
    note: str | None = None
    external_run_id: str | None = None
    external_run_url: str | None = None
    #: What the observer tried and failed to resolve a release from.
    #: Stored on the node so the sweeper can finish the correlation
    #: once the Release exists.
    tag: str | None = None
    committish: str | None = None


class UnattachedDeploymentResponse(pydantic.BaseModel):
    """Identity of the recorded deployment."""

    deployment_id: str
    #: Set when the release turned out to be resolvable after all.
    release_id: str | None = None


class DriftNotesPushBody(pydantic.BaseModel):
    """A push to the drift-notes ref: two commits *of the notes ref*.

    The annotated commits whose notes changed are not in the push
    payload -- the notes tree has to be diffed between these to find
    them, which the deployment plugin does.
    """

    model_config = pydantic.ConfigDict(extra='forbid')

    before: typing.Annotated[str, pydantic.Field(pattern=r'^[0-9a-f]{40}$')]
    after: typing.Annotated[str, pydantic.Field(pattern=r'^[0-9a-f]{40}$')]


class DriftNotesResponse(pydantic.BaseModel):
    """How many Releases the push's notes stamped."""

    updated: int


@project_deployments_router.post(
    '/drift-notes',
    response_model=DriftNotesResponse,
)
async def ingest_drift_notes(
    org_slug: str,
    project_id: str,
    body: DriftNotesPushBody,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> DriftNotesResponse:
    """Ingest one push to ``refs/notes/imbi-drift``.

    The gateway's ``update_release_drift`` action forwards the push's
    ``before``/``after`` here; the plugin diffs the notes tree between
    them and each changed note lands on the Releases whose committish
    it annotates (see :mod:`imbi.api.drift`).  ``updated`` counts the
    Releases stamped -- zero is normal for notes on commits no Release
    points at.
    """
    from imbi.api import drift

    try:
        updated = await drift.apply_notes_diff(
            db,
            org_slug=org_slug,
            project_id=project_id,
            before=body.before,
            after=body.after,
        )
    except NotImplementedError as exc:
        raise fastapi.HTTPException(
            status_code=400,
            detail=('The bound deployment plugin does not support git notes'),
        ) from exc
    return DriftNotesResponse(updated=updated)


@project_deployments_router.post(
    '/environments/{env_slug}/deployments',
    status_code=201,
    dependencies=[fastapi.Depends(stage_approvals.agent_record)],
    response_model=UnattachedDeploymentResponse,
)
async def record_unattached_deployment(
    org_slug: str,
    project_id: str,
    env_slug: str,
    body: UnattachedDeploymentBody,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> UnattachedDeploymentResponse:
    """Record a deployment against a project and environment.

    The release-scoped endpoint cannot express a deployment whose
    release is unknown, and dropping such an event is how a real
    rollout went unrecorded whenever release identity drifted.  This
    records it anyway: the tag and committish the caller could not
    resolve are stored on the node, and the sweeper attaches
    ``HAS_DEPLOYMENT`` when the Release turns up.

    A release that *is* resolvable is attached immediately, so a caller
    that only lacks the lookup does not create a correlation backlog.
    """
    # The permission is global, and the upsert matches the project and
    # the org-scoped environment independently: PROJECT_MEMBER on the
    # mount makes the org in the path own the project.
    # Releases store the short form, so a caller reporting a full SHA
    # would otherwise never match one.
    committish = (
        versioning.short_committish(body.committish)
        if body.committish
        else None
    )
    release_id = await _release_id_for(
        db,
        project_id=project_id,
        tag=body.tag,
        committish=committish or '',
    )
    result = await deployment_nodes.upsert_deployment(
        db,
        org_slug=org_slug,
        project_id=project_id,
        env_slug=env_slug,
        release_id=release_id,
        status=body.status,
        note=body.note,
        external_run_id=body.external_run_id,
        external_run_url=body.external_run_url,
        release_tag=body.tag,
        release_committish=committish,
        source='gateway',
        announce=auth.principal_name != principals.DEPLOYMENT_SYNC,
    )
    if result is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=(
                f'Project {project_id!r} or environment {env_slug!r} in '
                f'organization {org_slug!r} not found'
            ),
        )
    # A DeploymentStatusPolicy scores the project on its current
    # deployment status, which this write can change -- the same reason
    # the release-scoped endpoint enqueues.
    await score_queue.enqueue_recompute(
        valkey_client, project_id, 'deployment_status_change'
    )
    return UnattachedDeploymentResponse(
        deployment_id=result.id, release_id=release_id
    )


class DeploymentFieldsResponse(pydantic.BaseModel):
    """The blueprint properties of one deployment.

    ``fields`` has a value for each property that a matching
    ``Deployment`` blueprint declares: the stored value, else the
    default of the property, else ``None``. ``schemas`` holds the JSON
    Schema of each matching blueprint, by priority, so an agent can
    find the structure of the properties.
    """

    id: str
    environment: str
    status: str | None = None
    fields: dict[str, typing.Any]
    schemas: list[dict[str, typing.Any]]


def _merge_patch(target: typing.Any, patch: typing.Any) -> typing.Any:
    """Apply a JSON merge patch (RFC 7396) to ``target``."""
    if not isinstance(patch, dict):
        return patch
    result: dict[str, typing.Any] = (
        dict(typing.cast(dict[str, typing.Any], target))
        if isinstance(target, dict)
        else {}
    )
    for key, value in typing.cast(dict[str, typing.Any], patch).items():
        if value is None:
            result.pop(key, None)
        else:
            result[key] = _merge_patch(result.get(key), value)
    return result


def _with_defaults(
    matches: list[common_models.Blueprint], stored: dict[str, typing.Any]
) -> dict[str, typing.Any]:
    """Return the value of each declared property: the stored value,
    else the default."""
    return {
        name: stored.get(name, prop.default)
        for bp in matches
        for name, prop in (bp.json_schema.properties or {}).items()
    }


async def _deployment_fields(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    env_slug: str,
    deployment_id: str,
) -> tuple[DeploymentFieldsResponse, list[common_models.Blueprint]]:
    """Return the blueprint properties of a deployment and its matching
    blueprints, or raise 404."""
    node = await fetch_or_404(
        deployment_nodes.get_fields,
        db,
        org_slug=org_slug,
        project_id=project_id,
        env_slug=env_slug,
        deployment_id=deployment_id,
        detail=f'Deployment {deployment_id!r} not found',
    )
    matches = await blueprints.matching_blueprints(
        db,
        'Deployment',
        {'project_type': node.project_types, 'environment': env_slug},
    )
    response = DeploymentFieldsResponse(
        id=deployment_id,
        environment=env_slug,
        status=node.status,
        fields=_with_defaults(matches, node.fields),
        schemas=[
            bp.json_schema.model_dump(  # pyright: ignore[reportUnknownMemberType]
                mode='json', by_alias=True, exclude_none=True
            )
            for bp in matches
        ],
    )
    return response, matches


@project_deployments_router.get(
    '/environments/{env_slug}/deployments/{deployment_id}',
    response_model=DeploymentFieldsResponse,
)
async def get_deployment_fields(
    org_slug: str,
    project_id: str,
    env_slug: str,
    deployment_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
) -> DeploymentFieldsResponse:
    """Return the blueprint properties of a deployment."""
    response, _matches = await _deployment_fields(
        db, org_slug, project_id, env_slug, deployment_id
    )
    return response


@project_deployments_router.patch(
    '/environments/{env_slug}/deployments/{deployment_id}',
    response_model=DeploymentFieldsResponse,
)
async def patch_deployment_fields(
    org_slug: str,
    project_id: str,
    env_slug: str,
    deployment_id: str,
    body: dict[str, typing.Any],
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> DeploymentFieldsResponse:
    """Update the blueprint properties of a deployment.

    The body is a JSON merge patch (RFC 7396) of the properties: an
    object value merges into the stored object, and ``null`` removes a
    key. So an agent that records a fact under a new key of an object
    sends only that key. Each property that the body changes must
    agree with the ``Deployment`` blueprints that match the project
    types and the environment.

    Raises:
        404: The deployment is not in the project and environment.
        422: ``custom_fields_invalid`` -- no matching blueprint
            declares a property, or a value does not agree with its
            schema.

    """
    response, matches = await _deployment_fields(
        db, org_slug, project_id, env_slug, deployment_id
    )

    def update(stored: dict[str, typing.Any]) -> dict[str, typing.Any]:
        # Merge into the stored values, not the defaults, so that a
        # default is never written as a recorded fact.
        merged = _merge_patch(stored, body)
        clean = blueprint_values.validate(
            matches,
            {name: merged.get(name) for name in body},
            partial=True,
            noun='deployment',
        )
        # A value that no matching blueprint declares now stays stored.
        return {
            name: value
            for name, value in {**stored, **clean}.items()
            if value is not None
        }

    stored = await deployment_nodes.update_fields(db, deployment_id, update)
    response.fields = _with_defaults(matches, stored)
    return response


@project_deployments_router.post('/resync', status_code=202)
async def resync_project_deployments(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
    source: str | None = None,
    limit: int = fastapi.Query(default=1, ge=1, le=100),
) -> DeploymentResyncEnqueueResponse:
    """Enqueue a backfill of Release and Deployment nodes.

    The worker asks the project's deployment plugin for the most recent
    ``limit`` deployments per environment, upserts any missing
    ``Release`` nodes, and dedup-appends ``DeploymentEvent`` rows so the
    badges advance even when the gateway webhook flow has lapsed.  A
    deep backfill makes hundreds of remote API calls, so the work runs
    as a Valkey-stream job; poll ``GET /deployments/sync-status`` for
    the outcome.  No ``operations_log`` audit row is written -- the
    ``Deployment`` node already carries the original creator via
    ``performed_by``.

    ``limit`` defaults to 1 (cheap webhook-lapse catch-up).  Raise it
    (up to 100, the GitHub per-page ceiling) for a deeper backfill that
    re-resolves ``performed_by`` on historical events -- e.g. to fix
    stale deploy attribution after a user links their identity.

    Surfaces 400 when the project's deployment plugin does not
    advertise ``supports_deployment_sync`` -- callers should hide the
    button using the plugin manifest flag.  Returns ``enqueued=False``
    when the job was debounced or Valkey is unavailable.
    """
    await _require_delivery_enabled(db, project_id)
    resolved = await resolve_capability(db, project_id, 'deployment', source)
    _require_deployment_sync_support(resolved)
    requested_by = auth.principal_name
    # Captured before the XADD: every worker write for this job lands
    # after the enqueue, so guarding the optimistic ``queued`` on this
    # timestamp keeps it from clobbering a worker that already advanced
    # (or even finished) the run before this write executes.
    enqueued_at = deployment_sync_service.now_iso()
    enqueued = await deployment_sync_queue.enqueue_deployment_sync(
        valkey_client, org_slug, project_id, requested_by, limit=limit
    )
    if enqueued:
        # Optimistic, best-effort: if the worker has already flipped the
        # project to ``running``, that newer write must win -- so this
        # one does not retry the concurrent-update conflict and skips
        # the write entirely once ``deployment_sync_at`` has advanced
        # past the enqueue time.
        await deployment_sync_service.set_status(
            db,
            project_id,
            status='queued',
            requested_by=requested_by,
            retry=False,
            only_if_before=enqueued_at,
        )
    return DeploymentResyncEnqueueResponse(enqueued=enqueued)


@project_deployments_router.get('/sync-status')
async def get_deployment_sync_status(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
) -> deployment_sync_service.DeploymentSyncStatus:
    """Return the project's last deployment-resync state."""
    del org_slug
    return await deployment_sync_service.read_status(db, project_id)


@project_deployments_router.get('/promote-status')
async def get_promote_status(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    tag: str | None = None,
) -> release_promote_service.PromoteStatus:
    """Return the project's in-flight (or last) promote state.

    The dispatch-driven promote returns as soon as the Release workflow is
    dispatched, so this is how the UI follows the rest: ``building`` while
    the artifact builds, ``deploying`` while the Deployment Imbi created
    rolls out, then ``success`` once that rollout reports success.

    Three ways it can end short of that, differing in what the operator
    has to do next: ``build_failed`` blocks the release (fix the build and
    promote a bumped version, or unblock to retry); ``deploy_failed``
    leaves the tag shippable (redeploy it once the cause is fixed);
    ``failed`` means Imbi lost track of the build or the rollout, so the
    outcome is unknown and the tag is likewise left shippable.

    Without ``tag``, this is the last promote of the project: a promote
    of another tag writes over it. With ``tag``, this is the last
    promote of that tag, so a watcher of one promote can always see its
    result. The record of a tag is on its ``Release``: if the tag has no
    ``Release``, only the project slot gets the promote, and a read with
    ``tag`` returns ``idle``.
    """
    del org_slug
    return await release_promote_service.read_status(db, project_id, tag)


@project_deployments_router.get('/runs/{run_id}')
async def get_deployment_run(
    org_slug: str,
    project_id: str,
    run_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    source: str | None = None,
) -> DeploymentRun:
    """Fetch live status for an in-flight deployment workflow run.

    Pass-through to plugin ``get_deployment_status``.  Used by the UI's
    TanStack Query ``refetchInterval`` hook to flip
    ``in_progress → success / failed`` without a page reload.
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)
    try:
        return await call_with_timeout(
            handler.get_deployment_status(ctx, credentials, run_id=run_id)
        )
    except NotImplementedError as exc:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Plugin {resolved.plugin_slug!r} does not report '
                'deployment status.'
            ),
        ) from exc


async def find_deployments(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    *,
    environment: str,
    ref: str,
    since: datetime.datetime,
) -> tuple[ResolvedCapability, list[DeploymentRun]]:
    """Return the project's deployment plugin, and the deployments of
    ``ref`` to ``environment`` that it made at or after ``since``.

    Raises:
        400: The plugin cannot find deployments.
        404: The project is not in the organization.

    """
    if not await _project_in_org(db, org_slug, project_id):
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Project {project_id!r} not found in {org_slug!r}',
        )
    # A read-only lookup: an operator with no connected identity uses
    # the Integration's service credentials.
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        auth,
        environment=environment,
        best_effort_identity=True,
    )
    try:
        runs = await call_with_timeout(
            _handler(resolved).find_deployments(ctx, credentials, ref, since)
        )
    except NotImplementedError as exc:
        raise fastapi.HTTPException(
            status_code=400,
            detail=f'Plugin {resolved.plugin_slug!r} cannot find deployments.',
        ) from exc
    return resolved, runs


async def _assert_ref_unmoved(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    ref: str,
    sha: str | None,
) -> None:
    """Refuse with 409 when ``ref`` no longer names ``sha``.

    ``None`` means there is no sha to check.
    The dispatch sends a ref name, not the sha that the release-period
    gate checked. A failed resolve raises, so this fails closed. The
    window between this resolve and the dispatch stays open (#1321,
    #1331).
    """
    if sha is None:
        return
    current = await call_with_timeout(
        handler.resolve_committish(ctx, credentials, committish=ref)
    )
    # ``sha`` can be a short commit, such as the committish of a cut.
    if not versioning.same_commit(current.sha, sha):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'{ref} names {current.sha}, not {sha}: it moved or was '
                f'made at another commit, so Imbi did not use it.'
            ),
        )


async def _assert_can_ship(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    environment: str,
    refs: list[str],
    *,
    new_tag: str | None = None,
) -> str | None:
    """Refuse a change that a release period, a gate of a process, or an
    environment that needs an approval for each deploy holds.
    Return the sha that they checked, if any."""
    period = await release_periods.assert_not_in_release_period(
        db, org_slug, project_id, environment, refs, new_tag=new_tag
    )
    gate = await stage_approvals.assert_approved(
        db,
        project_id,
        environment,
        refs,
        new_tag=new_tag,
        contains=_contains(db, org_slug, project_id),
    )
    approved = await deploy_approvals.assert_approved(
        db, org_slug, project_id, environment, refs, new_tag=new_tag
    )
    checked = {sha for sha in (gate, period, approved) if sha}
    if len(checked) > 1:
        # The ref moved while the gates read it: each gate must check the
        # commit that ships.
        raise fastapi.HTTPException(
            status_code=409,
            detail=f'{", ".join(refs)} moved during the checks; try again',
        )
    return gate or period or approved


async def _handle_deploy(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    body: DeployActionRequest,
    *,
    background: fastapi.BackgroundTasks,
    source: str | None,
) -> DeploymentTriggerResponse:
    env_flags = await _load_env_flags(
        db,
        org_slug=org_slug,
        env_slug=body.environment,
    )
    if not env_flags.found:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Environment {body.environment!r} not found',
        )
    if not env_flags.can_deploy:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Environment {body.environment!r} has can_deploy=false; '
                'direct deploys are disabled.  Use promote, or enable '
                "this env's can_deploy flag."
            ),
        )
    autonomous.require_environment_autonomous(
        auth,
        environment=body.environment,
        allow_autonomous=env_flags.allow_autonomous,
    )
    # Refuse before touching the plugin: a blocked release must not reach
    # the remote at all, and the check is a single graph read.
    await _assert_not_blocked(
        db,
        project_id,
        tag=body.ref_label,
        committish=body.committish[:7].lower(),
    )
    # The dispatch ships ``ref_label`` when it is set, so it is gated too.
    approved = await _assert_can_ship(
        db,
        org_slug,
        project_id,
        body.environment,
        [body.committish, body.ref_label or ''],
    )
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        auth,
        source=source,
        environment=body.environment,
    )
    handler = _handler(resolved)

    # Last gate before anything irreversible: nothing has been dispatched
    # yet, so a 409 here leaves nothing to clean up and the client can
    # resubmit with the acknowledgement set.  Unlike promote and release,
    # the ref being shipped is the ref being asked about -- a deploy names
    # a commit or a tag directly, and both carry whatever check-runs the
    # remote has for them.
    ci_status = await _assert_ci_not_failing(
        handler,
        ctx,
        credentials,
        auth,
        committish=body.committish,
        acknowledged=body.acknowledge_ci_failure,
        action=body.action,
    )

    # Merge env_payloads (from USES_PLUGIN edge) under the caller's
    # explicit ``body.inputs`` so a manual input override always wins.
    # Coerce to strings: the plugin interface (``trigger_deployment``)
    # types ``inputs`` as ``dict[str, str]`` because GitHub's workflow
    # ``inputs`` map only accepts strings.  env_payloads carry richer
    # JSON-shaped values per the plan; we stringify scalars here and
    # JSON-encode anything else so they still round-trip into the
    # workflow.
    merged_inputs: dict[str, str] | None
    if ctx.environment_config or body.inputs:
        merged_inputs = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in ctx.environment_config.items()
        }
        if body.inputs:
            merged_inputs.update(body.inputs)
    else:
        merged_inputs = None

    ref = body.ref_label or body.committish

    async def _assert_unmoved(c: PluginContext) -> None:
        await _assert_ref_unmoved(
            handler, c, _resolve_credentials(c, credentials), ref, approved
        )

    # Same identity boundary as the dispatch, so an expired token is
    # refreshed instead of failing the lookup.
    await call_with_identity_retry(
        db, ctx, resolved, auth, fn=_assert_unmoved, attached=True
    )

    async def _trigger(c: PluginContext) -> DeploymentRun:
        return await call_with_timeout(
            handler.trigger_deployment(
                c,
                _resolve_credentials(c, credentials),
                ref_or_sha=ref,
                inputs=merged_inputs,
            )
        )

    run = await call_with_identity_retry(
        db, ctx, resolved, auth, fn=_trigger, attached=True
    )
    await persist_link_writeback(db, ctx)
    LOGGER.info(
        'Deployment triggered: project=%s env=%s ref=%s plugin=%s '
        'action=%s actor=%s run_id=%s',
        project_id,
        body.environment,
        ref,
        resolved.plugin_slug,
        body.action,
        ctx.actor_user_id,
        run.run_id,
    )
    note = f'via {resolved.plugin_slug}'
    committish_short = body.committish[:7].lower()
    candidate_tag = (
        body.ref_label
        if body.ref_label and _SEMVER_REF_RE.match(body.ref_label)
        else None
    )

    async def _append(
        release_id: str,
    ) -> tuple[ReleaseEnvironmentEdgeResponse, AppendOutcome] | None:
        appended = await append_deployment_event(
            db,
            org_slug=org_slug,
            project_id=project_id,
            release_id=release_id,
            env_slug=body.environment,
            status='in_progress',
            note=note,
            external_run_id=str(run.run_id) if run.run_id else None,
            external_run_url=run.run_url,
            credential=ctx.credential_note,
        )
        return None if isinstance(appended, str) else appended

    # Look up the release that was deployed. Try (committish, tag) first
    # so a SHA that ships under a tag matches the tagged Release node;
    # fall back to (committish, None) so a raw-SHA deploy still finds
    # an untagged Release if one exists.
    result: tuple[ReleaseEnvironmentEdgeResponse, AppendOutcome] | None = None
    matched_tag: str | None = None
    release_found = False
    for try_tag in [candidate_tag, None] if candidate_tag else [None]:
        release_id = await _release_id_for(
            db,
            project_id=project_id,
            committish=committish_short,
            tag=try_tag,
        )
        if release_id is None:
            continue
        release_found = True
        result = await _append(release_id)
        if result is not None:
            matched_tag = try_tag
            break
    if not release_found:
        # No Release names this deploy yet -- typically a raw commit
        # shipped to the first environment.  Create it the way resync
        # would on observing the same deployment, so the rollout is
        # recorded now rather than only if a webhook later reports it.
        try:
            matched_tag = candidate_tag or await _existing_tag_for_committish(
                db, project_id=project_id, committish=committish_short
            )
        except ValueError:
            LOGGER.warning(
                'Deploy triggered for project=%s committish=%s but several'
                ' tagged Releases carry that commit; not recorded',
                project_id,
                committish_short,
            )
        else:
            result = await _append(
                await _upsert_release_node(
                    db,
                    project_id=project_id,
                    tag=matched_tag,
                    committish=committish_short,
                    title=matched_tag or body.ref_label or committish_short,
                    notes_markdown='',
                    release_url=None,
                    created_by=auth.principal_name,
                )
            )
    if result is None:
        LOGGER.warning(
            'Deploy triggered for project=%s committish=%s tag=%s but it'
            ' could not be recorded; audit row suppressed',
            project_id,
            committish_short,
            candidate_tag,
        )
    else:
        # H13: defer the operations_log ClickHouse insert until after
        # the response goes out. The graph write that establishes the
        # DeploymentEvent already succeeded; the audit row only feeds
        # the activity history and can lag by milliseconds.
        background.add_task(
            _record_deployment_audit,
            db=db,
            project_id=project_id,
            project_slug=ctx.project_slug,
            environment_slug=body.environment,
            recorded_by=auth.principal_name,
            action=body.action,
            tag=matched_tag,
            committish=committish_short,
            plugin_slug=resolved.plugin_slug,
            run_url=run.run_url,
            external_run_id=str(run.run_id) if run.run_id else None,
            ci_status=ci_status,
            # Past the gate with a red status means the operator
            # acknowledged it -- _assert_ci_not_failing raised otherwise.
            ci_override=ci_status == 'fail',
            credential=ctx.credential_note,
        )
    return DeploymentTriggerResponse(
        run=run,
        plugin_id=resolved.integration_id,
        plugin_slug=resolved.plugin_slug,
        recorded=result is not None,
    )


#: How :func:`_cut_tag` went: it made the tag, found it on the remote
#: already, or failed.
TagCut = typing.Literal['created', 'existed', 'failed']


async def _cut_tag(
    db: graph.Graph,
    *,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    handler: DeploymentCapability,
    credentials: dict[str, str],
    auth: permissions.AuthContext,
    from_committish: str,
    tag: str,
    tag_message: str,
    warnings: list[str],
    project_id: str,
    log_context: str = '',
) -> TagCut:
    """Cut a git tag at ``from_committish`` on the remote, and return
    whether this call created it, found it already there, or failed.

    The first half of cutting a release.  A plugin with no ``create_tag``
    is a 400 -- the action is simply unavailable -- but a remote failure
    degrades to a warning appended to ``warnings`` rather than raising,
    so a flaky GitHub API doesn't bury the audit trail.  A 422
    "already exists" is the idempotent re-run and is not a warning.
    ``log_context`` is an opaque label (e.g. the target env, or
    ``'release-cut'``) used only in log lines.
    """

    async def _create_tag(c: PluginContext) -> typing.Any:
        return await call_with_timeout(
            handler.create_tag(
                c,
                _resolve_credentials(c, credentials),
                sha=from_committish,
                tag=tag,
                message=tag_message,
            )
        )

    try:
        await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_create_tag, attached=True
        )
    except NotImplementedError as exc:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Plugin {resolved.plugin_slug!r} does not support '
                'creating tags; this action is not available.'
            ),
        ) from exc
    except Exception as exc:
        if _is_already_exists_error(exc):
            LOGGER.debug(
                'create_tag: tag %s already exists for project=%s, continuing',
                tag,
                project_id,
            )
            return 'existed'
        LOGGER.exception(
            'create_tag failed for project=%s context=%s tag=%s',
            project_id,
            log_context,
            tag,
        )
        warnings.append(_promote_warning('create_tag', exc))
        return 'failed'
    return 'created'


async def _create_remote_release(
    db: graph.Graph,
    *,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    handler: DeploymentCapability,
    credentials: dict[str, str],
    auth: permissions.AuthContext,
    tag: str,
    release_name: str | None,
    release_notes_markdown: str,
    prerelease: bool,
    warnings: list[str],
    project_id: str,
    log_context: str = '',
) -> typing.Any:
    """Create the release on the remote for an already-cut ``tag``.

    The second half of cutting a release, split out so a promote can
    defer it until the rollout succeeds (see :func:`publish_release`).
    Returns the plugin-returned ``ReleaseInfo`` on success, or ``None``
    when the plugin has no ``create_release``, the release already
    exists, or the call failed (in which case a warning is appended).
    """

    async def _create_release(c: PluginContext) -> typing.Any:
        return await call_with_timeout(
            handler.create_release(
                c,
                _resolve_credentials(c, credentials),
                tag=tag,
                name=release_name or tag,
                body_markdown=release_notes_markdown,
                prerelease=prerelease,
            )
        )

    try:
        return await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_create_release, attached=True
        )
    except NotImplementedError:
        LOGGER.info(
            'Plugin %r has no create_release; tag-only',
            resolved.plugin_slug,
        )
        return None
    except Exception as exc:
        if _is_already_exists_error(exc):
            LOGGER.debug(
                'create_release: %s already exists for project=%s',
                tag,
                project_id,
            )
        else:
            LOGGER.exception(
                'create_release failed for project=%s context=%s tag=%s',
                project_id,
                log_context,
                tag,
            )
            warnings.append(_promote_warning('create_release', exc))
        return None


async def _cut_tag_and_release(
    db: graph.Graph,
    *,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    handler: DeploymentCapability,
    credentials: dict[str, str],
    auth: permissions.AuthContext,
    from_committish: str,
    tag: str,
    release_name: str | None,
    release_notes_markdown: str,
    prerelease: bool,
    warnings: list[str],
    project_id: str,
    approved: str | None = None,
    log_context: str = '',
) -> tuple[TagCut, typing.Any]:
    """Cut a git tag *and* create its release at ``from_committish``.

    Backs the library ``releases/cut`` action, where there is no
    deployment to gate the release on so both halves run in one step.
    ``promote`` deliberately does *not* use this: it cuts the tag now
    (:func:`_cut_tag`) and defers the release to :func:`publish_release`.
    ``approved``: the sha that a gate checked. The tag must name it, also
    when the tag was there before or Imbi could not cut it.
    Returns how the tag cut went (:data:`TagCut`) and the
    plugin-returned ``ReleaseInfo`` (see :func:`_create_remote_release`).
    """
    cut = await _cut_tag(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        from_committish=from_committish,
        tag=tag,
        tag_message=release_name or tag,
        warnings=warnings,
        project_id=project_id,
        log_context=log_context,
    )
    # A tag that was there before must name the requested commit too, so
    # that the Release is not recorded for a commit the tag does not name.
    expected = approved
    if expected is None and cut == 'existed':
        expected = from_committish
    await _assert_ref_unmoved(
        handler, ctx, _resolve_credentials(ctx, credentials), tag, expected
    )
    release_info = await _create_remote_release(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        tag=tag,
        release_name=release_name,
        release_notes_markdown=release_notes_markdown,
        prerelease=prerelease,
        warnings=warnings,
        project_id=project_id,
        log_context=log_context,
    )
    return cut, release_info


async def _promote_cut_tag(
    db: graph.Graph,
    *,
    ctx: PluginContext,
    resolved: ResolvedCapability,
    handler: DeploymentCapability,
    credentials: dict[str, str],
    auth: permissions.AuthContext,
    body: PromoteActionRequest,
    warnings: list[str],
    project_id: str,
) -> None:
    """Cut the promote's tag; the release is published after the rollout.

    Promote creates the git tag and stops there.  The GitHub Release is
    the *ratification* of a release that actually shipped, so it is
    published from the ``deployment_status`` webhook once the deploy
    reports success -- and a failed rollout leaves a blocked release
    rather than a ratified one.
    """
    await _cut_tag(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        from_committish=body.from_committish,
        tag=body.tag,
        tag_message=body.release_name or body.tag,
        warnings=warnings,
        project_id=project_id,
        log_context=body.to_environment,
    )


#: Inputs ``release.yml`` declares.  The shared ``release-tag.yaml``
#: treats an empty ``commit`` as "release the tip of the default branch",
#: so omitting it would silently tag something other than the build being
#: promoted -- a green release of the wrong tree.  ``create_deployment``
#: is the D6 seam from ENG-101: the workflow stops creating the
#: Deployment once Imbi does.
#:
#: Only the first three are universal.  ``environment`` and
#: ``create_deployment`` are declared by the workflow a *deployable*
#: project dispatches; the releasable (library / image) variant drops
#: both, so :func:`_dispatch_release_build` gates them on the project
#: type's ``deployable`` flag.
_RELEASE_WORKFLOW_DESCRIPTION_INPUT = 'description'
_RELEASE_WORKFLOW_NOTES_INPUT = 'release_notes'
_RELEASE_WORKFLOW_COMMIT_INPUT = 'commit'
_RELEASE_WORKFLOW_ENVIRONMENT_INPUT = 'environment'
_RELEASE_WORKFLOW_CREATE_DEPLOYMENT_INPUT = 'create_deployment'


async def _default_branch(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
) -> str | None:
    """The repo's default branch, for use as a dispatch ref.

    ``workflow_dispatch`` resolves the workflow file on the ref it is
    given, and a freshly-promoted tag does not exist yet -- the workflow
    is what creates it.  So the dispatch runs from the default branch and
    the workflow checks out the version itself.
    """
    refs = await _best_effort(
        handler.list_refs(ctx, credentials, kind='default'),
        f'list_refs kind=default for project {ctx.project_id}',
    )
    for ref in refs or []:
        if ref.name:
            return ref.name
    return None


#: How many workflow names a failed preflight lists back.  Enough to
#: spot a typo against, short enough that a repo with a hundred workflows
#: doesn't turn one error message into a wall of text.
_WORKFLOW_SUGGESTION_LIMIT = 10


def _names_workflow(
    candidate: plugin_base.WorkflowFile, workflow: str
) -> bool:
    """True when *candidate* is the workflow ``artifact_workflow`` names.

    The option carries whatever the operator typed into the Integration
    form, and a dispatch endpoint accepts more than one spelling of the
    same workflow: its remote id, its repo-relative path, or just the
    file name.  All three are accepted here so a working configuration
    never trips the preflight.
    """
    return workflow in {
        candidate.id,
        candidate.path,
        candidate.path.rsplit('/', 1)[-1],
    }


async def _assert_workflow_exists(
    handler: DeploymentCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    workflow: str,
) -> None:
    """Refuse a dispatch the remote has no workflow for.

    ``artifact_workflow`` is operator-entered and never validated against
    the repo, so a typo, a rename, or a workflow that was deleted names
    nothing on the remote.  Dispatching it anyway 404s inside
    ``create_deployment_artifact`` and surfaces as a bare 500 with the
    remote's "Not Found" reaching only the API log.  Checking first turns
    that into a 400 that names the workflow, and -- because this runs
    ahead of the ``Release`` node write -- leaves nothing behind.

    Fails open.  A capability that cannot list workflows, or a listing
    call that errors, degrades to ``None`` through :func:`_best_effort`
    and the dispatch proceeds: this exists to explain a misconfiguration,
    not to add a second way for a good release to fail.  An empty list is
    *not* that case -- a repo with no workflows genuinely cannot run this
    one.
    """
    workflows = await _best_effort(
        handler.list_workflows(ctx, credentials),
        f'list_workflows for project {ctx.project_id}',
    )
    if workflows is None:
        return
    if any(_names_workflow(candidate, workflow) for candidate in workflows):
        return
    names = sorted(
        candidate.path.rsplit('/', 1)[-1]
        for candidate in workflows
        if candidate.path
    )
    available = ', '.join(names[:_WORKFLOW_SUGGESTION_LIMIT]) or 'none'
    if len(names) > _WORKFLOW_SUGGESTION_LIMIT:
        available += ', ...'
    LOGGER.warning(
        'Release workflow %r is not present in the repository for project '
        '%s; refusing to dispatch it',
        workflow,
        ctx.project_id,
    )
    raise fastapi.HTTPException(
        status_code=400,
        detail=(
            f'The configured Release workflow {workflow!r} does not exist '
            f"in this project's repository, so there is nothing to "
            f'dispatch. Correct the Release workflow option on the '
            f'integration, or clear it to cut the tag directly. '
            f'Workflows found: {available}.'
        ),
    )


def _explain_dispatch_failure(
    exc: BaseException, *, workflow: str, ref: str
) -> fastapi.HTTPException | None:
    """Translate a refused dispatch into an answer, when we know one.

    ``create_deployment_artifact`` fails against the remote's dispatch
    endpoint, and the statuses that endpoint answers with are
    diagnostic -- each names a misconfiguration an operator can act on.
    Unhandled they all arrive as a bare 500 whose cause reaches only the
    API log, which is the whole complaint in issue #215.

    Returns ``None`` for anything unrecognized -- including the 503 a
    plugin timeout has already raised -- so the original exception and
    its traceback survive instead of being flattened into a guess.

    The remote's own message is deliberately not echoed into the detail:
    it is logged at the call site, for the reason :func:`_promote_warning`
    documents.
    """
    if isinstance(exc, fastapi.HTTPException):
        return None
    if not isinstance(exc, httpx.HTTPStatusError):
        return None
    status = exc.response.status_code
    if status == 404:
        # Reachable despite the preflight, which fails open when the
        # workflow listing itself could not be read.
        return fastapi.HTTPException(
            status_code=400,
            detail=(
                f'The remote has no Release workflow named {workflow!r}, so '
                f'there was nothing to dispatch. Correct the Release '
                f'workflow option on the integration, or clear it to cut '
                f'the tag directly.'
            ),
        )
    if status == 422:
        return fastapi.HTTPException(
            status_code=400,
            detail=(
                f'The remote refused to run {workflow!r} as configured. That '
                f'is what it reports when the workflow declares no '
                f'workflow_dispatch trigger, when the file is absent from '
                f'{ref!r}, and when the workflow does not declare an input '
                f"Imbi sends. The remote's own message is in the API log."
            ),
        )
    if status == 403:
        return fastapi.HTTPException(
            status_code=403,
            detail=(
                f'The remote refused to dispatch {workflow!r}. That is what '
                f'a disabled workflow reports, and what a credential without '
                f'permission to run workflows reports.'
            ),
        )
    return fastapi.HTTPException(
        status_code=502,
        detail=(
            f'The remote answered HTTP {status} when Imbi tried to dispatch '
            f'{workflow!r}. The release build was not started.'
        ),
    )


async def _delete_release_node(
    db: graph.Graph, *, project_id: str, release_id: str, owner: str
) -> None:
    """Undo the ``Release`` node write a failed dispatch orphaned.

    Only ever called for a node :func:`_dispatch_release_build` created
    moments earlier and then could not dispatch, so nothing on it is
    worth keeping: no ``DEPLOYED_TO`` edge, no block, no
    ``operations_log`` row (the watcher writes that after a green build)
    and no embedding rows (those follow the typed node writers, not the
    raw upsert this reverses).  ``DETACH DELETE`` takes the
    ``HAS_RELEASE`` edge with it.

    Not called for a node that already existed when the dispatch probed
    for one -- re-promoting a tag lands on the earlier release, and
    deleting that would discard a real one.

    The delete occurs only while *owner* owns the node.  Another promote
    of the tag can claim the node after the failed dispatch ends its
    claim; that node is not deleted.  The ``SET`` before the delete
    takes the row lock, as in :func:`_owner_where`: a claim that commits
    during the statement makes it fail and run again.

    Best-effort: a promote that already has an error to report should
    report *that*, not a cleanup failure stacked on top of it.
    """
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    WHERE COALESCE(r.promote_owner, {owner}) = {owner}
    SET r.promote_owner = r.promote_owner
    WITH r
    DETACH DELETE r
    """
    try:
        await db.execute(
            query,
            {
                'project_id': project_id,
                'release_id': release_id,
                'owner': owner,
            },
            [],
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Could not remove release %s for project %s after its dispatch '
            'failed; it remains as a release with no tag on the remote',
            release_id,
            project_id,
            exc_info=True,
        )


async def _owned_status_write(
    write: collections.abc.Callable[..., collections.abc.Awaitable[bool]],
    *args: typing.Any,
    **kwargs: typing.Any,
) -> None:
    """Run an owner-scoped promote status *write*, best-effort.

    With an owner, :func:`release_promote_service.set_status` raises
    when the write fails.  The dispatch already has a result to report,
    so a failed status write is only logged.
    """
    try:
        await write(*args, **kwargs)
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Could not write promote status %s',
            kwargs.get('status'),
            exc_info=True,
        )


async def _untag_release_node(
    db: graph.Graph, *, project_id: str, release_id: str, owner: str
) -> None:
    """Take back the tag a failed dispatch put on an adopted Release.

    The counterpart to :func:`_delete_release_node` for the node
    :func:`_adopt_untagged_release` reached: that one is the untagged
    release the resync built from the commit's testing deployments, so
    it predates the promote and outlives it.  Only the tag comes off,
    which returns it to exactly what it was before the dispatch was
    attempted.

    ``SET r.tag = NULL`` rather than ``REMOVE``: it is what AGE
    supports, and every reader tests the tag with ``IS NULL`` /
    ``IS NOT NULL`` or ``COALESCE``, which cannot tell an absent
    property from a null one.

    The same statement clears the promote owner and state of the node.
    After the tag comes off, a status write by tag does not find the
    node, so a retry would get a 409 for a build that never started,
    and a stale owner would block a later adoption of the node.  The
    failed state stays on the Project slot and on any other Release of
    the tag (``_abandon`` writes it first).  A node that another promote
    owns is left alone.

    Best-effort, for the same reason the delete is: a promote that
    already has an error to report should report *that*.
    """
    query: typing.LiteralString = (
        'MATCH (:Project {{id: {project_id}}})'
        '-[:HAS_RELEASE]->(r:Release {{id: {release_id}}})'
        ' WHERE COALESCE(r.promote_owner, {owner}) = {owner}'
        ' SET r.tag = NULL, r.updated_at = {now}, ' + CLEAR_PROMOTE_OF_R
    )
    try:
        await db.execute(
            query,
            {
                'project_id': project_id,
                'release_id': release_id,
                'owner': owner,
                'now': datetime.datetime.now(datetime.UTC).isoformat(),
            },
            [],
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning(
            'Could not un-tag release %s for project %s after its dispatch '
            'failed; it remains tagged with no tag on the remote',
            release_id,
            project_id,
            exc_info=True,
        )


class _DispatchedBuild(typing.NamedTuple):
    """What :func:`_dispatch_release_build` leaves behind."""

    release_id: str
    artifact: plugin_base.ArtifactRun
    #: ``True`` when a watcher was queued.  ``False`` means the build runs
    #: but nothing will finish the promote.
    watched: bool
    warning: str | None


async def _claim_release_build(
    db: graph.Graph,
    project_id: str,
    *,
    tag: str,
    committish: str,
    environment: str,
    from_environment: str,
    requested_by: str,
    owner: str,
) -> None:
    """Claim the build of *tag*, or refuse with 409.

    ``_assert_no_release_in_flight`` only reads, so 2 requests for one
    tag can both pass it.  The claim is atomic, so only one of them
    dispatches (SYN-8).  The loser does not undo its release writes:
    they are on the node that the winner uses.
    """
    if not await release_promote_service.claim_build(
        db,
        project_id,
        tag=tag,
        committish=committish,
        environment=environment,
        from_environment=from_environment,
        requested_by=requested_by,
        owner=owner,
    ):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                f'Release {tag} is already building; wait for it to '
                f'finish before you start it again.'
            ),
        )


def _watch_warning(*, run_id: str | None, watched: bool) -> str | None:
    """Why no watcher finishes the release, or ``None`` if one does."""
    if not run_id:
        return (
            'The release workflow was dispatched but the remote did not '
            'report a run id, so Imbi cannot watch the build. Finish the '
            'release from the workflow run once it is green.'
        )
    if not watched:
        return (
            'The release build is running, but Imbi could not queue a '
            'watcher for it and will not finish the release automatically.'
        )
    return None


async def _dispatch_release_build(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    *,
    resolved: ResolvedCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    handler: DeploymentCapability,
    valkey_client: typing.Any,
    tag: str,
    committish: str,
    approved_sha: str = '',
    title: str,
    notes_markdown: str,
    to_environment: str = '',
    from_environment: str = '',
    deploy: bool,
    ci_status: plugin_base.CheckStatus = 'unknown',
) -> _DispatchedBuild:
    """Record the release, dispatch its build, and queue the watcher.

    Shared by the promote and the release-cut paths -- they differ only in
    whether a deployment follows, which the watcher reads off
    ``deploy``.

    The ``Release`` node is written *before* the dispatch on purpose: a
    build that fails needs something to block, and the node keyed on
    ``(tag, committish)`` is that something.  So a node can exist for a
    tag the remote never carries; the block and its reason are what
    distinguish that from a shipped release.

    That reasoning only covers failures *after* the dispatch, though, so
    everything that can fail before it runs first: the default-branch
    resolution, and the preflight that the configured workflow is
    something the remote can actually run.  A dispatch that fails anyway
    takes the node with it (:func:`_delete_release_node`) unless the node
    predates this call -- otherwise a release Imbi never dispatched is
    left looking like one it shipped, with no tag on the remote to match
    it, and it still satisfies the ``(tag, committish)`` gates in
    :func:`_open_blockers`.
    """
    ref = await _default_branch(handler, ctx, credentials)
    if ref is None:
        raise fastapi.HTTPException(
            status_code=502,
            detail=(
                "Could not resolve the repository's default branch, which "
                'is the ref the Release workflow must be dispatched from.'
            ),
        )
    workflow = str(
        ctx.capability_options.get('artifact_workflow') or ''
    ).strip()
    await _assert_workflow_exists(handler, ctx, credentials, workflow)
    requested_at = release_promote_service.now_iso()
    # Whether this call is the one that creates the node decides whether a
    # failed dispatch may delete it: re-promoting a tag lands on the
    # release the earlier promote created, and that one is not ours to
    # discard.
    existing_release_id = await _release_id_for(
        db,
        project_id=project_id,
        committish=versioning.short_committish(committish),
        tag=tag,
    )
    # The commit being promoted usually already has an untagged Release
    # holding its testing history; tag that one instead of leaving a
    # tagged sibling beside it.  A node reached this way is older than
    # this promote, so a failed dispatch takes back only the tag.
    adopted_release_id = await _adopt_untagged_release(
        db, project_id=project_id, committish=committish, tag=tag
    )
    release_id = await _upsert_release_node(
        db,
        project_id=project_id,
        tag=tag,
        committish=committish,
        title=title,
        notes_markdown=notes_markdown,
        release_url=None,
        created_by=auth.principal_name,
    )
    # Stamped before the dispatch, for the same reason the node itself is:
    # the decision to ship a red commit has to outlive a build that fails.
    await _set_release_ci_override(
        db,
        project_id=project_id,
        release_id=release_id,
        ci_status=ci_status,
        overridden_by=auth.principal_name,
    )
    inputs = {
        _RELEASE_WORKFLOW_DESCRIPTION_INPUT: title,
        _RELEASE_WORKFLOW_NOTES_INPUT: notes_markdown,
        # Never omitted: release-tag.yaml reads an empty ``commit`` as
        # "release the tip of the default branch".
        _RELEASE_WORKFLOW_COMMIT_INPUT: committish,
    }
    # The deployment inputs exist only in the workflow a deployable
    # project dispatches.  A releasable project's workflow declares
    # neither -- publishing *is* its release, so it has no deployment
    # seam to close -- and workflow_dispatch rejects the whole call with
    # a 422 when it is handed an input the workflow does not declare.
    if await _project_is_deployable(db, project_id):
        inputs[_RELEASE_WORKFLOW_CREATE_DEPLOYMENT_INPUT] = 'false'
        if to_environment:
            inputs[_RELEASE_WORKFLOW_ENVIRONMENT_INPUT] = to_environment

    async def _dispatch(c: PluginContext) -> plugin_base.ArtifactRun:
        return await call_with_timeout(
            handler.create_deployment_artifact(
                c,
                _resolve_credentials(c, credentials),
                ref=ref,
                version=tag,
                inputs=inputs,
            )
        )

    async def _abandon() -> None:
        """Undo what this call wrote, in the way that node allows.

        An adopted node predates the promote -- it carries the commit's
        testing history -- so only the tag this call put on it comes
        back off.  Deleting it would discard that history.

        The claim ends first, on every ``Release`` of the tag that this
        promote owns, while the node still carries the tag.
        """
        await _owned_status_write(
            functools.partial(release_promote_service.set_status, db),
            project_id,
            status='failed',
            tag=tag,
            committish=committish,
            environment=to_environment,
            from_environment=from_environment,
            requested_by=auth.principal_name,
            error='The release workflow was not dispatched.',
            owner=requested_at,
        )
        if adopted_release_id is not None:
            await _untag_release_node(
                db,
                project_id=project_id,
                release_id=adopted_release_id,
                owner=requested_at,
            )
        elif existing_release_id is None:
            await _delete_release_node(
                db,
                project_id=project_id,
                release_id=release_id,
                owner=requested_at,
            )

    await _claim_release_build(
        db,
        project_id,
        tag=tag,
        committish=committish,
        environment=to_environment,
        from_environment=from_environment,
        requested_by=auth.principal_name,
        owner=requested_at,
    )
    try:
        artifact = await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_dispatch, attached=True
        )
    except NotImplementedError as exc:
        await _abandon()
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Plugin {resolved.plugin_slug!r} cannot dispatch a release '
                'workflow; clear the Release workflow option to fall back '
                'to cutting the tag directly.'
            ),
        ) from exc
    except Exception as exc:
        # Anything else the remote or the transport raises: the build was
        # never accepted, so the release does not exist in any sense.
        await _abandon()
        # An HTTPException (e.g. the plugin timeout's 503) already is
        # the answer; it is expected, so do not log it as an error.
        log = (
            LOGGER.warning
            if isinstance(exc, fastapi.HTTPException)
            else LOGGER.exception
        )
        log(
            'create_deployment_artifact failed for project=%s tag=%s '
            'workflow=%s ref=%s',
            project_id,
            tag,
            workflow,
            ref,
        )
        if isinstance(exc, httpx.HTTPStatusError):
            LOGGER.error(
                'create_deployment_artifact HTTP %s response body: %s',
                exc.response.status_code,
                exc.response.text,
            )
        explained = _explain_dispatch_failure(exc, workflow=workflow, ref=ref)
        if explained is None:
            raise
        raise explained from exc
    await persist_link_writeback(db, ctx)

    job = release_promote_service.WatchJob(
        org_slug=org_slug,
        project_id=project_id,
        release_id=release_id,
        tag=tag,
        committish=committish,
        to_environment=to_environment,
        from_environment=from_environment,
        run_id=artifact.run_id or '',
        run_url=artifact.run_url or '',
        requested_by=auth.principal_name,
        deploy=deploy,
        approved_sha=approved_sha,
        requested_at=requested_at,
    )
    set_run_status = functools.partial(
        release_promote_service.set_status,
        db,
        project_id,
        tag=tag,
        committish=committish,
        environment=to_environment,
        from_environment=from_environment,
        artifact_run_id=artifact.run_id or '',
        artifact_run_url=artifact.run_url or '',
        requested_by=auth.principal_name,
    )
    if artifact.run_id:
        # Write the run before the enqueue: the watcher can finish
        # first, and a later 'building' would write over its result.
        # Only while this promote owns the tag: a newer promote can
        # have taken over a stale claim.
        await _owned_status_write(
            set_run_status, status='building', owner=requested_at
        )
    watched = bool(artifact.run_id) and (
        await release_promote_queue.enqueue_release_promote(valkey_client, job)
    )
    warning = _watch_warning(run_id=artifact.run_id, watched=watched)
    if warning:
        # A failed enqueue can still have stored the job, so a watcher
        # can run.  Write only while the build is still 'building' and
        # this promote owns it, so a result of the watcher stays.
        await _owned_status_write(
            set_run_status,
            status='failed',
            error=warning,
            owner=requested_at,
            while_status='building',
        )
    LOGGER.info(
        'Release workflow dispatched: project=%s %s->%s tag=%s commit=%s '
        'plugin=%s actor=%s run_id=%s deploy=%s watched=%s',
        project_id,
        from_environment or '-',
        to_environment or '-',
        tag,
        committish,
        resolved.plugin_slug,
        ctx.actor_user_id,
        artifact.run_id,
        deploy,
        watched,
    )
    return _DispatchedBuild(release_id, artifact, watched, warning)


async def _promote_via_dispatch(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    body: PromoteActionRequest,
    *,
    resolved: ResolvedCapability,
    ctx: PluginContext,
    credentials: dict[str, str],
    handler: DeploymentCapability,
    valkey_client: typing.Any,
    ci_status: plugin_base.CheckStatus = 'unknown',
) -> DeploymentTriggerResponse:
    """Dispatch the project's Release workflow instead of cutting the tag.

    The workflow creates the annotated tag and the remote Release, so Imbi
    does neither here; the deployment follows once the build is green.
    """
    # The dispatch gate re-checks this commit once the build is done.
    # A failed lookup must not block a promote that no period covers:
    # an empty value makes the gate re-resolve the short sha, and it
    # refuses there if a period applies and the lookup fails again.
    approved_sha = await _best_effort(
        release_periods.resolve_sha(project_id, body.from_committish),
        f'resolve approved commit for project {project_id}',
    )
    built = await _dispatch_release_build(
        db,
        org_slug,
        project_id,
        auth,
        resolved=resolved,
        ctx=ctx,
        credentials=credentials,
        handler=handler,
        valkey_client=valkey_client,
        tag=body.tag,
        committish=versioning.short_committish(body.from_committish),
        approved_sha=approved_sha or '',
        title=body.release_name or body.tag,
        notes_markdown=body.release_notes_markdown,
        to_environment=body.to_environment,
        from_environment=body.from_environment,
        deploy=await _project_is_deployable(db, project_id),
        ci_status=ci_status,
    )
    return DeploymentTriggerResponse(
        run=DeploymentRun(run_id='', status='queued'),
        plugin_id=resolved.integration_id,
        plugin_slug=resolved.plugin_slug,
        recorded=True,
        tag=body.tag,
        phase='building',
        artifact_run_id=built.artifact.run_id,
        artifact_run_url=built.artifact.run_url,
        watched=built.watched,
        warning=built.warning,
    )


async def _handle_promote(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    body: PromoteActionRequest,
    *,
    background: fastapi.BackgroundTasks,
    source: str | None,
    valkey_client: typing.Any = None,
) -> DeploymentTriggerResponse:
    env_flags = await _load_env_flags(
        db,
        org_slug=org_slug,
        env_slug=body.to_environment,
    )
    if not env_flags.found:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'Environment {body.to_environment!r} not found',
        )
    if not env_flags.can_promote:
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Environment {body.to_environment!r} has '
                'can_promote=false; promotion into this env is disabled.  '
                "Enable the env's can_promote flag to allow promotes."
            ),
        )
    autonomous.require_environment_autonomous(
        auth,
        environment=body.to_environment,
        allow_autonomous=env_flags.allow_autonomous,
    )

    # ``body.tag`` may name an existing release (promote-from-tag) or a SHA
    # a new tag gets cut at; ``from_committish`` is the build being
    # promoted.  Either identity resolving to a blocked release stops the
    # promote, so blocking a rolled-back tag also stops it being re-cut
    # from the same commit.
    await _assert_not_blocked(
        db,
        project_id,
        tag=body.tag,
        committish=body.from_committish[:7].lower(),
    )
    # Before the tag cut: a refused promote creates no tag or release.
    # An existing ``tag`` is what ships, so it must name the commit; a
    # tag not cut yet is cut at ``from_committish``.
    approved = await _assert_can_ship(
        db,
        org_slug,
        project_id,
        body.to_environment,
        [body.from_committish],
        new_tag=body.tag,
    )

    # A promote cuts a tag too, so the same duplicate-dispatch window is
    # open here.
    await _assert_no_release_in_flight(
        db, project_id, tag=body.tag, action='promote'
    )

    # Infer promote behaviour from the ref shape of ``body.tag``:
    #
    # * Matches a configured tag format (or, with none configured, any
    #   non-SHA ref) -> already a tag.  Skip ``create_tag`` +
    #   ``create_release``; call ``trigger_deployment`` so the repo's
    #   ``on: deployment`` workflow fires.  This is the "promote to prod
    #   from a stage release tag" path.
    # * Git short/full SHA                       -> cut a tag at the SHA
    #   and dispatch against it.  This is the "first promote off a build
    #   commit" path.  No GitHub Release is created here; publishing it
    #   is deferred until the rollout succeeds.
    # * A ref that fails a configured tag format  -> 400.  We refuse to
    #   silently cut a tag that violates the org/project-type policy; a
    #   typo at the API boundary should fail loudly.
    tag_formats = await _resolve_tag_formats(db, org_slug, project_id)
    patterns = [fmt.pattern for fmt in tag_formats]
    if not versioning.matches_tag_formats(
        body.tag, patterns
    ) and not versioning.is_commitish(body.tag):
        allowed = ', '.join(fmt.label for fmt in tag_formats)
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Promote target {body.tag!r} does not match any configured '
                f'tag format ({allowed}) and is not a git SHA (7-40 hex '
                'chars); refusing to cut a tag at an ambiguous ref.'
            ),
        )

    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        auth,
        source=source,
        environment=body.to_environment,
    )
    handler = _handler(resolved)

    # Last gate before anything irreversible: no tag has been cut and no
    # build dispatched yet, so a 409 here leaves nothing to clean up and
    # the client can simply resubmit with the acknowledgement set.
    ci_status = await _assert_ci_not_failing(
        handler,
        ctx,
        credentials,
        auth,
        committish=body.from_committish,
        acknowledged=body.acknowledge_ci_failure,
        action='promote',
    )

    # A project with a Release workflow configured takes the
    # dispatch-and-watch path: the workflow builds the artifact, cuts the
    # annotated tag and creates the remote Release, and only then does
    # Imbi deploy.  Nothing below this point runs for those projects.
    #
    # With the option blank, keep cutting the tag inline and ratifying the
    # Release from the deployment_status webhook (ENG-101).  That is the
    # right behaviour for a project whose artifacts are built outside
    # Imbi -- there is no build to wait on.
    if str(resolved.capability_options.get('artifact_workflow') or '').strip():
        return await _promote_via_dispatch(
            db,
            org_slug,
            project_id,
            auth,
            body,
            resolved=resolved,
            ctx=ctx,
            credentials=credentials,
            handler=handler,
            valkey_client=valkey_client,
            ci_status=ci_status,
        )

    warnings: list[str] = []
    run = DeploymentRun(run_id='', status='queued')
    # The GitHub Release is published by ``publish_release`` once the
    # rollout reports success, so a promote never returns a release URL.
    release_url: str | None = None

    await _promote_cut_tag(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        body=body,
        warnings=warnings,
        project_id=project_id,
    )

    promote_inputs: dict[str, str] | None
    if ctx.environment_config:
        promote_inputs = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in ctx.environment_config.items()
        }
    else:
        promote_inputs = None

    async def _assert_unmoved(c: PluginContext) -> None:
        await _assert_ref_unmoved(
            handler,
            c,
            _resolve_credentials(c, credentials),
            body.tag,
            approved,
        )

    # Outside the try below: a moved tag must refuse with 409, not
    # become a warning.
    await call_with_identity_retry(
        db, ctx, resolved, auth, fn=_assert_unmoved, attached=True
    )

    async def _trigger(c: PluginContext) -> DeploymentRun:
        return await call_with_timeout(
            handler.trigger_deployment(
                c,
                _resolve_credentials(c, credentials),
                ref_or_sha=body.tag,
                inputs=promote_inputs,
            )
        )

    try:
        run = await call_with_identity_retry(
            db, ctx, resolved, auth, fn=_trigger, attached=True
        )
    except Exception as exc:
        LOGGER.exception(
            'trigger_deployment failed for project=%s env=%s tag=%s',
            project_id,
            body.to_environment,
            body.tag,
        )
        if isinstance(exc, httpx.HTTPStatusError):
            LOGGER.error(
                'trigger_deployment HTTP %s response body: %s',
                exc.response.status_code,
                exc.response.text,
            )
        warnings.append(_promote_warning('trigger_deployment', exc))
        return DeploymentTriggerResponse(
            run=run,
            plugin_id=resolved.integration_id,
            plugin_slug=resolved.plugin_slug,
            recorded=False,
            release_url=release_url,
            tag=body.tag,
            warning='; '.join(warnings) if warnings else None,
        )

    await persist_link_writeback(db, ctx)

    # 4. Upsert the Release node so future deploys of the same tag
    #    can attach a DeploymentEvent.
    promoted_committish = body.from_committish[:7].lower()
    release_id = await _upsert_release_node(
        db,
        project_id=project_id,
        tag=body.tag,
        committish=promoted_committish,
        title=body.release_name or body.tag,
        notes_markdown=body.release_notes_markdown,
        release_url=release_url,
        created_by=auth.principal_name,
    )
    await _set_release_ci_override(
        db,
        project_id=project_id,
        release_id=release_id,
        ci_status=ci_status,
        overridden_by=auth.principal_name,
    )

    # 5. Record the deployment event.
    note = f'via {resolved.plugin_slug}'
    promote_result = await append_deployment_event(
        db,
        org_slug=org_slug,
        project_id=project_id,
        release_id=release_id,
        env_slug=body.to_environment,
        status='in_progress',
        note=note,
        external_run_id=str(run.run_id) if run.run_id else None,
        external_run_url=run.run_url,
        credential=ctx.credential_note,
    )

    LOGGER.info(
        'Promotion triggered: project=%s %s→%s tag=%s plugin=%s '
        'actor=%s run_id=%s',
        project_id,
        body.from_environment,
        body.to_environment,
        body.tag,
        resolved.plugin_slug,
        ctx.actor_user_id,
        run.run_id,
    )
    # H13: defer the operations_log ClickHouse insert until after the
    # response goes out (same rationale as the deploy path above).
    background.add_task(
        _record_deployment_audit,
        db=db,
        project_id=project_id,
        project_slug=ctx.project_slug,
        environment_slug=body.to_environment,
        recorded_by=auth.principal_name,
        action='promote',
        tag=body.tag,
        committish=promoted_committish,
        plugin_slug=resolved.plugin_slug,
        run_url=run.run_url,
        external_run_id=str(run.run_id) if run.run_id else None,
        release_url=release_url,
        from_environment=body.from_environment,
        ci_status=ci_status,
        ci_override=ci_status == 'fail',
        credential=ctx.credential_note,
    )
    return DeploymentTriggerResponse(
        run=run,
        plugin_id=resolved.integration_id,
        plugin_slug=resolved.plugin_slug,
        recorded=not isinstance(promote_result, str),
        release_url=release_url,
        tag=body.tag,
        warning='; '.join(warnings) if warnings else None,
    )


# The upsert below is one statement so concurrent writers (promote,
# webhook, resync) cannot interleave a check with an act -- that race is
# how duplicate Release nodes accumulated.  AGE has no unique constraint
# to fall back on, so the statement runs under ``release_lock_key``, the
# lock every Release create and tag write of the project takes.  The
# multi-node warning in ``_release_id_for`` surfaces duplicates written
# before that; the ``release-duplicate-merge`` maintenance operation
# removes them.
#
# AGE also has no ``ON CREATE SET``
# / ``ON MATCH SET``, so create-only properties go through ``coalesce``.
#
# Never overwrite existing data with nothing: an empty ``description``
# (no notes could be resolved) or an empty ``links`` (no release URL)
# preserves whatever the node already holds.  Without this guard a
# resync that can't fetch notes would wipe the "What's Changed" body a
# promote (or an earlier enriched create) had already written.
#
# ``created_by`` is refreshed only in one direction: a node still
# credited to a background worker takes the real author when one is
# known, but a person already recorded is never overwritten (including
# by a later worker-driven pass).
_RELEASE_UPSERT_SET: typing.Final[typing.LiteralString] = """
    SET r.id = COALESCE(r.id, {id}),
        r.committish = COALESCE(r.committish, {committish}),
        r.title = COALESCE(r.title, {title}),
        r.created_at = COALESCE(r.created_at, {now}),
        r.description = CASE WHEN {description} = ''
            THEN r.description ELSE {description} END,
        r.links = CASE WHEN {links} = '[]' THEN r.links ELSE {links} END,
        r.created_by = CASE WHEN {author} <> ''
                AND COALESCE(r.created_by, '') IN {synthetic}
            THEN {author} ELSE COALESCE(r.created_by, {created_by}) END,
        r.updated_at = {now}
    RETURN r.id AS rid
"""

# Identity is the tag: it names one shippable artifact, while the commit
# it points at moves (the release workflow bumps the version, then tags
# the bump commit).  Keying on the committish is what let the post-bump
# SHA miss the node Imbi had already created.
_RELEASE_UPSERT_BY_TAG: typing.Final[typing.LiteralString] = """
    MATCH (p:Project {{id: {project_id}}})
    MERGE (p)-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})
"""

# An untagged release has only its commit to be identified by.  The
# guard lives in the caller, not here: MERGE matches on a subset of a
# node's properties, so this pattern *would* match a tagged Release
# carrying the same committish (verified against a live AGE instance --
# it returns that node and leaves its tag intact rather than creating an
# untagged sibling).  The one caller that can reach this branch (resync)
# resolves an existing tag for the committish first, so it runs only
# when no tagged Release on the project claims that commit.  AGE cannot
# express "and no tag" in a MERGE pattern -- an untagged node has no
# ``tag`` property at all -- so the predicate cannot move in here.
_RELEASE_UPSERT_BY_COMMITTISH: typing.Final[typing.LiteralString] = """
    MATCH (p:Project {{id: {project_id}}})
    MERGE (p)-[:HAS_RELEASE]->(r:Release {{committish: {committish}}})
"""


async def _upsert_release_node(
    db: graph.Graph,
    *,
    project_id: str,
    tag: str | None,
    committish: str,
    title: str,
    notes_markdown: str,
    release_url: str | None,
    created_by: str,
) -> str:
    """Create the ``Release`` node if missing, otherwise update notes.

    Identity is ``(project, tag)`` whenever a tag exists, with the
    committish a mutable attribute: re-promoting or re-observing the
    same tag refreshes the one node instead of spawning a sibling.  An
    untagged release falls back to ``(project, committish)``.  Returns
    the resulting ``Release.id``.

    The committish is normalized to the short, lowercase form here rather
    than trusted from the caller: it is what the untagged lookup matches
    on and what the release history displays, so one writer passing a
    full SHA yields a node nothing can match.
    """
    committish = versioning.short_committish(committish)
    now = datetime.datetime.now(datetime.UTC).isoformat()
    links_json = (
        json.dumps([{'type': 'github_release', 'url': release_url}])
        if release_url
        else json.dumps([])
    )
    new_id: str = nanoid.generate()
    query: typing.LiteralString = (
        _RELEASE_UPSERT_BY_TAG if tag else _RELEASE_UPSERT_BY_COMMITTISH
    ) + _RELEASE_UPSERT_SET
    params: dict[str, typing.Any] = {
        'project_id': project_id,
        'committish': committish,
        'tag': tag,
        'id': new_id,
        'title': title,
        'description': notes_markdown,
        'links': links_json,
        'created_by': created_by,
        'author': (
            '' if principals.is_process_principal(created_by) else created_by
        ),
        'synthetic': [*sorted(principals.PROCESS_PRINCIPALS), ''],
        'now': now,
    }
    # The same lock as ``releases.create_release``: the lookup and the
    # create in one statement are not atomic in AGE, which has no unique
    # constraint, so two writers could both create the node.
    rows = await db.locked(
        release_lock_key(project_id),
        lambda execute: execute(query, params, ['rid']),
    )
    if rows:
        rid = graph.parse_agtype(rows[0].get('rid'))
        # ``COALESCE(r.id, new_id)`` kept ``new_id``: this call created
        # the node.
        if rid == new_id:
            release_dispatch.schedule_release_created(
                db,
                project_id,
                plugin_base.TrackedRelease(
                    id=new_id,
                    tag=tag,
                    committish=committish,
                    created_by=created_by,
                ),
            )
        if rid:
            return str(rid)
    return new_id


# ---------------------------------------------------------------------------
# Dispatch-driven promote: completion path
#
# ``_handle_promote`` dispatches the project's Release workflow and returns.
# The functions below are what ``imbi.api.release_promote.service`` calls once
# that build reaches a terminal state -- they live here so every graph write
# and plugin call for the promote flow stays in one module, the same way
# ``deployment_sync.service`` defers to ``resync_for_project``.
#
# All of them run under the watcher's process principal, which has no per-user
# identity connection, so they resolve context with
# ``best_effort_identity=True`` and act with the Integration's own service
# credential.  The promoting user is carried separately, as ``requested_by``,
# and reaches the ``DeploymentEvent`` and the ``operations_log`` row -- a
# promote is something a person did, and losing that would leave the activity
# history crediting a worker.
# ---------------------------------------------------------------------------


def _watcher_auth() -> permissions.AuthContext:
    """The synthetic principal the promote watcher acts under."""
    return principals.system_auth(
        principals.RELEASE_PROMOTE, 'Imbi Release Promote'
    )


async def watcher_capability(
    db: graph.Graph, org_slug: str, project_id: str
) -> tuple[DeploymentCapability, PluginContext, dict[str, str]]:
    """The deployment capability of a project, for work that Imbi does
    with no caller."""
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, _watcher_auth(), best_effort_identity=True
    )
    return _handler(resolved), ctx, _resolve_credentials(ctx, credentials)


def _contains(
    db: graph.Graph, org_slug: str, project_id: str
) -> stage_approvals.Contains:
    """Ask the remote, as Imbi, if a commit has another. It resolves the
    capability only when a gate asks."""
    found: list[tuple[DeploymentCapability, PluginContext, dict[str, str]]]
    found = []

    async def contains(head: str, commit: str) -> bool:
        if not found:
            found.append(await watcher_capability(db, org_slug, project_id))
        handler, ctx, credentials = found[0]
        result = await call_with_timeout(
            handler.compare(ctx, credentials, base=commit, head=head)
        )
        return result.behind == 0

    return contains


async def _project_delivery(
    db: graph.Graph, project_id: str
) -> common_models.Delivery:
    """Resolve how *project_id* is delivered: deploy, release, or neither.

    The project's own ``delivery_mode`` wins; ``project-type`` (and a
    node written before the property existed) defers to the types.  A
    project can carry more than one ``ProjectType``, so this aggregates
    rather than reading one: ``deployable`` XOR ``releasable`` holds per
    type, not per project.  A project with no type at all, or one that
    does not exist, answers neither -- there is nothing to ship.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
    OPTIONAL MATCH (p)-[:TYPE]->(pt:ProjectType)
    RETURN p.delivery_mode AS mode,
           collect(COALESCE(pt.deployable, false)) AS flags,
           collect(COALESCE(pt.releasable, false)) AS releasable
    """
    rows = await db.execute(
        query, {'project_id': project_id}, ['mode', 'flags', 'releasable']
    )
    if not rows:
        return common_models.Delivery(deployable=False, releasable=False)
    row = rows[0]

    def _any(column: str) -> bool:
        flags = typing.cast(
            'list[object]', graph.parse_agtype(row.get(column)) or []
        )
        return any(bool(flag) for flag in flags)

    mode = graph.parse_agtype(row.get('mode'))
    return common_models.resolve_delivery(
        mode if isinstance(mode, str) else None,
        deployable=_any('flags'),
        releasable=_any('releasable'),
    )


async def _project_is_deployable(db: graph.Graph, project_id: str) -> bool:
    """True when the project resolves to ``deployable``."""
    return (await _project_delivery(db, project_id)).deployable


async def _require_delivery_enabled(db: graph.Graph, project_id: str) -> None:
    """Refuse to ship a project whose ``delivery_mode`` is ``disabled``.

    Raises a 409: the project exists and the caller may act on it, but
    its releases are governed outside Imbi, so deploying, promoting,
    cutting a release, drafting notes, or resyncing it is off.
    """
    if await _delivery_mode_is_disabled(db, project_id):
        raise fastapi.HTTPException(
            status_code=409,
            detail=(
                'Release and deployment processing is disabled for this '
                'project (delivery_mode is "disabled").'
            ),
        )


async def _delivery_mode_is_disabled(db: graph.Graph, project_id: str) -> bool:
    """True when the project node's ``delivery_mode`` is ``disabled``."""
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
    RETURN p.delivery_mode AS mode
    """
    rows = await db.execute(query, {'project_id': project_id}, ['mode'])
    if not rows:
        return False
    mode = graph.parse_agtype(rows[0].get('mode'))
    return isinstance(mode, str) and mode == 'disabled'


async def poll_artifact_run(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    run_id: str,
) -> plugin_base.ArtifactRun:
    """Report the current state of a dispatched release build.

    Wraps ``get_artifact_run_status``, which resolves a *workflow run*
    id.  Deliberately not :func:`get_deployment_run` -- that one resolves
    a GitHub *Deployment* id through a different endpoint, and handing it
    a workflow run id would 404.
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        _watcher_auth(),
        source=None,
        best_effort_identity=True,
    )
    handler = _handler(resolved)
    return await call_with_timeout(
        handler.get_artifact_run_status(
            ctx, _resolve_credentials(ctx, credentials), run_id=run_id
        )
    )


async def poll_promote_rollout(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    run_id: str,
) -> DeploymentRun:
    """Report the current state of a promote's rollout.

    The counterpart to :func:`poll_artifact_run` for the second half of a
    dispatch-driven promote: once the build is green and
    :func:`complete_promote_build` has created the Deployment, this is
    what tells the watcher whether the rollout actually shipped.

    Resolves a *Deployment* id, so it goes through
    ``get_deployment_status`` -- the same split
    :func:`poll_artifact_run` documents, in the other direction.
    Distinct from :func:`get_deployment_run` because that one runs under
    the caller's identity and raises ``HTTPException``; the watcher has
    no per-user identity, so it resolves the Integration's own service
    credential instead.
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        _watcher_auth(),
        source=None,
        best_effort_identity=True,
    )
    handler = _handler(resolved)
    return await call_with_timeout(
        handler.get_deployment_status(
            ctx, _resolve_credentials(ctx, credentials), run_id=run_id
        )
    )


#: Per-tag answer :func:`resolve_remote_tags` gives when it could not
#: return a sha: ``'absent'`` means the remote positively answered that
#: no such ref exists; ``'error'`` means the question could not be
#: answered (a transient failure must never read as absence).
TagLookup = typing.Literal['absent', 'error']


async def resolve_remote_tags(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tags: collections.abc.Sequence[str],
    probe: bool = False,
) -> dict[str, str | TagLookup] | None:
    """Resolve each tag to the full sha it points at on the remote.

    For the phase-3 maintenance operations: the duplicate-release merge
    asks which node's committish agrees with the remote, and the
    orphan-release check asks whether a tag exists there at all.

    Returns ``None`` when the project's integration cannot answer at
    all -- no deployment capability bound, no usable credentials, or a
    plugin that does not implement ``resolve_committish``.  Otherwise
    the mapping answers per tag: the full sha, ``'absent'`` when the
    remote positively reports the ref does not exist (HTTP 404/422), or
    ``'error'`` when the lookup failed for any other reason.

    With *probe* set, ``HEAD`` is resolved first and any failure
    returns ``None``: a repository that cannot answer for its own HEAD
    (deleted, renamed, credentials revoked) would report every tag as
    404, and a caller deleting releases on ``'absent'`` must not read
    unreachability as absence.

    ``PluginRateLimited`` propagates so the maintenance worker can
    requeue the project rather than record a wrong answer.
    """

    def _lookup_failure(exc: httpx.HTTPStatusError) -> TagLookup:
        # 404 is the remote saying "no such ref"; GitHub answers 422 for
        # a ref it cannot even parse.  Everything else (403, 5xx) is the
        # remote failing to answer, not answering "no".
        if exc.response.status_code in (404, 422):
            return 'absent'
        return 'error'

    try:
        resolved, ctx, credentials = await _resolve_and_context(
            db,
            org_slug,
            project_id,
            _watcher_auth(),
            source=None,
            best_effort_identity=True,
        )
    except fastapi.HTTPException:
        return None
    handler = _handler(resolved)
    creds = _resolve_credentials(ctx, credentials)
    if probe:
        try:
            await call_with_timeout(
                handler.resolve_committish(ctx, creds, committish='HEAD')
            )
        except NotImplementedError:
            return None
        except plugin_errors.PluginRateLimited:
            raise
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'project %s cannot resolve its own HEAD; refusing to '
                'answer tag lookups that could read as absence',
                project_id,
                exc_info=True,
            )
            return None
    out: dict[str, str | TagLookup] = {}
    for tag in tags:
        try:
            commit = await call_with_timeout(
                handler.resolve_committish(ctx, creds, committish=tag)
            )
        except NotImplementedError:
            return None
        except plugin_errors.PluginRateLimited:
            raise
        except httpx.HTTPStatusError as exc:
            out[tag] = _lookup_failure(exc)
        except Exception:  # noqa: BLE001
            LOGGER.warning(
                'resolve_committish failed for tag %s on project %s',
                tag,
                project_id,
                exc_info=True,
            )
            out[tag] = 'error'
        else:
            out[tag] = commit.sha
    return out


async def resolve_deployment_capability(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    caller: permissions.AuthContext | None = None,
) -> tuple[DeploymentCapability, PluginContext, dict[str, str]]:
    """Resolve the project's deployment plugin for a headless caller.

    ``caller`` is the principal of a request that acts with the
    Integration's own credential: an autonomous one needs
    ``integration:act-as-service``, as on the other deployment routes.

    The drift ingester's counterpart to what :func:`poll_promote_rollout`
    does inline: resolve the capability under a synthetic principal with
    best-effort identity, and hand back the instantiated handler, its
    context, and the credentials to call it with.  Raises the same
    ``HTTPException`` as capability resolution (404 when nothing provides
    the capability, 400 when the bound plugin cannot answer).
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        _watcher_auth(),
        source=None,
        best_effort_identity=True,
        caller=caller,
    )
    return _handler(resolved), ctx, _resolve_credentials(ctx, credentials)


async def resolve_drift_blocker(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    requested_by: str,
) -> None:
    """Resolve the ``drift`` blocker that a CI note filed on ``tag``.

    A CI drift verdict says whether a commit changes something that
    needs a release.  ``True`` on the commit a release tag points at
    thus describes what the release ships, not a reason to hold it, so
    a note never blocks a release.  Earlier versions filed a blocker
    under :data:`DRIFT_BLOCKER_REF` for each ``True`` verdict.  This
    resolves one that is still open when a verdict for the release's
    commit is applied.  A ``drift`` blocker that a person adds has no
    ``external_ref`` and is left alone.
    """
    open_drift = await _list_blockers(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        status='open',
        external_ref=DRIFT_BLOCKER_REF,
    )
    for blocker in open_drift:
        await _resolve_open_blockers(
            db,
            org_slug=org_slug,
            project_id=project_id,
            tag=tag,
            resolved_by=requested_by,
            blocker_id=blocker.id,
            note='CI drift notes no longer block releases',
        )


async def fail_promote_build(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    reason: str,
    requested_by: str = '',
    owner: str | None = None,
) -> bool:
    """File a ``build-failure`` blocker after the release build failed.

    Scoped to the tag (see :func:`_create_blocker`): the build failed for
    this version, and the ordinary fix is to promote a bumped version off
    the same commit, which a commit-wide blocker would refuse.

    With *owner*, block only while that promote owns the ``Release`` of
    the tag (#1393).  Returns ``False`` when nothing was blocked: no
    ``Release`` of the tag, or another owner.
    """
    blocked = await _create_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_type='build-failure',
        description=reason[:500],
        created_by=requested_by or principals.RELEASE_PROMOTE,
        external_ref=BUILD_FAILURE_REF,
        scope='tag',
        owner=owner,
    )
    if blocked is None:
        # The promote creates the node before dispatching, so this means
        # someone deleted it mid-build, or a newer promote owns it.
        # Nothing to block; the warning is the whole remedy.
        LOGGER.warning(
            'release-promote did not block tag %s on project %s: no '
            'Release node found for this promote',
            tag,
            project_id,
        )
        return False
    LOGGER.info(
        'release-promote blocked tag %s on project %s: %s',
        tag,
        project_id,
        reason,
    )
    return True


async def _release_committish(
    db: graph.Graph, *, release_id: str
) -> str | None:
    """The commit a ``Release`` node currently records, or ``None``.

    What the post-build heal has to compare the tag against: the node's
    value, not the promote's.  A re-promote of a tag whose first build
    failed inherits the node that promote created -- the upsert never
    overwrites a committish -- so the node can still carry the earlier
    commit while the promote itself names the one the tag now points at.
    """
    query: typing.LiteralString = """
    MATCH (r:Release {{id: {release_id}}})
    RETURN r.committish AS committish
    """
    rows = await db.execute(query, {'release_id': release_id}, ['committish'])
    if not rows:
        return None
    value = graph.parse_agtype(rows[0].get('committish'))
    if value is None:
        return None
    return versioning.short_committish(str(value))


async def _set_release_committish(
    db: graph.Graph,
    *,
    release_id: str,
    committish: str,
) -> None:
    """Point a ``Release`` at the commit its tag actually resolves to.

    The committish is an attribute, not the identity -- the tag is --
    so healing it here is what makes the deployment webhook's later
    lookup (which carries the post-bump SHA) find this node instead of
    creating a duplicate.

    The commit being healed away is kept as ``promoted_committish`` (set
    once, on the first heal): it is the commit the testing deployments
    ran, and the resync that observes them arrives carrying it long
    after the heal.  Without it those observations match no tagged
    release.
    """
    query: typing.LiteralString = """
    MATCH (r:Release {{id: {release_id}}})
    SET r.promoted_committish = COALESCE(
            r.promoted_committish, r.committish),
        r.committish = {committish},
        r.updated_at = {now}
    """
    await db.execute(
        query,
        {
            'release_id': release_id,
            'committish': committish,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        [],
    )


async def _set_release_committish_if_unchanged(
    db: graph.Graph,
    *,
    release_id: str,
    committish: str,
    expected_committish: str | None,
) -> None:
    """Heal a ``Release`` only while its committish is what was read.

    The commit-sync reconcile reads every node once and then writes
    each heal, and a promote completing in between moves the node to
    its new tag commit before ClickHouse has seen the new tag.  A heal
    made from that stale read would put the superseded commit back
    until the next sync, so the write lands only when the stored value
    still equals the one the decision was made from.  A node with no
    committish matches ``None``.  The ``promoted_committish`` handling
    is :func:`_set_release_committish`'s.
    """
    query: typing.LiteralString = """
    MATCH (r:Release {{id: {release_id}}})
    WHERE COALESCE(r.committish, '') = {expected_committish}
    SET r.promoted_committish = COALESCE(
            r.promoted_committish, r.committish),
        r.committish = {committish},
        r.updated_at = {now}
    """
    await db.execute(
        query,
        {
            'release_id': release_id,
            'committish': committish,
            'expected_committish': expected_committish or '',
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        [],
    )


async def _set_release_artifact_run(
    db: graph.Graph,
    *,
    project_id: str,
    release_id: str,
    run_id: str,
    run_url: str | None,
) -> None:
    """Record which workflow run built a release.

    Kept off :func:`_upsert_release_node` on purpose: that function is
    also the resync's writer, and resync observes deployments rather than
    builds, so it has no run id to contribute and should not have to pass
    a placeholder.
    """
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    SET r.workflow_run_id = {run_id},
        r.workflow_run_url = {run_url},
        r.updated_at = {now}
    RETURN r.id AS rid
    """
    await db.execute(
        query,
        {
            'project_id': project_id,
            'release_id': release_id,
            'run_id': run_id,
            'run_url': run_url,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        ['rid'],
    )


async def _set_release_ci_override(
    db: graph.Graph,
    *,
    project_id: str,
    release_id: str,
    ci_status: plugin_base.CheckStatus,
    overridden_by: str,
) -> None:
    """Record the CI status a release was cut against.

    ``ci_status == 'fail'`` is exactly the case an operator had to
    acknowledge to get here -- :func:`_assert_ci_not_failing` refuses it
    otherwise -- so the actor and timestamp are stamped on that and only
    that.  The status itself is recorded either way, because "shipped
    green" and "shipped without CI ever having run" are different facts
    and a blank property could not tell them apart.

    Written here, at promote time, rather than only folded into the
    ``operations_log`` row: on the dispatch path that row is written by the
    watcher *after* a green build, so an override whose release build then
    failed would otherwise leave no trace of the decision anywhere.

    Kept off :func:`_upsert_release_node` for the same reason
    :func:`_set_release_artifact_run` is -- that function is also the
    resync's writer, and resync observes deployments, not CI.
    """
    overridden = ci_status == 'fail'
    now = datetime.datetime.now(datetime.UTC).isoformat()
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    SET r.ci_status_at_promote = {ci_status},
        r.updated_at = {now}
    RETURN r.id AS rid
    """
    await db.execute(
        query,
        {
            'project_id': project_id,
            'release_id': release_id,
            'ci_status': ci_status,
            'now': now,
        },
        ['rid'],
    )
    if not overridden:
        return
    # Only ever written, never blanked.  ``_upsert_release_node`` keys on
    # ``(project, committish, tag)``, so re-promoting one tag lands on the
    # same node and runs this a second time -- and a CI re-run that turns
    # the commit green makes that the expected sequence.  Clearing the
    # actor on that pass would erase the acknowledgement someone actually
    # made, dropping the override badge from release history and making
    # :func:`_release_ci_override` report a clean promote for a release
    # that shipped over a failing build.
    override_query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    SET r.ci_override_by = {overridden_by},
        r.ci_override_at = {overridden_at}
    RETURN r.id AS rid
    """
    await db.execute(
        override_query,
        {
            'project_id': project_id,
            'release_id': release_id,
            'overridden_by': overridden_by,
            'overridden_at': now,
        },
        ['rid'],
    )


async def _release_ci_override(
    db: graph.Graph,
    *,
    project_id: str,
    release_id: str,
) -> tuple[str, bool]:
    """Read back ``(ci_status_at_promote, was_overridden)`` for a release.

    Lets the dispatch path's audit row carry the promote-time CI decision
    without threading it through the serialized ``WatchJob`` -- the
    ``Release`` node stamped by :func:`_set_release_ci_override` stays the
    single source of truth, and a node written by an older build (no such
    properties) reads as ``('unknown', False)``.
    """
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(r:Release {{id: {release_id}}})
    RETURN r.ci_status_at_promote AS ci_status,
           r.ci_override_by AS overridden_by
    """
    try:
        rows = await db.execute(
            query,
            {'project_id': project_id, 'release_id': release_id},
            ['ci_status', 'overridden_by'],
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug(
            'CI override read failed for release %s', release_id, exc_info=True
        )
        return 'unknown', False
    if not rows:
        return 'unknown', False
    status = graph.parse_agtype(rows[0].get('ci_status'))
    overridden_by = graph.parse_agtype(rows[0].get('overridden_by'))
    return str(status) if status else 'unknown', bool(overridden_by)


async def _sync_promoted_tag(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    valkey_client: typing.Any,
) -> None:
    """Feed the tag the release build created to ClickHouse.

    ENG-100 F6: an API-created tag fires no ``push`` event, so
    ``github#sync_tags`` never runs and the tag is missing from the
    ``tags`` table -- and therefore from release history and the Releases
    tab -- until something asks for it.

    Records that one tag directly, because the caller knows which tag
    appeared: three remote calls, where the queued backfill re-peels every
    tag the repo already carries.  Falls back to that backfill when the
    bounded path can't run (no commit-sync capability, or one that syncs
    only full history) -- and, either way, degrades quietly: a tag that
    lands late delays the Releases tab, it does not fail the promote.
    """
    written = await _best_effort(
        commit_sync_service.run_tag_sync(db, org_slug, project_id, tag),
        f'sync tag {tag} for project {project_id}',
    )
    if written is not None:
        LOGGER.info(
            'release-promote recorded %d tag row(s) for project %s tag %s',
            written,
            project_id,
            tag,
        )
        return
    if not await commit_sync_queue.enqueue_commit_sync(
        valkey_client, org_slug, project_id, principals.RELEASE_PROMOTE
    ):
        LOGGER.info(
            'release-promote could not enqueue a tag resync for project %s; '
            'tag %s stays absent from ClickHouse until the next sync',
            project_id,
            tag,
        )


async def _in_flight_deployment(
    db: graph.Graph,
    *,
    project_id: str,
    release_id: str,
    env_slug: str,
    requested_at: str = '',
) -> DeploymentRun | None:
    """Return the deployment this promote already started, if any.

    Only a deployment carrying a run id counts: without one there is
    nothing for the watcher to poll, so reusing it would strand the
    promote rather than resume it.

    With *requested_at* (when this promote dispatched its build), a
    deployment created after it is this promote's, in any status.  A
    webhook can set it to ``success`` before a reclaimed job gets here,
    and a status filter then dispatched the same tag again (SYN-2).
    Without it (a job queued before the field), terminal deployments
    are ignored -- a redeploy of the same release into the same
    environment is a real request, not a duplicate.

    Without *requested_at*, scoped to deployments a promote created
    (``origin``): an in-flight direct deploy of the same release is
    somebody else's rollout, and adopting it would skip the promote's
    own dispatch and audit row.  With it, a ``gateway`` origin counts
    too: the webhook can create the node before the watcher records the
    run (#1390).  A direct deploy Imbi recorded (``api``) is never
    adopted, so the watcher's close-out does not overwrite its
    ``performed_by``.  One made outside Imbi reaches the graph only by
    webhook, with no ``performed_by``, and can still be adopted.
    """
    scope: typing.LiteralString = (
        'd.created_at >= {requested_at}'
        " AND d.origin IN ['promote', 'promote-watcher', 'gateway']"
        if requested_at
        else "d.status IN ['pending', 'in_progress'] AND d.origin = 'promote'"
    )
    query: typing.LiteralString = (
        """
    MATCH (:Project {{id: {project_id}}})
          -[:HAS_RELEASE]->(:Release {{id: {release_id}}})
          -[:HAS_DEPLOYMENT]->(d:Deployment)
          -[:TARGETS]->(:Environment {{slug: {env_slug}}})
    WHERE """
        + scope
        + """
          AND d.external_run_id IS NOT NULL
    RETURN d.external_run_id AS run_id,
           d.external_run_url AS run_url,
           d.status AS status
    ORDER BY d.created_at DESC
    LIMIT 1
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'release_id': release_id,
            'env_slug': env_slug,
            'requested_at': requested_at,
        },
        ['run_id', 'run_url', 'status'],
    )
    if not rows:
        return None
    run_id = graph.parse_agtype(rows[0].get('run_id'))
    if not run_id:
        return None
    run_url = graph.parse_agtype(rows[0].get('run_url'))
    status = graph.parse_agtype(rows[0].get('status'))
    return DeploymentRun(
        run_id=str(run_id),
        run_url=str(run_url) if run_url else None,
        status='in_progress' if status == 'in_progress' else 'queued',
    )


async def complete_promote_build(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    release_id: str,
    tag: str,
    committish: str,
    approved_sha: str = '',
    to_environment: str,
    from_environment: str = '',
    requested_by: str = '',
    run_id: str = '',
    run_url: str | None = None,
    deploy: bool = True,
    valkey_client: typing.Any = None,
    requested_at: str = '',
) -> DeploymentRun | None:
    """Finish a promote whose release build succeeded.

    The build created the annotated tag and the remote Release, so this
    reconciles Imbi with what now exists and then ships it:

    1. Resolve what the tag actually points at, and warn on disagreement.
    2. Refresh the ``Release`` node with the remote release link and the
       run that built it.
    3. Record the new tag in ClickHouse -- an API-created tag fires no
       ``push`` event, so ``github#sync_tags`` never runs and the tag is
       missing from the ``tags`` table (and therefore from release-history
       and the Releases tab) until something asks for it.
    4. For a deployable project, create the Deployment and record the
       event.  A releasable-only project stops after step 3: there is
       nothing to deploy into.

    Returns the Deployment it created so the caller can watch the
    rollout, or ``None`` for a releasable-only project.  Creating the
    Deployment is *not* the end of the promote -- the rollout it starts
    is what the user is waiting on -- so this deliberately hands the run
    back rather than reporting success on its own behalf.
    """
    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        _watcher_auth(),
        source=None,
        environment=to_environment or None,
        best_effort_identity=True,
    )
    handler = _handler(resolved)
    creds = _resolve_credentials(ctx, credentials)
    # The commit the request-time gate approved; ``committish`` becomes
    # the tagged commit below.  A job queued before ``approved_sha``
    # existed carries only the short sha.
    approved = approved_sha or committish

    tagged = await _best_effort(
        handler.resolve_committish(ctx, creds, committish=tag),
        f'resolve tag {tag} for project {project_id}',
    )
    if tagged is not None:
        actual = versioning.short_committish(tagged.sha)
        # Compare against what the node holds, not what this promote
        # asked for.  A tag whose first build failed and was then
        # re-promoted from another commit keeps the first promote's
        # node (the upsert never overwrites a committish), so the stale
        # value is on the node while the promote's own committish
        # already agrees with the tag.  Comparing to the promote left
        # that node pointing at the commit that never shipped.
        recorded = await _release_committish(db, release_id=release_id)
        if recorded is None:
            recorded = versioning.short_committish(committish)
        if actual != recorded:
            # Imbi created the Release node keyed on the commit it asked
            # to tag, but the release workflow bumps the version and tags
            # the bump commit, so the tag routinely points somewhere
            # else.  Adopt what the tag actually resolves to: the tag is
            # the node's identity, edges hang off the node rather than
            # off ``committish``, and every later correlation (the
            # gateway's deployment_status lookup above all) arrives
            # carrying the post-bump SHA.
            LOGGER.info(
                'release-promote: tag %s on project %s points at %s, not '
                'the recorded commit %s; updating the Release committish',
                tag,
                project_id,
                actual,
                recorded,
            )
            await _set_release_committish(
                db, release_id=release_id, committish=actual
            )
        # What the tag points at is what ships, whether or not the node
        # needed healing: a node already healed by a reclaimed job or by
        # the commit-sync reconcile agrees with the tag while this
        # promote's own committish may not, and the deployment audit
        # below must name the commit the tag deployed.
        committish = actual

    remote = await _get_release(handler, ctx, creds, tag)
    release_url = remote.html_url if remote else None
    if release_url:
        await _upsert_release_node(
            db,
            project_id=project_id,
            tag=tag,
            committish=committish,
            title=tag,
            # Empty preserves the notes the promote already wrote; this
            # call exists to attach the remote release link.
            notes_markdown='',
            release_url=release_url,
            created_by=principals.RELEASE_PROMOTE,
        )
    if run_id:
        await _set_release_artifact_run(
            db,
            project_id=project_id,
            release_id=release_id,
            run_id=run_id,
            run_url=run_url,
        )
    await persist_link_writeback(db, ctx)

    await _sync_promoted_tag(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        valkey_client=valkey_client,
    )

    if not deploy:
        # The build can have tagged a commit with more changes. The tag
        # exists now, but Imbi does not finish or announce the release.
        await stage_approvals.assert_approved(
            db,
            project_id,
            None,
            [tagged.sha if tagged is not None else tag],
            new_tag=tag,
            built=True,
            contains=_contains(db, org_slug, project_id),
            release_id=release_id,
        )
        LOGGER.info(
            'release-promote finished build-only release %s for project %s',
            tag,
            project_id,
        )
        await _announce_release(
            db,
            org_slug=org_slug,
            project_id=project_id,
            project_slug=ctx.project_slug,
            tag=tag,
            committish=committish,
            release_url=release_url,
            performed_by=requested_by or None,
        )
        return None

    in_flight = await _in_flight_deployment(
        db,
        project_id=project_id,
        release_id=release_id,
        env_slug=to_environment,
        requested_at=requested_at,
    )
    if in_flight is not None:
        # A reclaimed promote job re-runs this function from the top.
        # Dispatching again would create a second GitHub Deployment,
        # orphan the first, and leave it in the stuck backlog -- the
        # hazard ``release_promote.queue`` documents.  Watch what the
        # earlier delivery already started instead.
        LOGGER.info(
            'release-promote reusing in-flight deployment %s for project '
            '%s tag %s instead of dispatching a second one',
            in_flight.run_id,
            project_id,
            tag,
        )
        return in_flight

    tagged_sha = tagged.sha if tagged is not None else None

    def compare(
        base: str, head: str
    ) -> collections.abc.Awaitable[plugin_base.CompareResult | None]:
        return _best_effort(
            handler.compare(ctx, creds, base=base, head=head),
            f'compare {base}...{head} for project {project_id}',
        )

    # A period may have started since the request-time gate, so gate
    # again, on what the tag ships.
    await release_periods.assert_promote_can_ship(
        db,
        org_slug,
        project_id,
        to_environment,
        approved=approved,
        tag=tag,
        tagged_sha=tagged_sha,
        compare=compare,
    )
    # The build can have tagged a commit with more changes.
    checked = await stage_approvals.assert_approved(
        db,
        project_id,
        to_environment,
        [tagged_sha or tag],
        new_tag=tag,
        built=True,
        contains=_contains(db, org_slug, project_id),
        release_id=release_id,
    )
    await deploy_approvals.assert_build_can_ship(
        db,
        org_slug,
        project_id,
        to_environment,
        approved=approved,
        tagged_sha=tagged_sha,
        compare=compare,
    )

    # Look up before the dispatch: a failed lookup must stop the promote
    # before a deployment starts, not orphan a run with no audit row.
    organization_id = await lookup_project_organization_id(db, project_id)
    inputs: dict[str, str] | None = None
    if ctx.environment_config:
        inputs = {
            key: value if isinstance(value, str) else json.dumps(value)
            for key, value in ctx.environment_config.items()
        }
    await _assert_ref_unmoved(
        handler,
        ctx,
        creds,
        tag,
        tagged.sha if tagged is not None else checked,
    )
    run = await call_with_timeout(
        handler.trigger_deployment(ctx, creds, ref_or_sha=tag, inputs=inputs)
    )
    LOGGER.info(
        'release-promote deployment triggered: project=%s env=%s tag=%s '
        'plugin=%s run_id=%s',
        project_id,
        to_environment,
        tag,
        resolved.plugin_slug,
        run.run_id,
    )
    # The deployment is dispatched and will run whatever happens next, so
    # recording it is best-effort from here on.  Raising would abandon the
    # promote before the audit row below is written and before the watcher
    # closes the deployment -- the two writes that attribute it to
    # ``requested_by`` -- leaving the webhook's anonymous event as the only
    # record and "Deployed by" blank.  The watcher's close re-creates the
    # node on the same ``external_run_id`` if this write is lost.
    try:
        appended = await append_deployment_event(
            db,
            org_slug=org_slug,
            project_id=project_id,
            release_id=release_id,
            env_slug=to_environment,
            status='in_progress',
            note=f'via {resolved.plugin_slug}',
            external_run_id=str(run.run_id) if run.run_id else None,
            external_run_url=run.run_url,
            # The person who pressed promote, not the worker that got here.
            performed_by=requested_by or None,
            credential=ctx.credential_note,
            # Stamps ``origin`` on the node, which is what lets a reclaimed
            # job recognize its own in-flight deployment.
            source='promote',
        )
    except Exception:
        LOGGER.exception(
            'release-promote could not record the dispatched deployment '
            'for project %s release %s',
            project_id,
            release_id,
        )
        appended = None
    if isinstance(appended, str):
        LOGGER.warning(
            'release-promote could not record the deployment event for '
            'project %s release %s: %s',
            project_id,
            release_id,
            appended,
        )
    # The CI decision was made (and stamped on the Release node) back when
    # the operator pressed promote, minutes ago; read it back rather than
    # re-asking the plugin, whose answer may have changed since.
    ci_status, ci_override = await _release_ci_override(
        db, project_id=project_id, release_id=release_id
    )
    await _record_deployment_audit(
        db=db,
        project_id=project_id,
        organization_id=organization_id,
        project_slug=ctx.project_slug,
        environment_slug=to_environment,
        recorded_by=requested_by or principals.RELEASE_PROMOTE,
        action='promote',
        tag=tag,
        committish=committish,
        plugin_slug=resolved.plugin_slug,
        run_url=run.run_url,
        external_run_id=str(run.run_id) if run.run_id else None,
        release_url=release_url,
        from_environment=from_environment or None,
        ci_status=ci_status,
        ci_override=ci_override,
        credential=ctx.credential_note,
    )
    return run


# ---------------------------------------------------------------------------
# Release-notes drafting
# ---------------------------------------------------------------------------

_PROMPT_COMMIT_CAP = 150
_PROMPT_BODY_CAP = 2000
_PROMPT_DEPENDENCY_CAP = 200
_SEMVER_RE = re.compile(r'^v?(\d+)\.(\d+)\.(\d+)(?:[-+].*)?$')


_IMBI_TICKET_LINKS = '@@IMBI_TICKET_LINKS@@'

#: Longer than a range usually waits for its release. A changed range has
#: another key, so this only removes drafts that nobody reads any more.
_DRAFT_TTL_SECONDS = 30 * 24 * 60 * 60
#: The drafts that Claude is writing now, by key.
_DRAFTS_IN_FLIGHT: dict[
    str, asyncio.Task[llm.CompletionResult[DraftReleaseNotes]]
] = {}


@functools.cache
def _release_notes_template() -> str:
    return (
        importlib.resources.files('imbi.api.prompts')
        .joinpath('release_notes_system.md')
        .read_text(encoding='utf-8')
    )


def _release_notes_system(org_slug: str) -> str:
    """The release notes system prompt, with the rule for linking Imbi
    ticket keys (``T-12``) to the ticket in this organization. Without
    ``IMBI_UI_URL`` there is nothing to link to, so the keys stay plain
    text."""
    example = workflow_tickets.url(org_slug, 'T-12')
    if example:
        rule = (
            f'Emit each as a link to the ticket in Imbi: '
            f'[T-12]({example}), with T-12 replaced by the key in both '
            f'places.'
        )
    else:
        rule = 'Emit each as plain text like `T-12`, with no link.'
    return _release_notes_template().replace(_IMBI_TICKET_LINKS, rule)


def _tag_timestamp(
    row: dict[str, typing.Any],
) -> datetime.datetime | None:
    """When a ``tags`` row was published, as an aware UTC timestamp.

    Falls back to ``recorded_at`` for rows synced without a tag date.
    ClickHouse returns these columns naive, so ``as_utc`` tags the offset
    on before Pydantic serializes them.
    """
    return clickhouse.as_utc_or_none(
        row.get('tagged_at') or row.get('recorded_at')
    )


def _bump_semver(last_tag: str | None, bump: SemverBump) -> str:
    """Bump a semver-shaped tag, keeping its ``v``-or-bare prefix.

    Falls back to ``v0.1.0`` when missing or not semver-shaped.  Below
    1.0.0 a breaking change bumps the minor, as semantic versioning
    says, so ``major`` on a ``0.x.y`` tag gives ``0.(x+1).0``: going to
    1.0.0 is a deliberate choice, never a suggestion.
    """
    raw = last_tag or 'v0.0.0'
    match = _SEMVER_RE.match(raw)
    if not match:
        return 'v0.1.0'
    prefix = 'v' if raw.startswith('v') else ''
    major, minor, patch = (int(part) for part in match.groups())
    if bump == 'major' and major > 0:
        return f'{prefix}{major + 1}.0.0'
    if bump in ('major', 'minor'):
        return f'{prefix}{major}.{minor + 1}.0'
    return f'{prefix}{major}.{minor}.{patch + 1}'


def _suggest_version(
    last_tag: str | None,
    bump: SemverBump,
    patterns: collections.abc.Sequence[str],
    schemes: collections.abc.Sequence[str] = (),
    *,
    today: datetime.date | None = None,
) -> str:
    """The next tag to suggest, honouring the configured tag formats.

    Candidates are tried in order and the first one satisfying
    ``patterns`` wins: the next tag of each configured calver ``scheme``
    that ``last_tag`` matches, the next calendar version when
    ``last_tag`` is calver-shaped, its semver bump when it is
    semver-shaped (unless every pattern comes from a scheme), then the
    first-release defaults (``v0.1.0``, the first tag of each scheme,
    ``0.1.0``, then today's date).  With
    no policy configured the first candidate stands, which keeps the
    historical ``v0.1.0`` answer for an untagged project.  ``today`` is
    the requester's local date (see :mod:`._local_time`); UTC if absent.
    """
    today = today or datetime.datetime.now(datetime.UTC).date()
    # A configured scheme knows its own counters, so it goes first: a tag
    # such as ``26.4.1`` is valid semver too, and a semver bump would miss
    # the reset when the month changes.
    candidates: list[str] = [
        versioning.next_scheme_tag(scheme, last_tag, today, bump)
        for scheme in schemes
        if last_tag
        and versioning.matches_tag_formats(
            last_tag, [versioning.calver_scheme_pattern(scheme)]
        )
    ]
    # Calver first: an unpadded date (``2026.9.17``) is also valid semver,
    # and a project tagging by date wants the next date, not ``.18``.
    # Advance the date only when the policy accepts the last tag. A date
    # such as ``2026.10.12`` is valid semver, so without this check a
    # semver-only policy would accept the next date on some days only.
    if (
        last_tag
        and versioning.is_calver_tag(last_tag)
        and (
            not patterns or versioning.matches_tag_formats(last_tag, patterns)
        )
    ):
        # The padded date too, before the semver bump: ``2026.10.31`` reads
        # as unpadded, and a padding policy must get ``2026.11.01``, not
        # the semver bump ``2026.10.32``.
        candidates.extend(
            [
                versioning.next_calver_tag(last_tag, today),
                versioning.next_calver_tag(last_tag, today, pad=True),
            ]
        )
    # When every pattern comes from a scheme, a semver bump of a tag the
    # schemes do not match (``v1.2.3`` -> ``1.2.4``) can satisfy an
    # unpadded ``YY.MINOR.MICRO`` pattern; the first tag of the current
    # period is the right answer there.
    scheme_only = _scheme_only(patterns, schemes)
    if last_tag and versioning.is_semver_tag(last_tag) and not scheme_only:
        bumped = _bump_semver(last_tag, bump)
        # The other prefix too, before the first-release defaults: a
        # policy for bare tags after a ``v`` tag must not fall to 0.1.0.
        candidates.extend([bumped, bumped.removeprefix('v'), f'v{bumped}'])
    candidates.extend(
        [
            'v0.1.0',
            # Before ``0.1.0``: that is also a valid ``YY.MINOR.MICRO`` tag.
            *(
                versioning.next_scheme_tag(scheme, None, today)
                for scheme in schemes
            ),
            '0.1.0',
            versioning.next_calver_tag(None, today),
            # Zero-padded date, for a policy that requires padding.
            today.strftime('%Y.%m.%d'),
        ]
    )
    for candidate in candidates:
        if versioning.matches_tag_formats(candidate, patterns):
            return candidate
    # A policy none of the known schemes satisfy (custom formats only):
    # suggest nothing rather than a tag the form would have to reject.
    return '' if patterns else candidates[0]


def _scheme_only(
    patterns: collections.abc.Sequence[str],
    schemes: collections.abc.Sequence[str],
) -> bool:
    """Whether every pattern of the tag policy comes from a calver scheme."""
    scheme_patterns = {
        versioning.calver_scheme_pattern(scheme) for scheme in schemes
    }
    return bool(patterns) and all(
        pattern in scheme_patterns for pattern in patterns
    )


def _version_allowed(
    version: str,
    patterns: collections.abc.Sequence[str],
) -> bool:
    """Whether a drafted version may be suggested as-is.

    With a policy configured this is the policy; without one, a semver
    or calver-shaped tag passes and anything else is re-derived.
    """
    if patterns:
        return versioning.matches_tag_formats(version, patterns)
    return versioning.is_semver_tag(version) or versioning.is_calver_tag(
        version
    )


def _version_matches_bump(
    last_tag: str | None,
    version: str,
    bump: SemverBump,
    schemes: collections.abc.Sequence[str] = (),
    patterns: collections.abc.Sequence[str] = (),
    *,
    today: datetime.date | None = None,
) -> bool:
    """Whether ``version`` is ``last_tag`` bumped by ``bump``.

    When ``last_tag`` matches a configured calver scheme, ``version``
    must be that scheme's next tag: ``26.04.3`` is a valid semver bump
    of ``26.04.2``, but in October the scheme wants ``26.10.0``.
    When every pattern comes from a scheme and ``last_tag`` is absent
    or matches no scheme, ``version`` must be the first tag of the
    current period of a scheme.
    Otherwise only a semver previous tag is checked: a calendar version's bump
    does not change the date, and with no previous tag there is nothing
    to bump from.  Only a semver draft version is checked too: a version
    a custom tag policy accepts (``REL-42``) is the policy's business.
    The ``v`` prefix is not compared: the tag policy decides it, and
    ``_version_allowed`` checks that.
    """
    today = today or datetime.datetime.now(datetime.UTC).date()
    expected = {
        versioning.next_scheme_tag(scheme, last_tag, today, bump)
        for scheme in schemes
        if last_tag
        and versioning.matches_tag_formats(
            last_tag, [versioning.calver_scheme_pattern(scheme)]
        )
    }
    if not expected and _scheme_only(patterns, schemes):
        expected = {
            versioning.next_scheme_tag(scheme, None, today)
            for scheme in schemes
        }
    if expected:
        return version in expected
    if (
        not last_tag
        or versioning.is_calver_tag(last_tag)
        or not versioning.is_semver_tag(last_tag)
        or versioning.is_calver_tag(version)
        or not versioning.is_semver_tag(version)
    ):
        return True
    return version.removeprefix('v') == _bump_semver(
        last_tag, bump
    ).removeprefix('v')


def _is_pre_one(tag: str | None) -> bool:
    """Whether ``tag`` is a semver ``0.x.y`` tag."""
    match = _SEMVER_RE.match(tag or '')
    return match is not None and int(match.group(1)) == 0


def _classify_bump(
    commits: list[Commit], last_tag: str | None = None
) -> SemverBump:
    """Crude heuristic used as the fallback when Claude isn't available.

    Below 1.0.0 a breaking change is a ``minor`` bump, as the
    release-notes prompt and semantic versioning say.
    """
    breaking = ('breaking', '!:', 'breaking change')
    features = ('feat:', 'feature:')
    for commit in commits:
        msg = commit.message.lower()
        if any(token in msg for token in breaking):
            return 'minor' if _is_pre_one(last_tag) else 'major'
    for commit in commits:
        msg = commit.message.lower()
        if any(msg.startswith(token) for token in features):
            return 'minor'
    return 'patch'


def _fallback_notes(commits: list[Commit]) -> str:
    """Group commits by conventional-commit prefix as the fallback body."""
    if not commits:
        return '_No commits between the chosen base and head._'
    buckets: dict[str, list[str]] = {}
    for commit in commits:
        # Subject only: a body pasted into a bullet breaks the markdown.
        subject = commit.message.split('\n', 1)[0].strip()
        prefix = subject.split(':', 1)[0].lower().strip()
        if not prefix or len(prefix) > 16:
            prefix = 'other'
        buckets.setdefault(prefix, []).append(
            f'- {subject} ({commit.short_sha})'
        )
    lines: list[str] = []
    for prefix in sorted(buckets):
        lines.append(f'### {prefix}')
        lines.extend(buckets[prefix])
        lines.append('')
    return '\n'.join(lines).rstrip()


_BODY_TRUNCATION_MARKER = '\n… (truncated)'


def _truncate_commit_body(body: str) -> str:
    """Cap one commit body so a long one can't crowd out the rest.

    The marker counts against the cap, so the result never exceeds
    ``_PROMPT_BODY_CAP``.
    """
    if len(body) <= _PROMPT_BODY_CAP:
        return body
    keep = _PROMPT_BODY_CAP - len(_BODY_TRUNCATION_MARKER)
    return body[:keep].rstrip() + _BODY_TRUNCATION_MARKER


def _component_changes(
    base_rows: collections.abc.Sequence[dict[str, typing.Any]],
    head_rows: collections.abc.Sequence[dict[str, typing.Any]],
) -> list[str]:
    """The components that differ between two releases' SBOMs.

    One line per changed ``purl_name``: ``+`` added, ``-`` removed, ``~``
    versions or groups changed.  A component can ship more than one
    version in one release (``react-is@17`` and ``@18``), so versions
    compare as sets.  Each side carries its own release's groups (dev,
    test, ...) in brackets, so a move from ``dev`` to required shows.
    Required (ungrouped) changes come first, so the prompt cap drops
    grouped ones before them.

    The CycloneDX ``scope`` does not decide "required".  cdxgen sets
    ``optional`` on every package in a dependency group.  Only its
    ``--deep`` import scan sets ``required`` on a grouped package, and
    that scan also reads test files, so ``pytest`` becomes "required".
    """
    usage: tuple[dict[str, tuple[set[str], set[str]]], ...] = ({}, {})
    for index, rows in enumerate((base_rows, head_rows)):
        for row in rows:
            versions, groups = usage[index].setdefault(
                str(row['purl_name']), (set(), set())
            )
            versions.add(str(row['version']))
            groups.update(row.get('groups') or ())
    base, head = usage

    def side(entry: tuple[set[str], set[str]]) -> str:
        versions, groups = entry
        text = ', '.join(sorted(versions))
        return f'{text} [{", ".join(sorted(groups))}]' if groups else text

    changes: list[tuple[bool, str, str]] = []
    for name in base.keys() | head.keys():
        old, new = base.get(name), head.get(name)
        if old == new:
            continue
        if old is not None and new is not None:
            changes.append(
                (bool(new[1]), name, f'~ {name} {side(old)} → {side(new)}')
            )
        elif new is not None:
            changes.append((bool(new[1]), name, f'+ {name} {side(new)}'))
        elif old is not None:
            changes.append((bool(old[1]), name, f'- {name} {side(old)}'))
    return [line for _, _, line in sorted(changes)]


async def _dependency_changes(
    db: graph.Graph,
    project_id: str,
    last_tag: str | None,
    head_sha: str,
) -> list[str] | None:
    """The SBOM component changes from ``last_tag`` to ``head_sha``.

    The head commit has no tagged release yet, so its SBOM is the one a
    branch build posted against the untagged release for that commit
    (``ingest_sbom`` with a SHA-derived ``version_expression``).
    ``None`` when either side has no SBOM, which the prompt reports as
    unknown rather than as "no changes".  A failed lookup is also
    ``None``: the draft goes ahead without dependency data.
    """
    if not last_tag:
        return None
    try:
        base_id = await _release_id_for(
            db, project_id=project_id, committish='', tag=last_tag
        )
        head_id = await _release_id_for(
            db,
            project_id=project_id,
            committish=versioning.short_committish(head_sha),
            tag=None,
        )
        if not base_id or not head_id:
            return None
        base_rows, head_rows = await asyncio.gather(
            component_facts.release_components(base_id),
            component_facts.release_components(head_id),
        )
    except Exception:  # noqa: BLE001
        LOGGER.warning('SBOM dependency lookup failed', exc_info=True)
        return None
    if not base_rows or not head_rows:
        return None
    return _component_changes(base_rows, head_rows)


def _build_release_notes_prompt(
    project_name: str,
    last_tag: str | None,
    base_sha: str,
    head_sha: str,
    commits: list[Commit],
    tag_formats: collections.abc.Sequence[common_models.TagFormat] = (),
    suggested_version: str | None = None,
    dependency_changes: collections.abc.Sequence[str] | None = None,
    *,
    ticket_keys: collections.abc.Iterable[str] = (),
    today: datetime.date | None = None,
) -> str:
    today = today or datetime.datetime.now(datetime.UTC).date()
    capped = commits[:_PROMPT_COMMIT_CAP]
    omitted = len(commits) - len(capped)
    formats = (
        ', '.join(f'{fmt.label} ({fmt.pattern})' for fmt in tag_formats)
        or '(none configured; semantic versioning)'
    )
    body_lines = [
        f'Project: {project_name}',
        f'Previous tag: {last_tag or "(none)"}',
        f'Allowed tag formats: {formats}',
        f'Today: {today.isoformat()}',
        f'Suggested next version: {suggested_version or "(none)"}',
        f'Comparing: {base_sha or "(no prior release)"}..{head_sha}',
        f'Total commits: {len(commits)}'
        + (f' (+{omitted} earlier omitted)' if omitted else ''),
        '',
        'Commits (oldest → newest). Indented text under a commit is that '
        "commit's message body:",
    ]
    for commit in capped:
        author = commit.author or 'unknown'
        body_lines.append(f'- {commit.short_sha} {commit.message} — {author}')
        # A squashed PR carries what actually changed in its body, so the
        # subject alone reads as a chore far more often than it is one.
        if commit.body:
            body_lines.append(
                textwrap.indent(
                    _truncate_commit_body(commit.body), '    '
                ).rstrip()
            )
    if keys := sorted(ticket_keys, key=shipped.key_order):
        body_lines.extend(['', f'Imbi ticket keys: {", ".join(keys)}'])
    if dependency_changes is not None:
        body_lines.append('')
        if dependency_changes:
            shown = dependency_changes[:_PROMPT_DEPENDENCY_CAP]
            hidden = len(dependency_changes) - len(shown)
            body_lines.append(
                'Dependency changes (from SBOMs)'
                + (f' (+{hidden} more omitted)' if hidden else '')
                + ':'
            )
            body_lines.extend(shown)
        else:
            body_lines.append('Dependency changes (from SBOMs): none')
    body_lines.append('')
    body_lines.append('Return the JSON object described in the system prompt.')
    return '\n'.join(body_lines)


async def _commits_through(project_id: str, head_sha: str) -> list[Commit]:
    """Synced commits at and before ``head_sha``, oldest first.

    Empty when the commit is not in the synced history.  Feeds the
    release-notes draft for a first release, where there is no prior tag
    to ``compare`` against.
    """
    head_rows = await clickhouse.query(
        'SELECT authored_at FROM commits FINAL '
        'WHERE project_id = {project_id:String} '
        'AND startsWith(sha, {sha:String}) LIMIT 1',
        {'project_id': project_id, 'sha': head_sha.lower()},
    )
    if not head_rows:
        return []
    rows = await clickhouse.query(
        'SELECT sha, short_sha, message, author_name AS author '
        'FROM commits FINAL '
        'WHERE project_id = {project_id:String} '
        'AND authored_at <= {through:DateTime64(3)} '
        'ORDER BY authored_at DESC LIMIT {cap:UInt32}',
        {
            'project_id': project_id,
            'through': head_rows[0]['authored_at'],
            'cap': _PROMPT_COMMIT_CAP,
        },
    )
    return [
        Commit(
            sha=str(row['sha']),
            short_sha=str(row.get('short_sha') or str(row['sha'])[:7]),
            message=str(row.get('message') or ''),
            author=str(row['author']) if row.get('author') else None,
        )
        # The query reads newest-first to bound the range; the prompt
        # declares commits oldest to newest.
        for row in reversed(rows)
    ]


def _draft_key(
    project_id: str,
    model: str,
    system: str,
    prompt: str,
    today: datetime.date,
) -> str:
    """The Valkey key of the draft that these inputs give.

    The prompt holds every input of the draft (commits, tag formats,
    dependency changes), so a change to any of them gives another key.
    The date is left out, or each draft would expire at midnight; for a
    calendar version the suggested version in the prompt carries it.
    """
    undated = prompt.replace(f'Today: {today.isoformat()}\n', '', 1)
    raw = json.dumps([model, system, undated])
    digest = hashlib.sha256(raw.encode()).hexdigest()
    return f'imbi:release-notes-draft:{project_id}:{digest}'


async def _saved_draft(
    client: valkey.Valkey | None, key: str
) -> DraftReleaseNotes | None:
    """The saved draft, or ``None`` when there is none to use."""
    if client is None:
        return None
    try:
        raw = await client.get(key)
        return DraftReleaseNotes.model_validate_json(raw) if raw else None
    except Exception:  # noqa: BLE001
        LOGGER.debug('release-notes draft read failed', exc_info=True)
        return None


async def _save_draft(
    client: valkey.Valkey | None, key: str, draft: DraftReleaseNotes
) -> None:
    """Save a draft for the next caller. Best-effort; never raises."""
    if client is None:
        return
    try:
        await client.set(key, draft.model_dump_json(), ex=_DRAFT_TTL_SECONDS)
    except Exception:  # noqa: BLE001
        LOGGER.debug('release-notes draft write failed', exc_info=True)


async def _join_draft(
    key: str,
    draft: collections.abc.Callable[
        [],
        collections.abc.Coroutine[
            typing.Any, typing.Any, llm.CompletionResult[DraftReleaseNotes]
        ],
    ],
) -> llm.CompletionResult[DraftReleaseNotes]:
    """The result of the ``draft`` call in flight for ``key``, or of a
    new one. Everyone who waits gets the same result, degraded or not, so
    a slow failure delays each of them once."""
    task = _DRAFTS_IN_FLIGHT.get(key)
    if task is None:
        task = asyncio.create_task(draft())
        _DRAFTS_IN_FLIGHT[key] = task
        task.add_done_callback(lambda _: _DRAFTS_IN_FLIGHT.pop(key, None))
    # A request that goes away must not cancel the call for the others.
    return await asyncio.shield(task)


@project_deployments_router.get('/tag-formats')
async def get_tag_formats(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    inherited: bool = False,
) -> list[common_models.TagFormat]:
    """The tag formats a release or promote tag is validated against.

    The same cascade the write endpoints enforce (project, then project
    type, then organization; see :func:`_resolve_tag_formats`), so the
    UI can validate a tag before submitting it.  Empty means no policy.
    With ``inherited``, the project's own override is left out, which
    gives what the project falls back to without it.
    """
    return await _resolve_tag_formats(
        db, org_slug, project_id, include_project=not inherited
    )


@project_deployments_router.post('/draft-release-notes')
async def draft_release_notes(
    org_slug: str,
    project_id: str,
    body: DraftReleaseNotesRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
    anthropic: InjectAnthropicClient,
    valkey_client: OptionalValkeyClient,
    today: _local_time.LocalToday,
    source: str | None = None,
) -> DraftReleaseNotesResponse:
    """Draft release notes for a tag promotion.

    Calls the project's deployment plugin ``compare(base..head)`` to
    enumerate the commits being promoted, asks Claude for a structured
    ``{bump, version, reasoning, notes_markdown}`` payload, and returns
    it.  Falls back to a deterministic conventional-commit-prefix
    grouping with ``degraded=true`` when Claude is unavailable, the
    response can't be parsed, or schema validation fails.  A base or
    head the source host does not have is a 422 (see
    :func:`_compare_refs`).

    The draft is saved for everyone who can draft for the project. The
    same commits, tag formats and dependency changes return the saved
    draft without a call to Claude, until ``regenerate`` replaces it.  A
    degraded draft is not saved.
    """
    await _require_delivery_enabled(db, project_id)
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    if body.base_sha:
        compare_result = await _compare_refs(
            _handler(resolved),
            ctx,
            credentials,
            base=body.base_sha,
            head=body.head_sha,
        )
        commits = compare_result.commits
    else:
        # First release: nothing to diff against, so the range is the
        # synced history up to the chosen commit (as the drift view
        # reports it), rather than no draft at all.
        commits = await _commits_through(project_id, body.head_sha)
    tag_formats = await _resolve_tag_formats(db, org_slug, project_id)
    patterns = [fmt.pattern for fmt in tag_formats]
    schemes = [fmt.scheme for fmt in tag_formats if fmt.scheme]
    fallback_bump = _classify_bump(commits, body.last_tag)
    fallback = DraftReleaseNotes(
        bump=fallback_bump,
        version=_suggest_version(
            body.last_tag, fallback_bump, patterns, schemes, today=today
        ),
        reasoning=(
            'AI unavailable — bump and notes derived from '
            'conventional-commit prefixes.'
        ),
        notes_markdown=_fallback_notes(commits),
    )
    tickets: collections.abc.Collection[str] = shipped.ticket_keys(
        *(
            text
            for c in commits[:_PROMPT_COMMIT_CAP]
            for text in (c.message, c.body)
        )
    )
    if tickets:
        tickets = await shipped.only_tickets(db.pool, ctx.org_id, tickets)
    prompt = _build_release_notes_prompt(
        ctx.project_slug,
        body.last_tag,
        body.base_sha,
        body.head_sha,
        commits,
        tag_formats,
        fallback.version,
        await _dependency_changes(
            db, project_id, body.last_tag, body.head_sha
        ),
        ticket_keys=tickets,
        today=today,
    )
    system = _release_notes_system(org_slug)
    key = _draft_key(
        project_id, anthropic.default_model, system, prompt, today
    )

    async def draft() -> llm.CompletionResult[DraftReleaseNotes]:
        completion = await anthropic.complete_json(
            prompt,
            schema=DraftReleaseNotes,
            fallback=fallback,
            system=system,
            cache_system_prompt=True,
            subject=auth.principal_name,
        )
        if not completion.degraded:
            await _save_draft(valkey_client, key, completion.data)
        return completion

    saved = None if body.regenerate else await _saved_draft(valkey_client, key)
    completion = (
        llm.CompletionResult(data=saved)
        if saved
        else await _join_draft(key, draft)
    )
    notes = completion.data
    # Below 1.0.0 a breaking change is a minor bump; label it as one.
    if notes.bump == 'major' and _is_pre_one(body.last_tag):
        notes = notes.model_copy(update={'bump': 'minor'})
    # Re-derive the version when Claude's does not fit the tag policy, or
    # is not the previous tag advanced by Claude's own bump (under the
    # configured scheme, when the previous tag follows one).
    if not _version_allowed(
        notes.version, patterns
    ) or not _version_matches_bump(
        body.last_tag,
        notes.version,
        notes.bump,
        schemes,
        patterns,
        today=today,
    ):
        notes = notes.model_copy(
            update={
                'version': _suggest_version(
                    body.last_tag, notes.bump, patterns, schemes, today=today
                )
            }
        )
    # A body is what ships on the release, so an empty one is never useful:
    # fall back to the deterministic commit-prefix grouping. Reached when
    # every commit in the range reads as excludable to the model.
    if not notes.notes_markdown.strip() and commits:
        notes = notes.model_copy(
            update={'notes_markdown': _fallback_notes(commits)}
        )
    return DraftReleaseNotesResponse(
        bump=notes.bump,
        version=notes.version,
        reasoning=notes.reasoning,
        notes_markdown=notes.notes_markdown,
        degraded=completion.degraded,
        degraded_reason=completion.degraded_reason,
        commits_considered=len(commits),
    )


# ---------------------------------------------------------------------------
# Promotion options
# ---------------------------------------------------------------------------


_PROMOTION_OPTIONS_QUERY: typing.LiteralString = """
MATCH (p:Project {{id: {project_id}}})
      -[:OWNED_BY]->(:Team)
      -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
MATCH (p)-[:DEPLOYED_IN]->(e:Environment)
RETURN e{{.slug, .name, .sort_order, .can_promote,
          terminal: coalesce(e.terminal, false),
          allow_autonomous: coalesce(e.allow_autonomous, false)}} AS env
"""


@project_deployments_router.get('/promotion-options')
async def list_promotion_options(  # noqa: C901
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    source: str | None = None,
) -> list[PromotionOption]:
    """Enumerate the from→to promotion gaps the popover offers.

    For each promotion step (adjacent envs within one pipeline, per
    :mod:`imbi.common.environments`; never across a ``terminal`` env)
    where the from-env has a release deployed, returns the gap with
    the from-env's current version + SHA, the to-env's current
    version + SHA (when present), and the count of commits between
    them via ``plugin.compare()``.  Plugin failures are tolerated:
    the entry returns ``commits_pending=None``.  Gaps whose to-env
    has ``can_promote`` false or unset are omitted: the promote
    endpoint would reject them with a 400.
    """
    rows = await db.execute(
        _PROMOTION_OPTIONS_QUERY,
        {'project_id': project_id, 'org_slug': org_slug},
        ['env'],
    )
    if not rows:
        return []
    # Every environment the project deploys in, seeded with no release.
    by_slug: dict[str, dict[str, typing.Any]] = {}
    for row in rows:
        env = graph.parse_agtype(row['env'])
        if env:
            by_slug[env['slug']] = {'env': env, 'release': None}

    # Environments the project no longer deploys in stay out, as they
    # always have.  ``success`` only: a promote starts from the release
    # an environment actually has, and a queued or in-flight attempt is
    # not that yet.
    for entry in await deployment_nodes.latest_released_deployments_by_project(
        db, [project_id], policy='success'
    ):
        slug = str(entry.environment.get('slug') or '')
        if entry.release is not None and slug in by_slug:
            by_slug[slug]['release'] = entry.release

    # Promotion steps are within-pipeline adjacent pairs -- a pair is
    # never derived across a ``terminal`` environment (#285).
    step_pairs = environment_chains.promotion_pairs(
        by_slug.values(), environment=lambda item: item['env']
    )
    if not step_pairs:
        return []

    # Resolve plugin once so we can issue compare() calls.
    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)

    # Collect every promotion-step pair first so we can fan the
    # ``compare()`` calls out with ``asyncio.gather`` instead of
    # awaiting them serially — the popover blocks on this for the
    # length of the slowest plugin RTT times N envs.
    pairs: list[tuple[dict[str, typing.Any], dict[str, typing.Any]]] = []
    for from_item, to_item in step_pairs:
        if not from_item['release']:
            continue
        # ``_handle_promote`` 400s on a to-env with can_promote=false,
        # so offering that gap is a dead end.  Absent counts as false,
        # matching the model default and ``_load_env_flags``.
        if not to_item['env'].get('can_promote'):
            continue
        pairs.append((from_item, to_item))

    async def _compare_or_none(
        from_committish: str, to_committish: str
    ) -> int | None:
        if not (
            to_committish
            and from_committish
            and to_committish != from_committish
        ):
            return None
        try:
            cmp_result = await call_with_timeout(
                handler.compare(
                    ctx,
                    credentials,
                    base=to_committish,
                    head=from_committish,
                )
            )
        except Exception:  # noqa: BLE001
            LOGGER.debug(
                'compare failed for %s..%s', to_committish, from_committish
            )
            return None
        return cmp_result.ahead

    pair_committishes: list[tuple[str, str]] = []
    for from_item, to_item in pairs:
        from_committish = str(from_item['release'].get('committish') or '')
        to_committish = (
            str(to_item['release'].get('committish') or '')
            if to_item['release']
            else ''
        )
        pair_committishes.append((from_committish, to_committish))

    commits_pending_per_pair = await asyncio.gather(
        *(_compare_or_none(fc, tc) for fc, tc in pair_committishes)
    )

    options: list[PromotionOption] = []
    for (from_item, to_item), (from_committish, to_committish), pending in zip(
        pairs, pair_committishes, commits_pending_per_pair, strict=True
    ):
        from_release = from_item['release']
        to_release = to_item['release']
        from_tag = from_release.get('tag')
        from_display = str(from_tag) if from_tag else (from_committish or None)
        if to_release:
            to_tag = to_release.get('tag')
            to_display = str(to_tag) if to_tag else (to_committish or None)
        else:
            to_display = None
        options.append(
            PromotionOption(
                from_environment=from_item['env']['slug'],
                to_environment=to_item['env']['slug'],
                from_version=from_display,
                to_version=to_display,
                from_sha=from_committish or None,
                to_sha=to_committish or None,
                commits_pending=pending,
                to_allow_autonomous=bool(
                    to_item['env'].get('allow_autonomous')
                ),
            )
        )
    return options


# ---------------------------------------------------------------------------
# Releases tab (build-and-release-only projects)
#
# These endpoints back the project-detail "Releases" tab for projects with
# no environments.  Commit / tag history is read from the ClickHouse
# ``commits`` / ``tags`` tables (synced by the VCS plugin); release notes
# come from the graph ``Release`` nodes; and ``releases/cut`` cuts a tag +
# GitHub release with no deployment step.
# ---------------------------------------------------------------------------


def _recent_commit_from_row(row: dict[str, typing.Any]) -> RecentCommit:
    """Map a ClickHouse ``commits`` row onto a :class:`RecentCommit`."""
    sha = str(row['sha'])
    author = row.get('author')
    author_email = row.get('author_email')
    url = row.get('url')
    return RecentCommit(
        sha=sha,
        short_sha=str(row.get('short_sha') or sha[:7]),
        message=str(row.get('message') or ''),
        author=str(author) if author else None,
        author_email=str(author_email) if author_email else None,
        authored_at=clickhouse.as_utc(row['authored_at']),
        ci_status=str(row.get('ci_status') or 'unknown'),
        url=str(url) if url else None,
    )


def _tags_from_rows(
    rows: collections.abc.Iterable[dict[str, typing.Any]],
) -> dict[str, str]:
    """Name of the tag pointing directly at each sha, keyed lowercase.

    A sha several tags point at answers the highest-ordered release tag
    (same rule as :func:`~imbi.common.versioning.latest_release_tag`).
    Untagged shas -- the majority -- are simply absent.  Takes rows, not a
    project, so a caller that already read the project's tags does not
    read them twice.
    """
    by_sha: dict[str, list[dict[str, typing.Any]]] = {}
    for row in rows:
        by_sha.setdefault(str(row['sha']).lower(), []).append(row)
    return {
        sha: str(latest['name'])
        for sha, group in by_sha.items()
        if (latest := versioning.latest_release_tag(group)) is not None
    }


async def _tags_by_sha(
    project_id: str, shas: collections.abc.Iterable[str]
) -> dict[str, str]:
    """Direct tag names for a bounded set of shas, keyed lowercase.

    A ClickHouse failure logs and answers ``{}`` (no badges) rather than
    taking a plugin-sourced commit list down with it.
    """
    wanted = sorted({sha.lower() for sha in shas if sha})
    if not wanted:
        return {}
    try:
        rows = await clickhouse.query(
            # Constant SQL; the shas go as an external table.
            _PROJECT_TAGS_SQL  # noqa: S608
            + ' AND lower(sha) IN (SELECT id FROM shas)',
            {'project_id': project_id},
            tables={'shas': wanted},
        )
    except Exception:
        LOGGER.exception('could not read tags for project %s', project_id)
        return {}
    return _tags_from_rows(rows)


async def _annotate_commits(
    project_id: str,
    commits: collections.abc.Sequence[Commit | RecentCommit],
    *,
    tags: dict[str, str] | None = None,
) -> None:
    """Stamp drift verdicts and direct tags onto commit rows, in place.

    A commit with no recorded drift verdict keeps ``None``, which the UI
    fails closed on (rendered as drifted); one no tag points at keeps
    ``tag=None`` (no badge).  A caller that already holds the project's
    tags passes them in to save the lookup.
    """
    from imbi.api import drift

    if not commits:
        return
    shas = [c.sha for c in commits]
    if tags is None:
        verdicts, resolved_tags = await asyncio.gather(
            drift.verdicts_by_sha(project_id, shas),
            _tags_by_sha(project_id, shas),
        )
    else:
        verdicts = await drift.verdicts_by_sha(project_id, shas)
        resolved_tags = tags
    for commit in commits:
        key = commit.sha.lower()
        commit.drift_detected = verdicts.get(key)
        commit.tag = resolved_tags.get(key)


class _CommitFacts(typing.NamedTuple):
    """The synced-commit facts a release-history entry is built from."""

    ci_status: str
    author: str | None
    author_email: str | None
    authored_at: datetime.datetime | None = None


async def _commit_facts_by_sha(
    project_id: str, shas: list[str]
) -> dict[str, _CommitFacts]:
    """Map ``sha -> _CommitFacts`` for a bounded sha set, ``{}`` when empty.

    One query for both the CI state and the commit's author: the release
    history needs each per tagged commit, and ``FINAL`` is the expensive
    part.  Uses enumerated string params (the sha list is small and bounded
    by the caller) rather than an Array binding, keeping to the parameter
    features already exercised elsewhere in the codebase.
    """
    if not shas:
        return {}
    sha_params = {f'sha{i}': sha for i, sha in enumerate(shas)}
    placeholders = ', '.join(f'{{sha{i}:String}}' for i in range(len(shas)))
    # placeholders are generated indices; all values are bound params.
    sql = (
        f'SELECT sha, ci_status, author_name, {_AUTHOR_EMAIL_SQL} AS email, '  # noqa: S608
        'authored_at '
        'FROM commits FINAL '
        'WHERE project_id = {project_id:String} '
        f'AND sha IN ({placeholders})'
    )
    rows = await clickhouse.query(
        sql, {'project_id': project_id, **sha_params}
    )
    return {
        str(r['sha']): _CommitFacts(
            ci_status=str(r.get('ci_status') or 'unknown'),
            author=str(r['author_name']) if r.get('author_name') else None,
            author_email=str(r['email']) if r.get('email') else None,
            authored_at=clickhouse.as_utc_or_none(r.get('authored_at')),
        )
        for r in rows
    }


def _authored_by_sha(
    facts_by_sha: dict[str, _CommitFacts],
) -> dict[str, datetime.datetime]:
    """Lowercased ``sha -> authored_at`` map for release-tag ranking."""
    return {
        sha.lower(): facts.authored_at
        for sha, facts in facts_by_sha.items()
        if facts.authored_at is not None
    }


def _release_author(
    tagger: typing.Any,
    created_by: typing.Any,
    commit: _CommitFacts,
) -> tuple[str | None, str | None]:
    """Resolve ``(author, author_email)`` for a release-history entry.

    Preference order: the tag's own tagger, then whoever recorded the
    ``Release`` node, then the author of the tagged commit. A background
    worker's principal is skipped rather than shown -- ``created_by`` holds
    whatever wrote the node, so a release the deployment resync or a
    maintenance pass observed would otherwise read as "released by
    deployment-sync" instead of the person who cut it.
    """
    recorded = str(created_by) if created_by else ''
    if principals.is_process_principal(recorded):
        recorded = ''
    author = (str(tagger) if tagger else None) or recorded or commit.author
    return author or None, (
        (recorded if '@' in recorded else None) or commit.author_email
    )


def _release_url_from_links(raw: typing.Any) -> str | None:
    """Extract the ``github_release`` URL from a Release node's links."""
    if not raw:
        return None
    data = json.loads(raw) if isinstance(raw, str) else raw
    if not isinstance(data, list):
        return None
    for item in data:  # type: ignore[reportUnknownVariableType]
        if not isinstance(item, dict):
            continue
        kind = item.get('type')  # type: ignore[reportUnknownMemberType]
        if kind != 'github_release':
            continue
        url = item.get('url')  # type: ignore[reportUnknownMemberType]
        if isinstance(url, str) and url:
            return url
    return None


async def _release_nodes_by_tag(
    db: graph.Graph, org_slug: str, project_id: str
) -> dict[str, dict[str, typing.Any]]:
    """Map ``tag -> Release node`` for the project's tagged releases."""
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (p)-[:HAS_RELEASE]->(r:Release)
    WHERE r.tag IS NOT NULL
    RETURN r{{.*}} AS release
    """
    rows = await db.execute(
        query,
        {'project_id': project_id, 'org_slug': org_slug},
        ['release'],
    )
    out: dict[str, dict[str, typing.Any]] = {}
    for row in rows:
        node = typing.cast(
            'dict[str, typing.Any]', graph.parse_agtype(row['release'])
        )
        tag = node.get('tag')
        if tag:
            out[str(tag)] = node
    return out


@project_deployments_router.get('/recent-commits')
async def list_recent_commits(
    org_slug: str,
    project_id: str,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    limit: int = 25,
    ref: str | None = None,
) -> list[RecentCommit]:
    """Recent commits for the project, newest first, from ClickHouse.

    Ordered by push then author time across all synced refs; pass ``ref``
    to scope to one branch.  Capped at 200.
    """
    capped = max(1, min(limit, 200))
    sql = (
        # The interpolated fragment is a module constant; values are params.
        'SELECT sha, short_sha, message, author_name AS author, '  # noqa: S608
        f'{_AUTHOR_EMAIL_SQL} AS author_email, '
        'authored_at, ci_status, url FROM commits FINAL '
        'WHERE project_id = {project_id:String} '
        "AND ({ref:String} = '' OR ref = {ref:String}) "
        'ORDER BY pushed_at DESC, authored_at DESC LIMIT {limit:UInt32}'
    )
    rows = await clickhouse.query(
        sql,
        {'project_id': project_id, 'ref': ref or '', 'limit': capped},
    )
    commits = [_recent_commit_from_row(row) for row in rows]
    await _annotate_commits(project_id, commits)
    return commits


_DRIFT_COMMIT_CAP = 100


@project_deployments_router.get('/release-drift')
async def get_release_drift(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    today: _local_time.LocalToday,
) -> ReleaseDriftResponse:
    """Commits awaiting a release: the delta from the latest tag to HEAD.

    Computed from ClickHouse: find the latest tag, the HEAD commit, and
    the commits authored after the tag's commit.  With no prior tag the
    drift is the full (capped) history and the suggestion is ``v0.1.0``.
    """
    # Fetch all tags and pick the latest *release* by its commit's place
    # in the synced history (semver only breaks ties): a project that
    # switched versioning schemes (9.0.0 -> 2.32.7) must base off the tag
    # on the newest commit, and a late-synced or backported lower version
    # -- whose commit is old or unsynced -- still can't be treated as the
    # base, or the "commits since the last tag" delta below is computed
    # from the wrong tag.
    tag_rows = await clickhouse.query(
        _PROJECT_TAGS_SQL, {'project_id': project_id}
    )
    facts_by_sha = await _commit_facts_by_sha(
        project_id, [str(r['sha']) for r in tag_rows if r.get('sha')]
    )
    authored_by_sha = _authored_by_sha(facts_by_sha)
    latest = versioning.latest_release_tag(tag_rows, authored_by_sha)
    latest_tag = str(latest['name']) if latest else None
    latest_tag_sha = str(latest['sha']) if latest else None
    latest_tag_at = _tag_timestamp(latest) if latest else None
    tag_formats = await _resolve_tag_formats(db, org_slug, project_id)
    patterns = [fmt.pattern for fmt in tag_formats]
    schemes = [fmt.scheme for fmt in tag_formats if fmt.scheme]

    head_rows = await clickhouse.query(
        'SELECT sha FROM commits FINAL '
        'WHERE project_id = {project_id:String} '
        'ORDER BY pushed_at DESC, authored_at DESC LIMIT 1',
        {'project_id': project_id},
    )
    head_sha = str(head_rows[0]['sha']) if head_rows else None

    since: datetime.datetime | None = None
    if latest_tag_sha:
        since = authored_by_sha.get(latest_tag_sha.lower())
        if since is None:
            # Tags exist but none of their commits are synced -- we can't
            # bound the delta, so report no drift rather than dumping all
            # history.
            return ReleaseDriftResponse(
                latest_tag=latest_tag,
                latest_tag_sha=latest_tag_sha,
                latest_tag_at=latest_tag_at,
                head_sha=head_sha,
                commits_since_tag=0,
                commits=[],
                suggested_bump='patch',
                suggested_tag=_suggest_version(
                    latest_tag, 'patch', patterns, schemes, today=today
                ),
            )

    where = 'project_id = {project_id:String}'
    params: dict[str, typing.Any] = {'project_id': project_id}
    if since is not None:
        where += ' AND authored_at > {since:DateTime64(3)}'
        params['since'] = since

    commit_rows = await clickhouse.query(
        # WHERE is a fixed string; all values are bound params.
        'SELECT sha, short_sha, message, author_name AS author, '  # noqa: S608
        f'{_AUTHOR_EMAIL_SQL} AS author_email, '
        'authored_at, ci_status, url FROM commits FINAL '
        f'WHERE {where} '
        'ORDER BY authored_at DESC LIMIT {cap:UInt32}',
        {**params, 'cap': _DRIFT_COMMIT_CAP},
    )
    count_rows = await clickhouse.query(
        f'SELECT count() AS c FROM commits FINAL WHERE {where}',  # noqa: S608
        params,
    )
    commits_since_tag = int(count_rows[0]['c']) if count_rows else 0
    commits = [_recent_commit_from_row(row) for row in commit_rows]
    await _annotate_commits(
        project_id, commits, tags=_tags_from_rows(tag_rows)
    )

    classify_input = [
        Commit(sha=c.sha, short_sha=c.short_sha, message=c.message)
        for c in commits
    ]
    bump = _classify_bump(classify_input, latest_tag)
    return ReleaseDriftResponse(
        latest_tag=latest_tag,
        latest_tag_sha=latest_tag_sha,
        latest_tag_at=latest_tag_at,
        head_sha=head_sha,
        commits_since_tag=commits_since_tag,
        commits=commits,
        suggested_bump=bump,
        suggested_tag=_suggest_version(
            latest_tag, bump, patterns, schemes, today=today
        ),
    )


#: Project-node properties the GitHub webhook maintains for a project's
#: latest CI run.  Not code-defined: they are blueprint attributes, so the
#: names are a convention this reads opportunistically rather than a schema
#: it can rely on.  A project without them simply falls through.
_CI_ATTR_RESULT_KEYS = ('ci_build_result', 'ci_build_status')
#: Property naming the commit the CI attributes above describe.  Without
#: one the attributes cannot be attributed to a particular release -- a
#: green ``ci_build_result`` says the *latest* build passed, which says
#: nothing about the commit a six-month-old tag points at -- so the whole
#: attribute path is skipped rather than guessed at.
_CI_ATTR_SHA_KEYS = ('ci_build_sha', 'ci_build_commit', 'ci_build_committish')

#: Vocabularies seen in the wild for a CI result, mapped onto
#: :data:`plugin_base.CheckStatus`.  Anything unrecognized is skipped, not
#: guessed at -- an unmapped word answering ``'pass'`` would be worse than
#: no answer.
_CI_ATTR_RESULT_MAP: dict[str, plugin_base.CheckStatus] = {
    'cancelled': 'warn',
    'canceled': 'warn',
    'error': 'fail',
    'fail': 'fail',
    'failed': 'fail',
    'failure': 'fail',
    'neutral': 'warn',
    'pass': 'pass',
    'passed': 'pass',
    'skipped': 'warn',
    'stale': 'warn',
    'success': 'pass',
    'successful': 'pass',
    'timed_out': 'warn',
}

#: How many releases the live check-runs fallback will ask about.  One
#: request per release, on a page load rather than a background sync, so
#: this is bounded well below the history page size; older releases keep
#: the honest ``not_applicable`` label instead.
_CI_FALLBACK_LIMIT = 10

#: What a release's CI status reads as when nothing can answer for it.
#: Deliberately not ``'unknown'``: for a project with no environments,
#: ``'unknown'`` was the symptom (#211) -- it claimed a question had been
#: asked and come back empty, when in fact nothing had been asked.
_CI_NOT_APPLICABLE = 'not_applicable'


def _ci_status_from_attributes(
    props: dict[str, typing.Any], sha: str
) -> plugin_base.CheckStatus | None:
    """Read a release's CI status off the project's CI attributes.

    Returns ``None`` unless the attributes both name a commit and name
    *this* release's commit.  Prefix matching is deliberate: the webhook
    may record a short sha while the tag carries the full one, or the
    reverse.  Anything shorter than git's 7-character short-sha default,
    or not hexadecimal at all, is too ambiguous to prefix-match against
    and is skipped.
    """
    attr_sha = next(
        (str(props[k]) for k in _CI_ATTR_SHA_KEYS if props.get(k)), ''
    ).lower()
    if len(attr_sha) < 7 or not re.fullmatch(r'[0-9a-f]+', attr_sha):
        return None
    target = sha.lower()
    if not (target.startswith(attr_sha) or attr_sha.startswith(target)):
        return None
    result = next(
        (str(props[k]) for k in _CI_ATTR_RESULT_KEYS if props.get(k)), ''
    )
    return _CI_ATTR_RESULT_MAP.get(result.strip().lower())


async def _project_properties(
    db: graph.Graph, project_id: str
) -> dict[str, typing.Any]:
    """Every property on the ``Project`` vertex, blueprint ones included."""
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
    RETURN properties(p) AS props
    """
    rows = await db.execute(query, {'project_id': project_id}, ['props'])
    if not rows:
        return {}
    parsed = graph.parse_agtype(rows[0].get('props'))
    return typing.cast('dict[str, typing.Any]', parsed or {})


async def _fallback_ci_statuses(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    shas: list[str],
) -> dict[str, str]:
    """Answer CI status for releases the synced commits cannot (#211).

    The history's ``ci_status`` is hydrated from the ``commits`` table,
    which is filled by the deployment sync walking ``DEPLOYED_TO`` edges.
    A project with no environments has no such edges, so every release
    read ``'unknown'`` even with a green build sitting in GitHub.

    Two sources, in this order, then an honest label:

    1. The project's own CI attributes, when they name the release's
       commit.  First because the two known blind spots in the check-runs
       path -- a repo on the legacy combined-status API, and the 403
       "checks disabled" memoization -- both answer ``'unknown'``, which
       is exactly the symptom this exists to fix.
    2. A live check-runs roll-up, the same call the CI gate makes.
    3. ``not_applicable``.  Saying "unknown" here claims a question was
       asked and came back empty; nothing had been asked.
    """
    if not shas:
        return {}
    props = await _project_properties(db, project_id)
    out: dict[str, str] = {}
    for sha in shas:
        from_attrs = _ci_status_from_attributes(props, sha)
        if from_attrs is not None:
            out[sha] = from_attrs
    remaining = [sha for sha in shas if sha not in out][:_CI_FALLBACK_LIMIT]
    if not remaining:
        return out
    try:
        resolved, ctx, credentials = await _resolve_and_context(
            db, org_slug, project_id, auth
        )
    except Exception:  # noqa: BLE001
        LOGGER.debug(
            'release-history CI fallback: no deployment plugin for %s',
            project_id,
            exc_info=True,
        )
        return out
    handler = _handler(resolved)
    statuses = await asyncio.gather(
        *(
            _resolve_ci_status(handler, ctx, credentials, sha)
            for sha in remaining
        )
    )
    for sha, status in zip(remaining, statuses, strict=True):
        if status != 'unknown':
            out[sha] = status
    return out


async def _apply_ci_fallback(
    db: graph.Graph,
    org_slug: str,
    project_id: str,
    auth: permissions.AuthContext,
    entries: list[ReleaseHistoryEntry],
) -> None:
    """Rewrite ``'unknown'`` CI statuses in place, newest release first."""
    unknown = [e for e in entries if e.ci_status == 'unknown']
    if not unknown:
        return
    resolved = await _fallback_ci_statuses(
        db, org_slug, project_id, auth, [e.sha for e in unknown]
    )
    for entry in unknown:
        entry.ci_status = resolved.get(entry.sha, _CI_NOT_APPLICABLE)


def _node_timestamp(value: typing.Any) -> datetime.datetime | None:
    """An ISO timestamp off a graph node as an aware datetime, or ``None``."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=datetime.UTC)


def _release_history_entry(
    *,
    tag: str,
    sha: str,
    node: dict[str, typing.Any],
    open_blockers: list[ReleaseBlocker],
    published_at: datetime.datetime | None,
    author: str | None,
    author_email: str | None,
    ci_status: str,
    tag_url: str | None,
    tag_synced: bool = True,
) -> ReleaseHistoryEntry:
    """Build one history entry from its tag facts and ``Release`` node."""
    newest = open_blockers[0] if open_blockers else None
    return ReleaseHistoryEntry(
        tag=tag,
        sha=sha,
        short_sha=sha[:7],
        published_at=published_at,
        author=author,
        author_email=author_email,
        ci_status=ci_status,
        title=node.get('title'),
        notes_markdown=node.get('description'),
        release_url=_release_url_from_links(node.get('links')),
        tag_url=tag_url,
        package_url=None,
        tag_synced=tag_synced,
        blocked=bool(open_blockers),
        blocked_reason=newest.description if newest else None,
        blocked_by=newest.created_by if newest else None,
        blocked_at=newest.created_at if newest else None,
        blockers=open_blockers,
        ci_override_by=node.get('ci_override_by') or None,
        ci_override_at=node.get('ci_override_at') or None,
        drift_detected=node.get('drift_detected'),
    )


def _unsynced_release_entry(
    tag: str,
    node: dict[str, typing.Any],
    open_blockers: list[ReleaseBlocker],
) -> ReleaseHistoryEntry:
    """A history entry for a ``Release`` node with no synced tag row.

    A promote creates the node before dispatching the build, so one
    exists for a release still being cut and for one whose build failed
    before the tag was pushed.  The ``build-failure`` blocker the
    promote files hangs off that node and the history is where it gets
    resolved, so the node has to be listed even though ClickHouse has
    nothing to say about it.  The node's committish stands in for the
    tag's sha and its ``created_at`` for the publish time; CI status is
    left for the fallback chain.  A tag deleted upstream after the fact
    is not this case: the tag sync records no deletions, so its ``tags``
    row -- and with it the synced entry -- outlives the tag.
    """
    sha = versioning.short_committish(str(node.get('committish') or ''))
    author, author_email = _release_author(
        None,
        node.get('created_by'),
        _CommitFacts(ci_status='unknown', author=None, author_email=None),
    )
    return _release_history_entry(
        tag=tag,
        sha=sha,
        node=node,
        open_blockers=open_blockers,
        published_at=_node_timestamp(node.get('created_at')),
        author=author,
        author_email=author_email,
        ci_status='unknown',
        tag_url=None,
        tag_synced=False,
    )


@project_deployments_router.get('/release-history')
async def get_release_history(
    org_slug: str,
    project_id: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    limit: int = 20,
) -> list[ReleaseHistoryEntry]:
    """Release history: ClickHouse tags joined to their ``Release`` nodes.

    ``project_id`` is the id of the project, not its slug. To find the
    id from a slug, list projects with ``filter=slug:eq:<slug>`` and
    ``include_archived=true``, so that archived projects also match.

    A ``Release`` node whose tag ClickHouse has not synced is listed too,
    flagged ``tag_synced=False`` -- see :func:`_unsynced_release_entry`
    for why it cannot be left out.  Entries are newest tag first.

    ``ci_status`` comes from the synced ``commits`` table, which the
    deployment sync fills by walking ``DEPLOYED_TO`` edges.  A project
    with no environments has none, so every release read ``'unknown'``
    even with a green build in GitHub (#211); those projects get the
    fallback chain in :func:`_fallback_ci_statuses` instead.
    """
    capped = max(1, min(limit, 100))
    # Fetch all tags (not a timestamp-limited window) so the sort below
    # ranks the full candidate set: a late-synced tag must still be able
    # to reach the head of the list, consistent with the drift base
    # selection.
    tag_rows = await clickhouse.query(
        'SELECT name, sha, tagged_at, tagger_name, url, recorded_at '
        'FROM tags FINAL WHERE project_id = {project_id:String}',
        {'project_id': project_id},
    )
    nodes = await _release_nodes_by_tag(db, org_slug, project_id)
    blockers = await _open_blockers_by_tag(db, org_slug, project_id)
    shas = [str(r['sha']) for r in tag_rows if r.get('sha')]
    facts_by_sha = await _commit_facts_by_sha(project_id, shas)
    unknown = _CommitFacts(ci_status='unknown', author=None, author_email=None)
    entries: list[ReleaseHistoryEntry] = []
    for row in tag_rows:
        name = str(row['name'])
        sha = str(row['sha'])
        node = nodes.get(name) or {}
        facts = facts_by_sha.get(sha, unknown)
        author, author_email = _release_author(
            row.get('tagger_name'), node.get('created_by'), facts
        )
        entries.append(
            _release_history_entry(
                tag=name,
                sha=sha,
                node=node,
                open_blockers=blockers.get(name, []),
                published_at=_tag_timestamp(row),
                author=author,
                author_email=author_email,
                ci_status=facts.ci_status,
                tag_url=str(row['url']) if row.get('url') else None,
            )
        )
    synced = {str(row['name']) for row in tag_rows}
    entries.extend(
        _unsynced_release_entry(name, node, blockers.get(name, []))
        for name, node in nodes.items()
        if name not in synced
    )
    # Newest tag first, then the tag itself (numerically when it parses as
    # a release version).  An unsynced release sorts by its node's
    # ``created_at``, so one in flight or failed today is at the top and
    # an old orphaned node is at the bottom.  An entry with no time is
    # last.
    undated = datetime.datetime.min.replace(tzinfo=datetime.UTC)
    entries.sort(
        key=lambda e: (
            e.published_at or undated,
            versioning.release_version_key(e.tag) or (),
            e.tag,
        ),
        reverse=True,
    )
    # The cap keeps the newest synced release: ``ReleasesTab`` shows it
    # as the current release, and ``capped`` or more unsynced entries
    # ranked ahead of it would otherwise push it out of the response.
    newest_synced = next(
        (i for i, e in enumerate(entries) if e.tag_synced), None
    )
    if newest_synced is not None and newest_synced >= capped:
        entries = [*entries[: capped - 1], entries[newest_synced]]
    else:
        entries = entries[:capped]
    # A deployable project's synced releases keep what the sync recorded:
    # an ``'unknown'`` there really is unknown -- the sync asked and got
    # nothing -- and paying for a live check-runs call per release on
    # every page load would not change that.  An unsynced release has no
    # commit row for the sync to have filled, so the fallback is its only
    # source, deployable or not.
    if await _project_is_deployable(db, project_id):
        unanswered = [e for e in entries if not e.tag_synced]
    else:
        unanswered = entries
    await _apply_ci_fallback(db, org_slug, project_id, auth, unanswered)
    return entries


@project_deployments_router.post('/releases/cut', status_code=201)
async def cut_release(
    org_slug: str,
    project_id: str,
    body: ReleaseCutRequest,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    valkey_client: OptionalValkeyClient,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
    source: str | None = None,
) -> ReleaseCutResponse:
    """Cut a git tag + GitHub release at ``committish`` -- no deployment.

    The build-and-release-only (library / image) flow: validate the
    tag against the configured formats and the committish, cut the tag +
    release via the deployment plugin (reusing the promote machinery
    minus the deploy step), upsert the matching ``Release`` node, and
    record an audit row.
    """
    await _require_delivery_enabled(db, project_id)
    tag_formats = await _resolve_tag_formats(db, org_slug, project_id)
    patterns = [fmt.pattern for fmt in tag_formats]
    if not versioning.matches_tag_formats(body.tag, patterns):
        allowed = ', '.join(fmt.label for fmt in tag_formats)
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Release tag {body.tag!r} does not match any configured '
                f'tag format ({allowed}).'
            ),
        )
    if not versioning.is_commitish(body.committish):
        raise fastapi.HTTPException(
            status_code=400,
            detail=(
                f'Release committish {body.committish!r} is not a git SHA '
                '(7-40 hex chars).'
            ),
        )

    # Before anything is resolved or dispatched: a release of this tag may
    # already be building, and nothing in the graph says so yet.
    await _assert_no_release_in_flight(
        db, project_id, tag=body.tag, action='release'
    )
    approved = await stage_approvals.assert_approved(
        db,
        project_id,
        None,
        [body.committish],
        new_tag=body.tag,
        contains=_contains(db, org_slug, project_id),
    )

    resolved, ctx, credentials = await _resolve_and_context(
        db, org_slug, project_id, auth, source=source
    )
    handler = _handler(resolved)

    # Same gate as the promote path, and for the same reason: a library
    # release off a red commit is still a red artifact, and nothing
    # irreversible has happened yet.
    ci_status = await _assert_ci_not_failing(
        handler,
        ctx,
        credentials,
        auth,
        committish=body.committish,
        acknowledged=body.acknowledge_ci_failure,
        action='release',
    )

    # With a Release workflow configured, the build owns the tag and the
    # remote Release, exactly as on the promote path -- the only
    # difference is that nothing is deployed afterwards.  See
    # ``_handle_promote`` for why the option gates this.
    if str(resolved.capability_options.get('artifact_workflow') or '').strip():
        built = await _dispatch_release_build(
            db,
            org_slug,
            project_id,
            auth,
            resolved=resolved,
            ctx=ctx,
            credentials=credentials,
            handler=handler,
            valkey_client=valkey_client,
            tag=body.tag,
            committish=versioning.short_committish(body.committish),
            title=body.release_name or body.tag,
            notes_markdown=body.release_notes_markdown,
            deploy=False,
            ci_status=ci_status,
        )
        return ReleaseCutResponse(
            tag=body.tag,
            release_url=None,
            committish=versioning.short_committish(body.committish),
            recorded=True,
            phase='building',
            artifact_run_id=built.artifact.run_id,
            artifact_run_url=built.artifact.run_url,
            watched=built.watched,
            warning=built.warning,
        )

    warnings: list[str] = []
    cut, release_info = await _cut_tag_and_release(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        from_committish=body.committish,
        tag=body.tag,
        release_name=body.release_name,
        release_notes_markdown=body.release_notes_markdown,
        prerelease=body.prerelease,
        warnings=warnings,
        project_id=project_id,
        approved=approved,
        log_context='release-cut',
    )
    release_url = (release_info.html_url if release_info else None) or (
        release_info.url if release_info else None
    )
    committish = body.committish[:7].lower()
    # Announce only a tag this cut made, so the announced commit is the
    # one the tag points to. When create_tag failed, a remote release
    # makes its tag at the default branch head, not at ``committish``.
    # A tag that already existed was announced when it was made (or was
    # cut outside Imbi), so a second cut of it starts no runs. That is
    # why this comes before the bookkeeping below that can fail: a retry
    # finds the tag and cannot announce it.
    if cut == 'created':
        await _announce_release(
            db,
            org_slug=org_slug,
            project_id=project_id,
            project_slug=ctx.project_slug,
            tag=body.tag,
            committish=committish,
            release_url=release_url,
            performed_by=auth.principal_name,
        )

    await persist_link_writeback(db, ctx)

    release_id = await _upsert_release_node(
        db,
        project_id=project_id,
        tag=body.tag,
        committish=committish,
        title=body.release_name or body.tag,
        notes_markdown=body.release_notes_markdown,
        release_url=release_url,
        created_by=auth.principal_name,
    )
    await _set_release_ci_override(
        db,
        project_id=project_id,
        release_id=release_id,
        ci_status=ci_status,
        overridden_by=auth.principal_name,
    )

    LOGGER.info(
        'Release cut: project=%s tag=%s committish=%s plugin=%s actor=%s',
        project_id,
        body.tag,
        committish,
        resolved.plugin_slug,
        ctx.actor_user_id,
    )
    background.add_task(
        _record_deployment_audit,
        db=db,
        project_id=project_id,
        project_slug=ctx.project_slug,
        environment_slug='',
        recorded_by=auth.principal_name,
        action='release',
        tag=body.tag,
        committish=committish,
        plugin_slug=resolved.plugin_slug,
        run_url=None,
        release_url=release_url,
        ci_status=ci_status,
        ci_override=ci_status == 'fail',
        credential=ctx.credential_note,
    )
    return ReleaseCutResponse(
        tag=body.tag,
        release_url=release_url,
        committish=committish,
        recorded=True,
        warning='; '.join(warnings) if warnings else None,
    )


async def _release_for_tag(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
) -> dict[str, typing.Any] | None:
    """Return the ``Release`` node for ``tag``, or ``None``.

    Scoped through the project's owning organization so a tag from
    another org can never be ratified against this one.  A tag carried
    by more than one ``Release`` (a retag) is ambiguous about *which*
    notes to publish, so the newest by ``created_at`` wins and the
    collision is logged.
    """
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (p)-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})
    RETURN r{{.id, .tag, .committish, .title, .description,
              .created_at}} AS release
    """
    rows = await db.execute(
        query,
        {'project_id': project_id, 'org_slug': org_slug, 'tag': tag},
        ['release'],
    )
    if not rows:
        return None
    nodes = [
        typing.cast(
            'dict[str, typing.Any]', graph.parse_agtype(row['release'])
        )
        for row in rows
    ]
    if len(nodes) > 1:
        LOGGER.warning(
            'Multiple Release nodes for project=%s tag=%s; publishing the '
            'most recently created one',
            project_id,
            tag,
        )
        nodes.sort(key=lambda node: str(node.get('created_at') or ''))
    return nodes[-1]


@project_deployments_router.post('/releases/{tag}/publish')
async def publish_release(
    org_slug: str,
    project_id: str,
    tag: str,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
    body: ReleasePublishRequest | None = None,
    source: str | None = None,
) -> ReleasePublishResponse:
    """Ratify an existing ``Release`` by creating it on the remote.

    ``promote`` cuts the tag and records the ``Release`` node -- the
    *intent* to ship.  This publishes the GitHub Release for it, which
    is the *ratification*: the gateway calls it from the
    ``deployment_status`` webhook once the rollout reports success, so a
    failed rollout leaves a blocked release rather than a ratified one.

    Title and notes come from the ``Release`` node, so the ratification
    can't drift from what Imbi recorded at promote time.  Idempotent: a
    release the remote already has is not an error, and the node's
    ``github_release`` link is refreshed either way.  Blocked releases
    are refused with a 409.
    """
    release = await _release_for_tag(
        db, org_slug=org_slug, project_id=project_id, tag=tag
    )
    if release is None:
        raise fastapi.HTTPException(
            status_code=404,
            detail=f'No release found for tag {tag!r}',
        )
    # A block and a success webhook can race; the block wins.  Match on
    # the tag alone -- the committish gate belongs to the deploy paths,
    # and a sibling release cut from the same commit must not veto this
    # one's ratification.
    await _assert_not_blocked(db, project_id, tag=tag)
    approved = await stage_approvals.assert_approved(
        db,
        project_id,
        None,
        [str(release.get('committish') or tag)],
        new_tag=tag,
        built=True,
        contains=_contains(db, org_slug, project_id),
    )

    resolved, ctx, credentials = await _resolve_and_context(
        db,
        org_slug,
        project_id,
        auth,
        source=source,
        # The caller is normally the gateway's service principal, which
        # has no per-user identity connection; fall back to the
        # Integration's own credentials rather than 503ing.
        best_effort_identity=True,
    )
    handler = _handler(resolved)
    await _assert_ref_unmoved(
        handler, ctx, _resolve_credentials(ctx, credentials), tag, approved
    )

    warnings: list[str] = []
    release_info = await _create_remote_release(
        db,
        ctx=ctx,
        resolved=resolved,
        handler=handler,
        credentials=credentials,
        auth=auth,
        tag=tag,
        release_name=str(release.get('title') or tag),
        release_notes_markdown=str(release.get('description') or ''),
        prerelease=(body or ReleasePublishRequest()).prerelease,
        warnings=warnings,
        project_id=project_id,
        log_context='publish',
    )
    release_url = (release_info.html_url if release_info else None) or (
        release_info.url if release_info else None
    )
    if release_url is None and not warnings:
        # The plugin returned nothing -- either it has no
        # ``create_release`` or the remote already had one.  Ask for the
        # existing release so the node still gets its link.
        remote = await _get_release(
            handler, ctx, _resolve_credentials(ctx, credentials), tag
        )
        release_url = remote.html_url if remote else None

    await persist_link_writeback(db, ctx)

    committish = str(release.get('committish') or '')
    # Guard on the committish: it is the node's identity, and upserting
    # against an empty one would spawn a second, unmatchable Release.
    if release_url and committish:
        await _upsert_release_node(
            db,
            project_id=project_id,
            tag=tag,
            committish=committish,
            title=str(release.get('title') or tag),
            # Empty preserves whatever the node already holds; this call
            # is only here to write the ``github_release`` link.
            notes_markdown='',
            release_url=release_url,
            created_by=auth.principal_name,
        )

    published = not warnings
    LOGGER.info(
        'Release publish: project=%s tag=%s published=%s plugin=%s actor=%s',
        project_id,
        tag,
        published,
        resolved.plugin_slug,
        ctx.actor_user_id,
    )
    background.add_task(
        _record_deployment_audit,
        db=db,
        project_id=project_id,
        project_slug=ctx.project_slug,
        environment_slug='',
        recorded_by=auth.principal_name,
        action='publish',
        tag=tag,
        committish=committish,
        plugin_slug=resolved.plugin_slug,
        run_url=None,
        release_url=release_url,
        credential=ctx.credential_note,
    )
    return ReleasePublishResponse(
        tag=tag,
        published=published,
        release_url=release_url,
        warning='; '.join(warnings) if warnings else None,
    )


# ---------------------------------------------------------------------------
# Release blockers
#
# Anything that has to be dealt with before a release ships is a ``Blocker``
# node hanging off it: ``(:Release)-[:BLOCKED_BY]->(:Blocker)``.  Any blocker
# still ``open`` refuses every deploy and promote of that release, and the
# 409 enumerates them.  ``type`` is a label -- nothing behaves differently
# per type.
#
# Resolving is the ordinary end of a blocker's life: it keeps the record of
# what held the release up, which is the point of tracking blockers at all.
# Deleting is for mistakes -- admin-only, and written to the operations log.
#
# ``block`` / ``unblock`` are unchanged from outside; they now file and
# resolve a blocker instead of writing flags onto the ``Release`` node.
# ---------------------------------------------------------------------------


#: Sort key floor for a blocker whose ``created_at`` did not parse.
_BLOCKER_EPOCH = datetime.datetime.min.replace(tzinfo=datetime.UTC)

#: ``external_ref`` for the blocker the legacy ``block`` endpoint files.
#: Re-blocking a release used to overwrite one set of flags, so it has to
#: keep landing on one blocker rather than stacking a new one per call.
MANUAL_BLOCK_REF = 'imbi:block-release'

#: ``external_ref`` for the blocker a failed release build files. Same
#: reason: a retried build must update its blocker, not add another.
BUILD_FAILURE_REF = 'imbi:release-build'

#: ``external_ref`` for the blocker drift ingestion files when a git
#: note reports ``drift_detected: true``. Same reason again: every later
#: note for the commit must land on the one blocker, and a note flipping
#: to ``false`` must be able to find it to resolve it.
DRIFT_BLOCKER_REF = 'imbi:drift'


#: Matches the tagged ``Release`` a blocker hangs off, org-scoped the same
#: way every other write in this module is.
_RELEASE_FOR_BLOCKER: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (p)-[:HAS_RELEASE]->(r:Release {{tag: {tag}}})
"""


async def _tag_sha(project_id: str, tag: str) -> str | None:
    """Return the synced commit SHA for ``tag``, or ``None``."""
    rows = await clickhouse.query(
        'SELECT sha FROM tags FINAL '
        'WHERE project_id = {project_id:String} AND name = {tag:String} '
        'LIMIT 1',
        {'project_id': project_id, 'tag': tag},
    )
    return str(rows[0]['sha']) if rows and rows[0].get('sha') else None


def _blocker_age(blocker: ReleaseBlocker) -> datetime.datetime:
    """Sort key: when the blocker was filed, oldest possible if unknown."""
    return blocker.created_at or _BLOCKER_EPOCH


def _blocker(node: dict[str, typing.Any]) -> ReleaseBlocker:
    """Build a :class:`ReleaseBlocker` from a ``Blocker`` node map."""
    return ReleaseBlocker.model_validate(node)


def _blockers(rows: list[dict[str, typing.Any]]) -> list[ReleaseBlocker]:
    """Parse ``blocker`` columns, newest first."""
    out = [
        _blocker(
            typing.cast(
                'dict[str, typing.Any]', graph.parse_agtype(row['blocker'])
            )
        )
        for row in rows
    ]
    out.sort(key=_blocker_age, reverse=True)
    return out


async def _load_blocker(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_id: str,
) -> ReleaseBlocker | None:
    """Return one blocker on ``tag``, or ``None`` when it does not exist."""
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + """
    MATCH (r)-[:BLOCKED_BY]->(b:Blocker {{id: {blocker_id}}})
    RETURN b{{.*}} AS blocker
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'blocker_id': blocker_id,
        },
        ['blocker'],
    )
    return _blockers(rows)[0] if rows else None


async def _list_blockers(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    status: str | None = None,
    external_ref: str | None = None,
) -> list[ReleaseBlocker]:
    """Blockers on ``tag``, newest first, optionally filtered.

    Both filters are matched in Cypher against the empty string standing
    in for "no filter" -- AGE has no NULL equality, and neither an empty
    status nor an empty reference is ever stored.
    """
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + """
    MATCH (r)-[:BLOCKED_BY]->(b:Blocker)
    WHERE ({status} = '' OR b.status = {status})
      AND ({external_ref} = ''
           OR COALESCE(b.external_ref, '') = {external_ref})
    RETURN b{{.*}} AS blocker
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'status': status or '',
            'external_ref': external_ref or '',
        },
        ['blocker'],
    )
    return _blockers(rows)


async def _create_blocker(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_type: BlockerType,
    description: str,
    created_by: str,
    external_ref: str | None = None,
    scope: typing.Literal['commit', 'tag'] = 'commit',
    owner: str | None = None,
) -> ReleaseBlocker | None:
    """File a blocker against ``tag``.

    Returns ``None`` when the project has no ``Release`` node for the
    tag, letting the caller choose between creating one and 404ing --
    the same contract the flag-based writer had.

    An ``external_ref`` makes this idempotent: the open blocker already
    filed under that reference is updated in place rather than joined by
    a second one.  Without a reference every call files a new blocker,
    because two people can legitimately block the same release for two
    different reasons.

    With *owner*, the write occurs only while that promote owns the
    ``Release`` (``promote_owner``; see :func:`_owner_where`).  Else the
    result is ``None``.
    """
    if external_ref:
        existing = await _list_blockers(
            db,
            org_slug=org_slug,
            project_id=project_id,
            tag=tag,
            status='open',
            external_ref=external_ref,
        )
        if existing:
            return await _update_blocker(
                db,
                org_slug=org_slug,
                project_id=project_id,
                tag=tag,
                blocker_id=existing[0].id,
                blocker_type=blocker_type,
                description=description,
                owner=owner,
            )
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + _owner_where(owner)
        + """
    CREATE (r)-[:BLOCKED_BY]->(b:Blocker {{id: {id},
                                           type: {type},
                                           description: {description},
                                           external_ref: {external_ref},
                                           status: 'open',
                                           scope: {scope},
                                           created_at: {now},
                                           created_by: {created_by}}})
    RETURN b{{.*}} AS blocker
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'id': nanoid.generate(),
            'type': blocker_type,
            'description': description,
            'external_ref': external_ref,
            'scope': scope,
            'created_by': created_by,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
            'owner': owner,
        },
        ['blocker'],
    )
    return _blockers(rows)[0] if rows else None


def _owner_where(owner: str | None) -> typing.LiteralString:
    """Cypher: *owner* owns the ``Release`` ``r`` (no check for ``None``).

    The check covers every ``Release`` of the tag, as the claim does
    (:func:`release_promote.service.claim_build`): when another promote
    owns one of them, no row remains.  Else ``r`` is each of them.

    The check is in the statement that writes the blocker, so a newer
    promote of the tag that takes over between a check and the write
    cannot get the blocker of the old one (#1393).  An ownerless promote
    (``''``) owns only a ``Release`` with no owner.  A ``Release`` with no
    owner (claimed before the owner existed) is owned by every promote,
    as in :func:`release_promote.service.set_status`: a job queued before
    the upgrade then still blocks its failed build.

    The ``SET`` writes the owner back unchanged.  A read takes no row
    lock, so without a write a ``claim_build`` that commits during the
    statement is not seen.  With the write, AGE fails the statement on
    that conflict ("Entity failed to be updated"), the graph client
    retries it, and the retry sees the new owner and matches no row.
    """
    if owner is None:
        return ''
    return (
        '    WITH p, collect(r) AS rs\n'
        '    WHERE all(x IN rs WHERE'
        ' COALESCE(x.promote_owner, {owner}) = {owner})\n'
        '    UNWIND rs AS r\n'
        '    SET r.promote_owner = r.promote_owner\n'
        '    WITH r\n'
    )


async def _update_blocker(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_id: str,
    blocker_type: BlockerType | None,
    description: str | None,
    owner: str | None = None,
) -> ReleaseBlocker | None:
    """Change a blocker's type or wording, leaving its history alone.

    *owner* is as for :func:`_create_blocker`.
    """
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + _owner_where(owner)
        + """
    MATCH (r)-[:BLOCKED_BY]->(b:Blocker {{id: {blocker_id}}})
    SET b.type = COALESCE({type}, b.type),
        b.description = COALESCE({description}, b.description),
        b.updated_at = {now}
    RETURN b{{.*}} AS blocker
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'blocker_id': blocker_id,
            'type': blocker_type,
            'description': description,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
            'owner': owner,
        },
        ['blocker'],
    )
    return _blockers(rows)[0] if rows else None


async def _resolve_open_blockers(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    resolved_by: str,
    blocker_id: str | None = None,
    note: str | None = None,
) -> list[ReleaseBlocker]:
    """Resolve open blockers on ``tag``, or just ``blocker_id``.

    Returns what was actually resolved, so resolving nothing (already
    resolved, or never blocked) is distinguishable without being an
    error.
    """
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + """
    MATCH (r)-[:BLOCKED_BY]->(b:Blocker)
    WHERE b.status = 'open'
      AND ({blocker_id} = '' OR b.id = {blocker_id})
    SET b.status = 'resolved',
        b.resolved_at = {now},
        b.resolved_by = {resolved_by},
        b.resolution_note = {note},
        b.updated_at = {now}
    RETURN b{{.*}} AS blocker
    """
    )
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'blocker_id': blocker_id or '',
            'resolved_by': resolved_by,
            'note': note,
            'now': datetime.datetime.now(datetime.UTC).isoformat(),
        },
        ['blocker'],
    )
    return _blockers(rows)


async def _open_blockers(
    db: graph.Graph,
    project_id: str,
    *,
    tag: str | None,
    committish: str | None,
) -> tuple[str, list[ReleaseBlocker]] | None:
    """Return ``(label, blockers)`` for a blocked release.

    Matches on either identity so both shipping paths are covered: a
    deploy names a tag or a raw SHA, and a promote names the tag being
    promoted plus the committish it was cut from.  ``None`` means
    nothing open matches.  Empty strings stand in for the absent
    identity -- neither ever matches a stored value, and AGE has no
    NULL equality.

    A blocker whose ``scope`` is ``tag`` matches on the tag only.  Those
    are build failures, recorded against one version; matching them on
    the committish too would wedge the whole commit and refuse the
    ordinary fix of promoting a bumped version off the same tree.
    """
    query: typing.LiteralString = """
    MATCH (:Project {{id: {project_id}}})-[:HAS_RELEASE]->(r:Release)
          -[:BLOCKED_BY]->(b:Blocker)
    WHERE b.status = 'open'
      AND (COALESCE(r.tag, '') = {tag}
           OR (COALESCE(r.committish, '') = {committish}
               AND COALESCE(b.scope, 'commit') <> 'tag'))
    RETURN r{{.tag, .committish}} AS release, b{{.*}} AS blocker
    """
    rows = await db.execute(
        query,
        {
            'project_id': project_id,
            'tag': tag or '',
            'committish': committish or '',
        },
        ['release', 'blocker'],
    )
    if not rows:
        return None
    node = typing.cast(
        'dict[str, typing.Any]', graph.parse_agtype(rows[0]['release'])
    )
    label = node.get('tag') or node.get('committish') or (tag or committish)
    return str(label), _blockers(rows)


async def _assert_no_release_in_flight(
    db: graph.Graph,
    project_id: str,
    *,
    tag: str,
    action: str,
) -> None:
    """Refuse a second cut of *tag* while the first one is still running.

    A dispatched release lives for minutes -- the workflow cuts the tag,
    builds the artifact, then Imbi rolls it out -- and until it lands
    nothing in the graph says the tag exists.  ``ReleaseReadyCard`` is
    where that bites: its mutation settles the moment the build is
    dispatched, so the form re-enables over the same drift and the same
    suggested tag, and cutting again is the obvious next click.

    The UI now gates on the same state, but a courtesy is not a guard: a
    second tab, a stale page, or a scripted caller reaches this endpoint
    regardless.  Scoped to the same tag on purpose -- a *different* tag
    while one is in flight is a judgement call for the operator, not a
    mistake to refuse, and the promote status carries no queue.

    Derived, not stored: an in-flight release is a phase of the last
    promote of the tag, so this reads ``promote-status`` of the tag
    rather than adding a node whose only job would be to be cleaned up.
    """
    status = await release_promote_service.read_status(db, project_id, tag)
    if status.status not in ('building', 'deploying'):
        return
    if not status.tag or status.tag != tag:
        return
    # A stale status has no watcher, so it must not refuse the tag for
    # all time.
    if (
        status.updated_at is not None
        and datetime.datetime.now(datetime.UTC) - status.updated_at
        > release_promote_service.PROMOTE_STALE_AFTER
    ):
        return
    raise fastapi.HTTPException(
        status_code=409,
        detail=(
            f'Release {tag} is already {status.status}; wait for it to '
            f'finish before you {action} it again.'
        ),
    )


async def _assert_not_blocked(
    db: graph.Graph,
    project_id: str,
    *,
    tag: str | None = None,
    committish: str | None = None,
) -> None:
    """Raise 409 when the release being shipped has open blockers."""
    found = await _open_blockers(
        db, project_id, tag=tag, committish=committish
    )
    if found is None:
        return
    label, blockers = found
    listed = '; '.join(f'[{b.type}] {b.description}' for b in blockers)
    detail = f'Release {label!r} is blocked and cannot be deployed'
    if listed:
        detail += f': {listed}'
    raise fastapi.HTTPException(status_code=409, detail=detail)


async def _open_blockers_by_tag(
    db: graph.Graph, org_slug: str, project_id: str
) -> dict[str, list[ReleaseBlocker]]:
    """Map ``tag -> open blockers`` for the project's tagged releases."""
    query: typing.LiteralString = """
    MATCH (p:Project {{id: {project_id}}})
          -[:OWNED_BY]->(:Team)
          -[:BELONGS_TO]->(:Organization {{slug: {org_slug}}})
    MATCH (p)-[:HAS_RELEASE]->(r:Release)-[:BLOCKED_BY]->(b:Blocker)
    WHERE r.tag IS NOT NULL AND b.status = 'open'
    RETURN r.tag AS tag, b{{.*}} AS blocker
    """
    rows = await db.execute(
        query,
        {'project_id': project_id, 'org_slug': org_slug},
        ['tag', 'blocker'],
    )
    out: dict[str, list[ReleaseBlocker]] = {}
    for row in rows:
        tag = graph.parse_agtype(row['tag'])
        if not tag:
            continue
        out.setdefault(str(tag), []).extend(_blockers([row]))
    for entries in out.values():
        entries.sort(key=_blocker_age, reverse=True)
    return out


async def _blockable_release(
    db: graph.Graph,
    *,
    org_slug: str,
    project_id: str,
    tag: str,
    created_by: str,
) -> bool:
    """Ensure a ``Release`` node exists for ``tag``.

    A tag that has been synced but never cut through Imbi has no node
    yet; one is created from the synced tag so a blocker still has
    something to hang off.  ``False`` means Imbi has never seen the tag.
    """
    rows = await db.execute(
        _RELEASE_FOR_BLOCKER + '    RETURN r.id AS rid\n',
        {'project_id': project_id, 'org_slug': org_slug, 'tag': tag},
        ['rid'],
    )
    if rows:
        return True
    sha = await _tag_sha(project_id, tag)
    if sha is None:
        return False
    await _upsert_release_node(
        db,
        project_id=project_id,
        tag=tag,
        committish=sha[:7].lower(),
        title=tag,
        notes_markdown='',
        release_url=None,
        created_by=created_by,
    )
    return True


@project_deployments_router.get('/releases/{tag}/blockers')
async def list_release_blockers(
    org_slug: str,
    project_id: str,
    tag: str,
    db: graph.Pool,
    _auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:read'),
        ),
    ],
    status: typing.Literal['open', 'resolved'] | None = None,
    external_ref: str | None = None,
) -> list[ReleaseBlocker]:
    """Blockers on ``tag``, newest first.

    Filtering by ``external_ref`` is how an outside process finds the
    blocker it filed earlier so it can resolve it.
    """
    return await _list_blockers(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        status=status,
        external_ref=external_ref,
    )


@project_deployments_router.post('/releases/{tag}/blockers', status_code=201)
async def add_release_blocker(
    org_slug: str,
    project_id: str,
    tag: str,
    body: BlockerCreateRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> ReleaseBlocker:
    """File a blocker against ``tag``, refusing deploys and promotes."""
    if not await _blockable_release(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        created_by=auth.principal_name,
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'No release found for tag {tag!r}'
        )
    blocker = await _create_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_type=body.type,
        description=body.description,
        created_by=auth.principal_name,
        external_ref=body.external_ref,
    )
    if blocker is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No release found for tag {tag!r}'
        )
    LOGGER.info(
        'Release blocker added: project=%s tag=%s type=%s actor=%s',
        project_id,
        tag,
        body.type,
        auth.principal_name,
    )
    return blocker


@project_deployments_router.patch(
    '/releases/{tag}/blockers/{blocker_id}',
)
async def update_release_blocker(
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_id: str,
    body: BlockerUpdateRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> ReleaseBlocker:
    """Correct a blocker's type or wording."""
    blocker = await _update_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_id=blocker_id,
        blocker_type=body.type,
        description=body.description,
    )
    if blocker is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No blocker {blocker_id!r} on {tag!r}'
        )
    LOGGER.info(
        'Release blocker updated: project=%s tag=%s blocker=%s actor=%s',
        project_id,
        tag,
        blocker_id,
        auth.principal_name,
    )
    return blocker


@project_deployments_router.post(
    '/releases/{tag}/blockers/{blocker_id}/resolve',
)
async def resolve_release_blocker(
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_id: str,
    body: BlockerResolveRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> ReleaseBlocker:
    """Resolve one blocker, keeping the record of it.

    Resolving an already-resolved blocker is a no-op rather than an
    error; a 404 means no such blocker on the tag.
    """
    resolved = await _resolve_open_blockers(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        resolved_by=auth.principal_name,
        blocker_id=blocker_id,
        note=body.resolution_note,
    )
    if resolved:
        LOGGER.info(
            'Release blocker resolved: project=%s tag=%s blocker=%s actor=%s',
            project_id,
            tag,
            blocker_id,
            auth.principal_name,
        )
        return resolved[0]
    blocker = await _load_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_id=blocker_id,
    )
    if blocker is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No blocker {blocker_id!r} on {tag!r}'
        )
    return blocker


@project_deployments_router.delete(
    '/releases/{tag}/blockers/{blocker_id}',
    status_code=204,
)
async def delete_release_blocker(
    org_slug: str,
    project_id: str,
    tag: str,
    blocker_id: str,
    background: fastapi.BackgroundTasks,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> None:
    """Erase a blocker filed by mistake -- admin only.

    Deleting throws away the record of what held the release up, which
    is what blockers exist to keep, so the ordinary way to end one is
    :func:`resolve_release_blocker`.  The deletion is written to the
    operations log so the erasure itself stays visible.
    """
    if not auth.is_admin:
        raise fastapi.HTTPException(
            status_code=403,
            detail='Deleting a blocker requires an administrator; '
            'resolve it instead',
        )
    blocker = await _load_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_id=blocker_id,
    )
    if blocker is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No blocker {blocker_id!r} on {tag!r}'
        )
    query: typing.LiteralString = (
        _RELEASE_FOR_BLOCKER
        + """
    MATCH (r)-[:BLOCKED_BY]->(b:Blocker {{id: {blocker_id}}})
    DETACH DELETE b
    """
    )
    await db.execute(
        query,
        {
            'project_id': project_id,
            'org_slug': org_slug,
            'tag': tag,
            'blocker_id': blocker_id,
        },
        [],
    )
    project_slug, _team_slug = await lookup_project_slugs(db, project_id)
    LOGGER.warning(
        'Release blocker deleted: project=%s tag=%s blocker=%s actor=%s',
        project_id,
        tag,
        blocker_id,
        auth.principal_name,
    )
    background.add_task(
        _record_deployment_audit,
        db=db,
        project_id=project_id,
        project_slug=project_slug,
        environment_slug='',
        recorded_by=auth.principal_name,
        action='blocker-deleted',
        tag=tag,
        committish='',
        plugin_slug='',
        run_url=None,
    )


@project_deployments_router.post('/releases/{tag}/block')
async def block_release(
    org_slug: str,
    project_id: str,
    tag: str,
    body: ReleaseBlockRequest,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> ReleaseBlockResponse:
    """Block ``tag`` from being deployed or promoted, with a reason.

    Kept for the callers written against it (the gateway's
    ``block_release`` action among them); it files a ``manual`` blocker.
    Re-blocking a release already blocked this way overwrites the reason
    and re-stamps the actor rather than stacking a second blocker, which
    is what it did when the state was a flag on the ``Release``.

    A tag that has been synced but never cut through Imbi has no
    ``Release`` node yet; one is created from the synced tag so the
    block still holds.  A tag Imbi has never seen is a 404.
    """
    if not await _blockable_release(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        created_by=auth.principal_name,
    ):
        raise fastapi.HTTPException(
            status_code=404, detail=f'No release found for tag {tag!r}'
        )
    blocker = await _create_blocker(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        blocker_type='manual',
        description=body.reason,
        created_by=auth.principal_name,
        external_ref=MANUAL_BLOCK_REF,
    )
    if blocker is None:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No release found for tag {tag!r}'
        )
    LOGGER.info(
        'Release blocked: project=%s tag=%s actor=%s reason=%s',
        project_id,
        tag,
        auth.principal_name,
        body.reason,
    )
    return ReleaseBlockResponse(
        tag=tag,
        blocked=True,
        blocked_reason=blocker.description,
        blocked_by=blocker.created_by,
        blocked_at=blocker.created_at,
    )


@project_deployments_router.delete('/releases/{tag}/block')
async def unblock_release(
    org_slug: str,
    project_id: str,
    tag: str,
    db: graph.Pool,
    auth: typing.Annotated[
        permissions.AuthContext,
        fastapi.Depends(
            permissions.require_permission('project:deployment:write'),
        ),
    ],
) -> ReleaseBlockResponse:
    """Clear every open blocker on ``tag``, letting it ship again.

    The flag this replaced was one bit, so its one caller meant "make
    this release shippable" -- which is now every open blocker, not just
    the manual one.  Unblocking an unblocked release is a no-op, not an
    error; a 404 only means no ``Release`` node exists for the tag.
    """
    rows = await db.execute(
        _RELEASE_FOR_BLOCKER + '    RETURN r.id AS rid\n',
        {'project_id': project_id, 'org_slug': org_slug, 'tag': tag},
        ['rid'],
    )
    if not rows:
        raise fastapi.HTTPException(
            status_code=404, detail=f'No release found for tag {tag!r}'
        )
    resolved = await _resolve_open_blockers(
        db,
        org_slug=org_slug,
        project_id=project_id,
        tag=tag,
        resolved_by=auth.principal_name,
    )
    LOGGER.info(
        'Release unblocked: project=%s tag=%s actor=%s resolved=%d',
        project_id,
        tag,
        auth.principal_name,
        len(resolved),
    )
    return ReleaseBlockResponse(tag=tag, blocked=False)
