"""Registry of global maintenance operations.

The registry is the single source of truth for what the Maintenance
admin page offers: the ``GET /maintenance/operations`` endpoint renders
buttons from it, and the per-instance worker iterates it looking for
active runs. Adding an operation here is all that is required for it to
appear in the UI.
"""

from __future__ import annotations

import typing
from collections import abc

from valkey import asyncio as valkey

from imbi.api.commit_sync import queue as commit_sync_queue
from imbi.api.deployment_sync import queue as deployment_sync_queue
from imbi.api.maintenance import log, operations
from imbi.api.pr_sync import queue as pr_sync_queue
from imbi.common import graph

MaintenanceSlug = typing.Literal[
    'run-analysis',
    'remediate',
    'sync-fixes',
    'rescore',
    'deployment-resync',
    'deployment-sweep',
    'drift-classify',
    'drift-classify-all',
    'deployment-state-check',
    'deployment-state-backfill',
    'opslog-backfill',
    'opslog-released-backfill',
    'orphan-release-check',
    'orphan-release-purge',
    'release-duplicate-check',
    'release-duplicate-merge',
    'commit-sync',
    'pr-sync',
    'search-reindex',
    'marketplace-sync',
    'cve-sync',
    'ai-model-calls-prune',
    'plugin-step-calls-prune',
    'org-purge',
    'orphan-purge',
    'mcp-server-org-backfill',
    'prompt-org-backfill',
    'conversation-org-backfill',
    'document-org-backfill',
    'upload-org-backfill',
    'document-clickhouse-org-backfill',
    'clickhouse-org-backfill',
    'scheduler-org-backfill',
    'ai-catalog-org-copy',
    'component-governance-org-copy',
    'egress-destination-org-copy',
    'deployment-array-drop',
]


class ExecuteOperation(typing.Protocol):
    """The call signature every ``execute_*`` implements.

    A ``Callable[...]`` cannot express this: ``ctx`` is keyword-only, and
    a keyword-only parameter is not assignable to a positional slot, so
    every registry entry would fail the type check.

    The first three are positional-only. Implementations name the third
    for what they operate on -- ``project_id`` for all but
    ``search-reindex``, which takes an ``item_id`` -- and a protocol with
    named positional parameters would demand one spelling.
    """

    async def __call__(
        self,
        db: graph.Graph,
        client: valkey.Valkey,
        item_id: str,
        /,
        *,
        ctx: log.MaintenanceContext,
    ) -> operations.ExecuteOutcome: ...


class OperationDefinition(typing.NamedTuple):
    """One global maintenance operation."""

    slug: MaintenanceSlug
    label: str
    description: str
    #: Rate-limit pause key honored before checkout, shared with the
    #: operation's stream consumers; ``None`` when not rate-limited.
    pause_key: str | None
    enumerate: abc.Callable[[graph.Graph], abc.Awaitable[list[str]]]
    execute: ExecuteOperation
    #: Whether an enumerated work item *is* a project id, which decides
    #: whether the activity log can attribute a row to a project.
    #: ``search-reindex`` enumerates ``Label:node_id`` items instead.
    items_are_projects: bool = True


