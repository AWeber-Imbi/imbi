# Maintenance, Graph Query, and Overview

This page describes three admin tools for platform operators:

| Tool | Menu path | What it does |
|---|---|---|
| Maintenance | **Admin > Global Admin > Maintenance** | Runs a background operation across every project |
| Graph Query | **Admin > Global Admin > Graph Query** | Runs a Cypher query against the graph database |
| Overview | **Admin > &lt;Org&gt; Admin > Overview** | Shows activity, project health, Iggy topics, and system health |

The **Admin** item shows only for platform administrators. **Overview**
is the first page that the Admin menu opens.

## Permissions

<!-- BEGIN GENERATED: scripts/docs_permissions_subset.py admin:maintenance: admin:dashboard:read -->

| Permission | Lets you | Roles that have it |
|---|---|---|
| `admin:maintenance:read` | View global maintenance operations | none |
| `admin:maintenance:manage` | Run and cancel global maintenance operations | none |
| `admin:maintenance:marketplace-sync` | Start the marketplace-sync maintenance operation | `imbi-scheduler` |
| `admin:maintenance:cve-sync` | Start the cve-sync maintenance operation | `imbi-scheduler` |
| `admin:maintenance:ai-model-calls-prune` | Start the ai-model-calls-prune maintenance operation | `imbi-scheduler` |
| `admin:maintenance:plugin-step-calls-prune` | Start the plugin-step-calls-prune maintenance operation | `imbi-scheduler` |
| `admin:maintenance:org-purge` | Start the org-purge maintenance operation | `imbi-scheduler` |
| `admin:maintenance:orphan-purge` | Start the orphan-purge maintenance operation | `imbi-scheduler` |
| `admin:maintenance:deployment-sweep` | Start the deployment-sweep maintenance operation | `imbi-scheduler` |
| `admin:maintenance:drift-classify` | Start the drift-classify maintenance operation | `imbi-scheduler` |
| `admin:maintenance:drift-classify-all` | Start the drift-classify-all maintenance operation | none |
| `admin:maintenance:deployment-state-backfill` | Start the deployment-state-backfill maintenance operation | `imbi-scheduler` |
| `admin:dashboard:read` | View the admin system-health dashboard | none |

<!-- END GENERATED -->

**Graph Query** has no permission. Only a platform administrator
(`is_admin`) can use it.

## Maintenance

A maintenance operation does one job for every project, in all
organizations. **Reindex Search** works on every searchable node instead
of every project. For example, **Sync Commits & Tags** backfills the commit
history of each project. Use these operations after an upgrade, after an
incident, or to repair data.

The page has two tabs: **Operations** and **Activity**.

### Operations

<!-- BEGIN GENERATED: scripts/docs_maintenance_operations.py -->

| Operation | Slug | What it does |
|---|---|---|
| **Run Analysis** | `run-analysis` | Run the Project Doctor analysis and persist a fresh report for every project. |
| **Remediate Findings** | `remediate` | Apply every fixable Project Doctor finding for every project, then refresh its report. Projects with no report or no fixable findings are skipped. |
| **Apply Sync Fixes** | `sync-fixes` | Run the Project Doctor analysis for every project, then apply only the fixes a plugin marks safe to sweep -- e.g. repointing a PagerDuty escalation policy or syncing PagerDuty service dependencies. Never creates or deletes a remote resource. Projects with no such findings are skipped. |
| **Recompute Scores** | `rescore` | Enqueue a score recomputation for every project; the scoring workers process the queue. Completion means all projects were enqueued. |
| **Sync Deployments** | `deployment-resync` | Backfill recent remote deployments for every project with a deployment integration; projects without one are skipped. |
| **Close Out Stuck Deployments** | `deployment-sweep` | Ask the remote what happened to every deployment still running after 30 minutes, and record the answer. Deployments nothing can resolve for a week are marked failed; a deployment recorded before its release was known is attached to it. Also backfills release drift verdicts from git notes for releases without an existing verdict. Projects without a deployment integration are skipped. Safe to re-run. The scheduler runs this every 6 hours. |
| **Classify Recent Commits for Drift** | `drift-classify` | Ask the drift classifier model whether each commit recorded in the last 24 hours with no drift verdict can change how the application behaves. A change that the model is sufficiently confident cannot (documentation, CI, tests) no longer shows as drift. Does nothing when IMBI_DRIFT_CLASSIFIER_MODEL is not set. Projects without a deployment integration are skipped. Safe to re-run. The scheduler runs this every hour. |
| **Classify All Commits for Drift** | `drift-classify-all` | The same as Classify Recent Commits for Drift, for every commit with no drift verdict, however old. Use it once to backfill. Asks about at most 200 changes per project on each run; run it again to continue. Does nothing when IMBI_DRIFT_CLASSIFIER_MODEL is not set. |
| **Report Stale Deployment State (dry run)** | `deployment-state-check` | Count the projects whose stored deployment state -- the current and latest deployment of each environment -- differs from what the Deployment nodes say now. Changes nothing. Succeeded means the project differs. |
| **Backfill Deployment State** | `deployment-state-backfill` | Store the current and latest deployment of each environment on every non-archived project whose stored state is missing or stale. An archived project gets no repair until it is unarchived; the first run after that repairs it. Every deployment write keeps the state current after this has run once. A deployment write that cannot refresh the state logs the failure and leaves the state stale until the next run repairs it. Reads only the graph, so it makes no API calls. Safe to re-run. The scheduler runs this every hour. |
| **Backfill Deployments to Operations Log** | `opslog-backfill` | Ensure the operations log has Deployed entries for every attributed deployment event on each release, so deployer attribution resolves for deployments recorded outside Imbi. Also fills the release committish in on existing entries that predate it, so release trains group across every environment. |
| **Report Orphaned Releases (dry run)** | `orphan-release-check` | Report releases whose tag never came to exist on the remote (leftovers of failed release dispatches) without deleting anything. Only counts a release when the remote positively confirms the tag is absent; projects whose integration cannot answer are skipped and logged. |
| **Delete Orphaned Releases** | `orphan-release-purge` | Delete releases whose tag never came to exist on the remote: tagged, never built, never deployed, and the remote positively confirms the tag is absent. A release whose promote is building or deploying is not deleted, unless the promote status has had no update for 75 minutes. Blockers attached to them are removed too. Run Report Orphaned Releases first and review the logs. Projects whose integration cannot answer are skipped. |
| **Report Duplicate Releases (dry run)** | `release-duplicate-check` | Report tags that more than one release of a project carries, and which release each would keep, without changing anything. |
| **Merge Duplicate Releases** | `release-duplicate-merge` | Merge the releases of a project that share one tag. The oldest release is kept. Its deployments, blockers and environment links move to the kept release, and the others are deleted with their notes, links and SBOM component links. Copy what you need from them first. A tag where any release has a promote building or deploying is left alone, unless the promote status has had no update for 75 minutes, so run the merge when no promote is running. Run Report Duplicate Releases first and review the logs. |
| **Sync Commits & Tags** | `commit-sync` | Backfill full commit and tag history for every project with a commit-sync integration; projects without one are skipped. Also points each tagged release at the commit its tag now names, repairing a release re-promoted from a new commit after a failed build. |
| **Sync Pull Requests** | `pr-sync` | Backfill full pull-request history for every project with a PR-sync integration; projects without one are skipped. |
| **Reindex Search** | `search-reindex` | Rebuild the vector search index for every searchable node -- documents, comments, releases, projects, and the rest -- from its current content. Run this after a bulk import or a change to the embedding model; ordinary saves index themselves. |
| **Sync Agent Marketplaces** | `marketplace-sync` | Read the catalog of every agent marketplace in every organization again at its default branch head. Agent versions keep the commit they pinned. The scheduler runs this every 6 hours. |
| **Sync CVE Catalog** | `cve-sync` | Import the CVE List (CVEProject/cvelistV5) into the CVE catalog that advisories read severity and descriptions from. Only records that changed since the last import are written. The first run imports every record and needs about 1.5 GB of temporary disk. The scheduler runs this daily at 01:30 UTC. |
| **Prune AI Model Calls** | `ai-model-calls-prune` | Delete the records of AI model calls (prompt runs and workflow LLM Call steps) and of decision spend older than 90 days. The scheduler runs this daily at 02:30 UTC. |
| **Prune Plugin Step Calls** | `plugin-step-calls-prune` | Delete the records of plugin workflow step calls older than 90 days. The records of a workflow run that is still open stay until the run closes. The scheduler runs this daily at 02:45 UTC. |
| **Purge Deleted Organizations** | `org-purge` | Delete the analytics data (ClickHouse rows, audit rows included) of each organization deleted more than IMBI_PURGE_GRACE_DAYS days ago (default 30). It finds rows by organization ID, so a row with no organization ID stays. One exception: it deletes the latest scores of each project whose latest score is of the organization, also those with another or no organization ID. An organization stays due until a run finds no rows of it, so rows that arrive late go on the next run. A row that arrives after the run that finds no rows stays. It also deletes the uploads of the organization (files and records). Safe to re-run. The scheduler runs this daily at 03:15 UTC. |
| **Purge Deleted Projects and Documents** | `orphan-purge` | Find the deleted projects and documents that still have analytics rows in ClickHouse (project events, pull requests, commits, scores, operations log, release components; document versions and reads), and delete those rows IMBI_PURGE_GRACE_DAYS days (default 30) after the first run that found them. Rows with no organization ID are included. It also deletes each upload that has no organization and that no object shows, the attachments of deleted tickets, and the agent memory of deleted projects, teams, and agents, with the same delay. Safe to re-run. The scheduler runs this daily at 03:30 UTC. |
| **Link MCP Servers to an Organization** | `mcp-server-org-backfill` | Link each MCP server that has no organization (one made before MCP servers had an organization) to the organization, when the install has exactly one. With more than one organization it links none and logs each server. Run it one time after the upgrade. Safe to re-run. |
| **Link Prompts to their Organization** | `prompt-org-backfill` | Link each agent and workflow prompt that has no organization (one made before prompts had an organization). A prompt named <org>.<rest> goes to that organization; an older agent prompt goes to the organization of the agents that use it. It logs each prompt it cannot place. Run it one time after the upgrade. Safe to re-run. |
| **Put Assistant Conversations in an Organization** | `conversation-org-backfill` | Put each assistant conversation that has no organization in its owner's organization: the only one, else the first by slug. A conversation of a user in no organization stays without one and is logged. Run it one time after the upgrade. Safe to re-run. |
| **Link Documents to an Organization** | `document-org-backfill` | Link each document that has no organization to the organization of its project, project type, or user. A document that has no attachment, or whose user is in no or many organizations, stays without one and is logged. Run it one time after the upgrade. Safe to re-run. |
| **Link Uploads to their Organization** | `upload-org-backfill` | Link each upload that has no organization to the organization of the objects that show it (as icon or avatar), and change their values to the /organizations/<slug>/uploads/<id> path. An upload that objects of more than one organization show stays without one and is logged, as is an upload whose uploader is not a member of that organization. An upload that no object of an organization shows is logged; orphan-purge deletes it when no object shows it. Run it one time after the upgrade. Safe to re-run. |
| **Backfill Organization IDs to Document Analytics** | `document-clickhouse-org-backfill` | Fill the organization ID in on the document read rows in ClickHouse written before rows recorded it, from their organization slug. Document analytics read rows by organization ID only, so a row without one is not shown. Run it before any organization is renamed: rows of a slug that no organization has now are not changed. Read events queued before the upgrade can arrive after the first run, so make sure the consumers of the document_read_events and document_read_sessions topics have no lag, then run it again. Safe to re-run. |
| **Repair Release-Action Entries** | `opslog-released-backfill` | Before the upgrade, release actions (cut, publish, blocker removal) wrote Deployed entries with no environment. For a releasable project (a library) they become Released entries. For other projects, blocker removals become Released entries, and cuts and publishes are deleted: the Deployed entry of the deployment records them. A project that has no Deployed entry in an environment keeps all its entries as Released, because it can be a library whose delivery changed later. Only entries that a release action wrote are changed. Entries queued before the upgrade can arrive after the first run, so make sure the operations_log sink consumer has no lag, then run it again. Safe to re-run. |
| **Backfill Organization IDs to Project Analytics** | `clickhouse-org-backfill` | Fill the organization ID in on the ClickHouse rows of projects written before rows recorded it: events, pull requests and their reviews, commits, tags, drift verdicts, score history, and the maintenance log. Each row gets the organization that owns its project now. A row of a deleted project, or with no project, is not changed. Then it copies the score history into the latest scores again, and deletes the workflow email audit rows that have no organization: all of them are from before the upgrade. Welcome and password reset email rows are not deleted. Rows queued before the upgrade can arrive after the first run, so make sure the ClickHouse sink consumers have no lag, then run it again. Safe to re-run. |
| **Backfill Organization IDs to Scheduled Jobs** | `scheduler-org-backfill` | Fill the organization ID in on the scheduled jobs made before jobs recorded it, from the organization slug of the job (of its API target first). A user sees only the jobs of their organizations, so a job without one is shown only to platform admins; each such job is logged. Then each run in ClickHouse gets the organization ID of its job. Runs of a deleted job are not changed. Run it right after imbi-scheduler is deployed, before any organization is renamed or an organization is made with the old slug of a renamed organization (the jobs of that slug go to the new organization). Safe to re-run. |
| **Copy the AI Model Catalog to Each Organization** | `ai-catalog-org-copy` | Copy each AI provider and model that has no organization (one made before the catalog was per organization) to every organization, then delete it. Only the copies in the organization that IMBI_AI_CATALOG_OWNER_ORG names (or the only organization) keep the stored keys. When such entries exist, it fails if there is more than one organization and IMBI_AI_CATALOG_OWNER_ORG is not set, or if no organization has that slug. With no such entry or no organization, it does nothing. Until it runs, the AI features see an empty catalog. Run it one time right after the upgrade. Safe to re-run. |
| **Copy Package Governance to Each Organization** | `component-governance-org-copy` | Copy each package mark, note, and advisory that has no organization (one made before they were per organization) to every organization whose projects use that package or version, then remove the old one. Until it runs, no organization sees them. One that no organization uses stays and is logged. Run it one time after the upgrade. Safe to re-run. |
| **Copy Egress Destinations to Each Organization** | `egress-destination-org-copy` | Give each egress destination that has no organization (one made before destinations were per organization) to the organizations that may use it. A destination for one organization goes to it. A global destination, or one for all or several organizations, is copied to each of them; the agents keep the slug that they name. The first organization by ID that has no conflict keeps the original row and its network policies; a CIDR copy in another organization waits for the egress sync to make its policy. Each organization sees only the changes of a destination from the copy on. Until it runs, no claim gives a destination from before the upgrade. One that is for no existing organization stays and is logged. An organization that already has a live destination with the slug does not get it: the result lists the conflict as slug/organization ID, and the organization keeps its own destination. When the destination went to other organizations, a later run does not list or copy it again: keep the conflicts of the run, and change the destination of the organization by hand if it needs more. When every organization conflicted, the destination keeps no organization: a later run lists the conflict again, and copies the destination to each organization whose conflicting one was deleted. Run it one time right after the upgrade, before people create destinations. Safe to re-run. |
| **Remove Legacy Deployment Arrays** | `deployment-array-drop` | Remove the legacy deployments array from each release to environment (DEPLOYED_TO) edge. Deployments are Deployment nodes now, and nothing reads the array. It copies no entry to a Deployment node, so an entry that only the array holds is lost. It deletes no edge and no node. Run it one time after the upgrade. Safe to re-run. |