OPERATIONS: dict[MaintenanceSlug, OperationDefinition] = {
    definition.slug: definition
    for definition in (
        OperationDefinition(
            slug='run-analysis',
            label='Run Analysis',
            description=(
                'Run the Project Doctor analysis and persist a fresh '
                'report for every project.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_analysis,
        ),
        OperationDefinition(
            slug='remediate',
            label='Remediate Findings',
            description=(
                'Apply every fixable Project Doctor finding for every '
                'project, then refresh its report. Projects with no '
                'report or no fixable findings are skipped.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_remediate,
        ),
        OperationDefinition(
            slug='sync-fixes',
            label='Apply Sync Fixes',
            description=(
                'Run the Project Doctor analysis for every project, then '
                'apply only the fixes a plugin marks safe to sweep -- '
                'e.g. repointing a PagerDuty escalation policy or syncing '
                'PagerDuty service dependencies. Never creates or deletes '
                'a remote resource. Projects with no such findings are '
                'skipped.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_sync_fixes,
        ),
        OperationDefinition(
            slug='rescore',
            label='Recompute Scores',
            description=(
                'Enqueue a score recomputation for every project; the '
                'scoring workers process the queue. Completion means '
                'all projects were enqueued.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_rescore,
        ),
        OperationDefinition(
            slug='deployment-resync',
            label='Sync Deployments',
            description=(
                'Backfill recent remote deployments for every project '
                'with a deployment integration; projects without one '
                'are skipped.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_deployment_resync,
        ),
        OperationDefinition(
            slug='deployment-sweep',
            label='Close Out Stuck Deployments',
            description=(
                'Ask the remote what happened to every deployment still '
                'running after 30 minutes, and record the answer. '
                'Deployments nothing can resolve for a week are marked '
                'failed; a deployment recorded before its release was '
                'known is attached to it. Also backfills release drift '
                'verdicts from git notes for releases without an '
                'existing verdict. Projects without a deployment '
                'integration are skipped. Safe to re-run. The scheduler '
                'runs this every 6 hours.'
            ),
            # Its calls go through the deployment capability, the same
            # integration the deployment-sync consumers call.
            pause_key=deployment_sync_queue.PAUSE_KEY,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_deployment_sweep,
        ),
        OperationDefinition(
            slug='drift-classify',
            label='Classify Recent Commits for Drift',
            description=(
                'Ask the drift classifier model whether each commit '
                'recorded in the last 24 hours with no drift verdict can '
                'change how the application behaves. A change that the '
                'model is sufficiently confident cannot (documentation, '
                'CI, tests) no longer shows as drift. Does nothing when '
                'IMBI_DRIFT_CLASSIFIER_MODEL is not set. Projects '
                'without a deployment integration are skipped. Safe to '
                're-run. The scheduler runs this every hour.'
            ),
            # Its comparisons go through the deployment capability.
            pause_key=deployment_sync_queue.PAUSE_KEY,
            enumerate=operations.enumerate_drift_classify_projects,
            execute=operations.execute_drift_classify,
        ),
        OperationDefinition(
            slug='drift-classify-all',
            label='Classify All Commits for Drift',
            description=(
                'The same as Classify Recent Commits for Drift, for every '
                'commit with no drift verdict, however old. Use it once '
                'to backfill. Asks about at most 200 changes per project '
                'on each run; run it again to continue. Does nothing '
                'when IMBI_DRIFT_CLASSIFIER_MODEL is not set.'
            ),
            pause_key=deployment_sync_queue.PAUSE_KEY,
            enumerate=operations.enumerate_drift_classify_all_projects,
            execute=operations.execute_drift_classify_all,
        ),
        OperationDefinition(
            slug='deployment-state-check',
            label='Report Stale Deployment State (dry run)',
            description=(
                'Count the projects whose stored deployment state -- the '
                'current and latest deployment of each environment -- '
                'differs from what the Deployment nodes say now. Changes '
                'nothing. Succeeded means the project differs.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_deployment_state_check,
        ),
        OperationDefinition(
            slug='deployment-state-backfill',
            label='Backfill Deployment State',
            description=(
                'Store the current and latest deployment of each '
                'environment on every non-archived project whose stored '
                'state is missing or stale. An archived project gets no '
                'repair until it is unarchived; the first run after that '
                'repairs it. Every deployment write keeps the state '
                'current after this has run once. A deployment write that '
                'cannot refresh the state logs the failure and leaves the '
                'state stale until the next run repairs it. Reads only the '
                'graph, so it makes no API calls. Safe to re-run. The '
                'scheduler runs this every hour.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_stale_deployment_state_projects,
            execute=operations.execute_deployment_state_backfill,
        ),
        OperationDefinition(
            slug='opslog-backfill',
            label='Backfill Deployments to Operations Log',
            description=(
                'Ensure the operations log has Deployed entries for every '
                'attributed deployment event on each release, so deployer '
                'attribution resolves for deployments recorded outside '
                'Imbi. Also fills the release committish in on existing '
                'entries that predate it, so release trains group across '
                'every environment.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_opslog_backfill,
        ),
        OperationDefinition(
            slug='orphan-release-check',
            label='Report Orphaned Releases (dry run)',
            description=(
                'Report releases whose tag never came to exist on the '
                'remote (leftovers of failed release dispatches) without '
                'deleting anything. Only counts a release when the '
                'remote positively confirms the tag is absent; projects '
                'whose integration cannot answer are skipped and logged.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_orphan_release_check,
        ),
        OperationDefinition(
            slug='orphan-release-purge',
            label='Delete Orphaned Releases',
            description=(
                'Delete releases whose tag never came to exist on the '
                'remote: tagged, never built, never deployed, and the '
                'remote positively confirms the tag is absent. A release '
                'whose promote is building or deploying is not deleted, '
                'unless the promote status has had no update for 75 '
                'minutes. Blockers '
                'attached to them are removed too. Run Report Orphaned '
                'Releases first and review the logs. Projects whose '
                'integration cannot answer are skipped.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_orphan_release_purge,
        ),
        OperationDefinition(
            slug='release-duplicate-check',
            label='Report Duplicate Releases (dry run)',
            description=(
                'Report tags that more than one release of a project '
                'carries, and which release each would keep, without '
                'changing anything.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_release_duplicate_check,
        ),
        OperationDefinition(
            slug='release-duplicate-merge',
            label='Merge Duplicate Releases',
            description=(
                'Merge the releases of a project that share one tag. The '
                'oldest release is kept. Its deployments, blockers and '
                'environment links move to the kept release, and the '
                'others are deleted with their notes, links and SBOM '
                'component links. Copy what you need from them first. A '
                'tag where any release has a promote building or '
                'deploying is left alone, unless the promote status has '
                'had no update for 75 minutes, so run the merge when no '
                'promote is running. Run Report Duplicate Releases first '
                'and review the logs.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_release_duplicate_merge,
        ),
        OperationDefinition(
            slug='commit-sync',
            label='Sync Commits & Tags',
            description=(
                'Backfill full commit and tag history for every '
                'project with a commit-sync integration; projects '
                'without one are skipped. Also points each tagged '
                'release at the commit its tag now names, repairing '
                'a release re-promoted from a new commit after a '
                'failed build.'
            ),
            pause_key=commit_sync_queue.PAUSE_KEY,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_commit_sync,
        ),
        OperationDefinition(
            slug='pr-sync',
            label='Sync Pull Requests',
            description=(
                'Backfill full pull-request history for every project '
                'with a PR-sync integration; projects without one are '
                'skipped.'
            ),
            pause_key=pr_sync_queue.PAUSE_KEY,
            enumerate=operations.enumerate_all_projects,
            execute=operations.execute_pr_sync,
        ),
        OperationDefinition(
            slug='search-reindex',
            label='Reindex Search',
            description=(
                'Rebuild the vector search index for every searchable node '
                '-- documents, comments, releases, projects, and the rest '
                '-- from its current content. Run this after a bulk import '
                'or a change to the embedding model; ordinary saves index '
                'themselves.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_embeddable_nodes,
            execute=operations.execute_search_reindex,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='marketplace-sync',
            label='Sync Agent Marketplaces',
            description=(
                'Read the catalog of every agent marketplace in every '
                'organization again at its default branch head. Agent '
                'versions keep the commit they pinned. The scheduler runs '
                'this every 6 hours.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_marketplaces,
            execute=operations.execute_marketplace_sync,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='cve-sync',
            label='Sync CVE Catalog',
            description=(
                'Import the CVE List (CVEProject/cvelistV5) into the CVE '
                'catalog that advisories read severity and descriptions '
                'from. Only records that changed since the last import '
                'are written. The first run imports every record and '
                'needs about 1.5 GB of temporary disk. The scheduler runs '
                'this daily at 01:30 UTC.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_cve_release,
            execute=operations.execute_cve_sync,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='ai-model-calls-prune',
            label='Prune AI Model Calls',
            description=(
                'Delete the records of AI model calls (prompt runs and '
                'workflow LLM Call steps) and of decision spend older '
                'than 90 days. The scheduler runs this daily at 02:30 UTC.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_ai_model_calls_prune,
            execute=operations.execute_ai_model_calls_prune,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='plugin-step-calls-prune',
            label='Prune Plugin Step Calls',
            description=(
                'Delete the records of plugin workflow step calls older '
                'than 90 days. The records of a workflow run that is '
                'still open stay until the run closes. The scheduler '
                'runs this daily at 02:45 UTC.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_ai_model_calls_prune,
            execute=operations.execute_plugin_step_calls_prune,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='org-purge',
            label='Purge Deleted Organizations',
            description=(
                'Delete the analytics data (ClickHouse rows, audit rows '
                'included) of each organization deleted more than '
                'IMBI_PURGE_GRACE_DAYS days ago (default 30). '
                'It finds rows by organization ID, so a row with no '
                'organization ID stays. One exception: it deletes the '
                'latest scores of each project whose latest score is of '
                'the organization, also those with another or no '
                'organization ID. An organization stays due until '
                'a run finds no rows of it, so rows that arrive late go '
                'on the next run. A row that arrives after the run that '
                'finds no rows stays. It also deletes the uploads of the '
                'organization (files and records). Safe to re-run. The '
                'scheduler runs this daily at 03:15 UTC.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_org_purge,
            execute=operations.execute_org_purge,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='orphan-purge',
            label='Purge Deleted Projects and Documents',
            description=(
                'Find the deleted projects and documents that still have '
                'analytics rows in ClickHouse (project events, pull '
                'requests, commits, scores, operations log, release '
                'components; document versions and reads), and delete '
                'those rows IMBI_PURGE_GRACE_DAYS days '
                '(default 30) after the first run that found them. Rows '
                'with no organization ID are included. It also deletes '
                'each upload that has no organization and that no object '
                'shows, the attachments of deleted tickets, and the agent '
                'memory of deleted projects, teams, and agents, with the '
                'same delay. Safe to re-run. '
                'The scheduler runs this daily at 03:30 UTC.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_orphan_purge,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='mcp-server-org-backfill',
            label='Link MCP Servers to an Organization',
            description=(
                'Link each MCP server that has no organization (one made '
                'before MCP servers had an organization) to the '
                'organization, when the install has exactly one. With more '
                'than one organization it links none and logs each server. '
                'Run it one time after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_mcp_server_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='prompt-org-backfill',
            label='Link Prompts to their Organization',
            description=(
                'Link each agent and workflow prompt that has no '
                'organization (one made before prompts had an '
                'organization). A prompt named <org>.<rest> goes to that '
                'organization; an older agent prompt goes to the '
                'organization of the agents that use it. It logs each '
                'prompt it cannot place. Run it one time after the '
                'upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_prompt_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='conversation-org-backfill',
            label='Put Assistant Conversations in an Organization',
            description=(
                'Put each assistant conversation that has no organization '
                "in its owner's organization: the only one, else the first "
                'by slug. A conversation of a user in no organization stays '
                'without one and is logged. Run it one time after the '
                'upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_conversation_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='document-org-backfill',
            label='Link Documents to an Organization',
            description=(
                'Link each document that has no organization to the '
                'organization of its project, project type, or user. A '
                'document that has no attachment, or whose user is in no '
                'or many organizations, stays without one and is logged. '
                'Run it one time after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_document_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='upload-org-backfill',
            label='Link Uploads to their Organization',
            description=(
                'Link each upload that has no organization to the '
                'organization of the objects that show it (as icon or '
                'avatar), and change their values to the '
                '/organizations/<slug>/uploads/<id> path. An upload that '
                'objects of more than one organization show stays '
                'without one and is logged, as is an upload whose '
                'uploader is not a member of that organization. An '
                'upload that no object '
                'of an organization shows is logged; orphan-purge '
                'deletes it when no object shows it. Run it one time '
                'after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_upload_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='document-clickhouse-org-backfill',
            label='Backfill Organization IDs to Document Analytics',
            description=(
                'Fill the organization ID in on the document read rows '
                'in ClickHouse written before rows recorded it, from '
                'their organization slug. Document analytics read rows '
                'by organization ID only, so a row without one is not '
                'shown. Run it before any organization is renamed: '
                'rows of a slug that no organization has now are not '
                'changed. Read events queued before the upgrade can '
                'arrive after the first run, so make sure the '
                'consumers of the document_read_events and '
                'document_read_sessions topics have no lag, then run '
                'it again. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_document_clickhouse_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='opslog-released-backfill',
            label='Repair Release-Action Entries',
            description=(
                'Before the upgrade, release actions (cut, publish, '
                'blocker removal) wrote Deployed entries with no '
                'environment. For a releasable project (a library) '
                'they become Released entries. For other projects, '
                'blocker removals become Released entries, and cuts and '
                'publishes are deleted: the Deployed entry of the '
                'deployment records them. A project that has no '
                'Deployed entry in an environment keeps all its entries '
                'as Released, because it can be a library whose '
                'delivery changed later. Only entries that a release '
                'action wrote are changed. '
                'Entries queued before the upgrade can arrive after '
                'the first run, so make sure the operations_log sink '
                'consumer has no lag, then run it again. Safe to '
                're-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_opslog_released_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='clickhouse-org-backfill',
            label='Backfill Organization IDs to Project Analytics',
            description=(
                'Fill the organization ID in on the ClickHouse rows of '
                'projects written before rows recorded it: events, pull '
                'requests and their reviews, commits, tags, drift '
                'verdicts, score history, and the maintenance log. Each '
                'row gets the organization that owns its project now. A '
                'row of a deleted project, or with no project, is not '
                'changed. Then it copies the score history into the '
                'latest scores again, and deletes the workflow email '
                'audit rows that have no organization: all of them are '
                'from before the upgrade. Welcome and password reset '
                'email rows are not deleted. Rows queued before the '
                'upgrade can arrive '
                'after the first run, so make sure the ClickHouse sink '
                'consumers have no lag, then run it again. Safe to '
                're-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_clickhouse_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='scheduler-org-backfill',
            label='Backfill Organization IDs to Scheduled Jobs',
            description=(
                'Fill the organization ID in on the scheduled jobs made '
                'before jobs recorded it, from the organization slug of '
                'the job (of its API target first). A user sees only '
                'the jobs of their organizations, so a job without one '
                'is shown only to platform admins; each such job is '
                'logged. Then each run in ClickHouse gets the '
                'organization ID of its job. Runs of a deleted job are '
                'not changed. Run it right after imbi-scheduler is '
                'deployed, before any organization is renamed or an '
                'organization is made with the old slug of a renamed '
                'organization (the jobs of that slug go to the new '
                'organization). Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_scheduler_org_backfill,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='ai-catalog-org-copy',
            label='Copy the AI Model Catalog to Each Organization',
            description=(
                'Copy each AI provider and model that has no organization '
                '(one made before the catalog was per organization) to '
                'every organization, then delete it. Only the copies in '
                'the organization that IMBI_AI_CATALOG_OWNER_ORG names '
                '(or the only organization) keep the stored keys. When '
                'such entries exist, it fails if there is more than one '
                'organization and IMBI_AI_CATALOG_OWNER_ORG is not set, '
                'or if no organization has that slug. With no such entry '
                'or no organization, it does nothing. Until it runs, the '
                'AI features see an empty catalog. Run it one time right '
                'after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_ai_catalog_org_copy,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='component-governance-org-copy',
            label='Copy Package Governance to Each Organization',
            description=(
                'Copy each package mark, note, and advisory that has no '
                'organization (one made before they were per '
                'organization) to every organization whose projects use '
                'that package or version, then remove the old one. Until '
                'it runs, no organization sees them. One that no '
                'organization uses stays and is logged. Run it one time '
                'after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_component_governance_org_copy,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='egress-destination-org-copy',
            label='Copy Egress Destinations to Each Organization',
            description=(
                'Give each egress destination that has no organization '
                '(one made before destinations were per organization) to '
                'the organizations that may use it. A destination for one '
                'organization goes to it. A global destination, or one '
                'for all or several organizations, is copied to each of '
                'them; the agents keep the slug that they name. The first '
                'organization by ID that has no conflict keeps the '
                'original row and its network policies; a CIDR copy in '
                'another organization waits for the egress sync to make '
                'its policy. Each organization sees only the changes of '
                'a destination from the copy on. Until it runs, no claim '
                'gives a destination from before the upgrade. One that is '
                'for no existing organization stays and is logged. An '
                'organization that already has a live destination with '
                'the slug does not get it: the result lists the conflict '
                'as slug/organization ID, and the organization keeps its '
                'own destination. When the destination went to other '
                'organizations, a later run does not list or copy it '
                'again: keep the conflicts of the run, and change the '
                'destination of the organization by hand if it needs '
                'more. When every organization conflicted, the '
                'destination keeps no organization: a later run lists '
                'the conflict again, and copies the destination to each '
                'organization whose conflicting one was deleted. Run it '
                'one time right after the upgrade, before people create '
                'destinations. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_egress_destination_org_copy,
            items_are_projects=False,
        ),
        OperationDefinition(
            slug='deployment-array-drop',
            label='Remove Legacy Deployment Arrays',
            description=(
                'Remove the legacy deployments array from each release '
                'to environment (DEPLOYED_TO) edge. Deployments are '
                'Deployment nodes now, and nothing reads the array. It '
                'copies no entry to a Deployment node, so an entry that '
                'only the array holds is lost. It deletes no edge and no '
                'node. Run it one time after the upgrade. Safe to re-run.'
            ),
            pause_key=None,
            enumerate=operations.enumerate_one_run,
            execute=operations.execute_deployment_array_drop,
            items_are_projects=False,
        ),
    )
}