<!-- END GENERATED -->

The descriptions come from the code. Imbi runs only **Sync Agent
Marketplaces**, **Sync CVE Catalog**, **Prune AI Model Calls**,
**Prune Plugin Step Calls**, **Purge Deleted Organizations**, **Purge
Deleted Projects and Documents**, **Close Out Stuck Deployments**,
**Classify Recent Commits for Drift**, and **Backfill Deployment State**
on a
schedule, as system jobs
(see [Scheduled jobs](scheduled-jobs.md)). It runs no other operation on a schedule. To run one now, see
[Run an operation](#run-an-operation).

The **Report ... (dry run)** operations change nothing. Run them before
the operation that they report on, and read the activity log.

### Run an operation

1. Open **Admin > Global Admin > Maintenance**.
2. On the **Operations** tab, click **Run** in the row of the operation.
3. Read the dialog. The operation runs across everything that it covers,
   in all organizations. It can put a large load on Imbi and on the
   remote systems.
4. Click **Run**.

The row shows the progress while the run continues. To stop a run, click
**Cancel**. Imbi starts no more projects. The projects in progress
finish. Imbi does not undo the projects that are done.

How a run works:

- Imbi puts the ids of all projects in a Valkey set. Each imbi-api
  instance takes ids from the set and does the work. Without Valkey, Imbi
  refuses the run with `503`.
- One run of an operation can be active at a time. A second **Run** gets
  `409`.
- When a remote system rate-limits **Sync Commits & Tags** or **Sync Pull
  Requests**, Imbi puts the project back in the set and pauses the
  operation until the limit resets. The activity log shows these
  projects as `deferred`.
- If an instance stops while it works on a project, another instance
  takes the project again after 15 minutes. The run does not lose the
  project.
- If all the instances stop during a run, the run shows as `abandoned`
  after 12 hours.
- The row shows the result of the last run for 7 days.

A run has one of these states: `idle`, `running`, `completed`,
`cancelled`, or `abandoned`.

The API endpoint is `POST /maintenance/operations/{slug}/run`. The
caller needs `admin:maintenance:manage`, or `admin:maintenance:<slug>`
for that one operation. The `imbi-scheduler` role has only
`admin:maintenance:marketplace-sync`, `admin:maintenance:cve-sync`,
`admin:maintenance:ai-model-calls-prune`,
`admin:maintenance:plugin-step-calls-prune`,
`admin:maintenance:org-purge`,
`admin:maintenance:orphan-purge`,
`admin:maintenance:deployment-sweep`,
`admin:maintenance:drift-classify`, and
`admin:maintenance:deployment-state-backfill`, for its system jobs. To run
another operation on a schedule, an administrator makes a scheduled job
that calls this endpoint: a scheduled job runs with the permissions of
the person accountable for it, so the job works only when that person
holds the permission. See [Scheduled jobs](scheduled-jobs.md) and
[Scheduler tasks](../scheduler/tasks.md).

### Pause a service

The **Services** section at the top of the **Operations** tab pauses the
workflow engine, the scheduler, or the agent harness. A paused service
starts no new work and finishes the work in progress
([ADR 0034](../api/adr/0034-service-pause-and-drain.md)):

| Service | While paused |
|---|---|
| Workflow engine | New runs stay queued. Runs that started continue to their end. |
| Scheduler | No task fires. **Run now** returns `409`. On resume, a task that is late by less than its misfire grace time fires one time. |
| Agent harness | Runners claim no new tickets, and KEDA starts no new runners. Chains that started finish their child tasks. |

Before a deployment or a maintenance window:

1. Click **Pause** on the workflow engine, and type a reason. Wait until
   its row shows **Drained**. If the row shows **Draining — unknown in
   progress**, make sure by a different method that all started
   workflow runs are complete, then continue. Queued runs stay queued
   until you resume the engine. A workflow run that is in progress can
   start new agent tasks, so pause the workflow engine first.
2. Click **Pause** on the scheduler and on the agent harness, and type a
   reason.
3. Wait until each row shows **Drained**. The page refreshes the count
   every 5 seconds. A row that shows **Draining — unknown in progress**
   never shows Drained: Imbi cannot count the work of that service.
   Make sure by a different method that its work is complete before you
   continue.
4. Do the deployment or the maintenance.
5. Click **Resume** on each service.

### Activity log

The **Activity** tab shows what each run did. Imbi keeps one row for
each project attempt, with the outcome:

| Outcome | Meaning |
|---|---|
| `succeeded` | The operation did its work for the project |
| `skipped` | The operation does not apply, for example the project has no integration with the capability. The row says why |
| `failed` | The operation failed for the project. The row has the error |
| `deferred` | A rate limit stopped the attempt. Imbi tries the project again later |

Use the outcome filter and the operation filter to narrow the list. Open a
row to see the details that the operation recorded for that attempt.

The details also include the server log lines that the operation wrote
during the attempt: each `imbi.*` log record at `INFO` or higher. The
level (`info`, `warning`, `error`) shows in place of the outcome, and
the logger name shows in place of the action. Imbi removes text that
looks like a credential (tokens, keys, URL passwords, and secret URL
parameters) before it keeps the line. For an exception, the row has only
the exception type. The server log has the full message and the
traceback. One attempt keeps at most 1,000 detail rows.

The log is in the ClickHouse table `maintenance_log`. Imbi deletes rows
after 90 days. The rows go through Iggy, so a new run can take some
seconds to show.

## Graph Query

Graph Query runs a Cypher query against the Apache AGE graph and shows the
result.

!!! warning
    Graph Query does not limit the query to reads. A `CREATE`, `SET`,
    `DELETE`, or `DETACH DELETE` query changes the data at once. Imbi
    keeps no undo. Test a write query on a copy of the data first.

1. Open **Admin > Global Admin > Graph Query**.
2. Type a query in the editor. The query must have a `RETURN` clause.
   Imbi uses the names in the last `RETURN` as the columns.
3. Press **Ctrl+Enter** (**⌘ Enter** on macOS) to run it.

Example:

```cypher
MATCH (p:Project)-[:OWNED_BY]->(t:Team)
RETURN p.name AS project, t.name AS team
LIMIT 25
```

The result has three views: **Graph**, **Table**, and **RAW**. Click a
node or a relationship in the graph to see its properties.

The side panel has two parts:

- **Schema** lists the node labels, the relationship types, and the
  property keys, with counts.
- **History** lists your earlier queries. Click one to load it into the
  editor.

When a query fails, Imbi shows the database error, with the line and the
column when the database gives them.

AGE does not support every Cypher feature. See the
[Apache AGE documentation](https://age.apache.org/).

## Overview

**Admin > &lt;Org&gt; Admin > Overview** shows the state of the platform.
It needs `admin:dashboard:read`.

| Card | What it shows | Scope |
|---|---|---|
| Deployments, Releases, Events, OpsLog Entries | Counts for the last 7 days, with a daily trend | All the projects, including archived projects, in all your organizations |
| Pull Requests | Counts for the last 7 days, with a daily trend | All the projects that are not archived, in all your organizations |
| Deployments by Environment | Deployments to each environment | The selected organization |
| Project health | The average score, and the number of projects in each band | The selected organization |
| Iggy topics | Each Iggy topic and its sink consumer group | The platform |
| System health | Each datastore and each service | The platform |
| Resources | Links to the API docs, the REST API, the MCP server, and the webhook gateway | The platform |

A deployment is a `Deployed` operations-log entry that has an
environment. A release is one version of a releasable project (a
library), from its `Released` entries, counted on the day of its first
release action.

The **Project health** bands are:

| Band | Score |
|---|---|
| Healthy | 85 to 100 |
| Fair | 75 to 84 |
| At risk | 50 to 74 |
| Unhealthy | Less than 50 |

### System health

Imbi checks these datastores: PostgreSQL, ClickHouse, Valkey, and Iggy.

Imbi checks the services with a request to the `/status` endpoint of
each. The URL of each service comes from an environment variable of
imbi-api:

| Service | Variable |
|---|---|
| Assistant | `IMBI_INTERNAL_ASSISTANT_URL` |
| Gateway | `IMBI_INTERNAL_GATEWAY_URL` |
| MCP | `IMBI_INTERNAL_MCP_URL` |
| PM agent | `IMBI_INTERNAL_PM_URL` |
| Scheduler | `IMBI_INTERNAL_SCHEDULER_URL` |
| Slackbot | `IMBI_INTERNAL_SLACKBOT_URL` |
| Workflows | `IMBI_INTERNAL_WORKFLOWS_URL` |

When a variable is empty, the service shows as down with the detail `not
configured`. The API row is the imbi-api instance that answers the
request.

### Iggy topics

The **Iggy topics** card has one row for each Iggy topic. Each topic has a
sink consumer group, which writes the messages to ClickHouse. See
[Events](../architecture/events.md).

| Column | Meaning |
|---|---|
| Stream / Topic | The Iggy stream and topic |
| Messages | The messages in the topic |
| Offset | The current offset of the topic |
| Stored | The offset that the consumer group stored |
| Lag | The messages that the group did not consume yet |
| Members | The members of the consumer group |
| Owning | The members that own a partition |

The dot of each row shows the state:

| State | Condition | What to do |
|---|---|---|
| Unowned | The group has no members while messages wait, or a member owns no partition | Check iggy-connect. A member that holds a partition but does not consume can stop the sink. See [Events](../architecture/events.md) |
| Lagging | The lag is more than 0 | Watch it. A lag that grows means the sink is slow or stopped |
| Empty | The topic has no messages | Nothing |
| Owned | The group consumes the topic | Nothing |

The card refreshes every 30 seconds. Use the interval menu to change it,
from **Off** to **1h**. Click a column name to sort.

## Related pages

- [Scoring Policies](scoring-policies.md)
- [Project Doctor](../user-guide/doctor.md)
- [Events](../architecture/events.md)
- [Operations](../deployment/operations.md)
