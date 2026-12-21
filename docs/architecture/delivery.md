# Delivery Model

This page describes how Imbi records what a project ships: commits, pull
requests, tags, releases, deployments, blockers, and drift. It also
describes how each record gets into Imbi. For how to use these features in
the UI, see [Releases and deployments](../user-guide/releases-and-deployments.md)
and [Drift](../user-guide/drift.md).

## Data model

```mermaid
flowchart LR
    subgraph graph[Postgres graph]
        P[Project]
        PT[ProjectType<br/>deployable or releasable]
        E[Environment<br/>sort_order, terminal,<br/>can_deploy, can_promote,<br/>allow_autonomous]
        R[Release<br/>tag, committish,<br/>drift_detected]
        D[Deployment<br/>status, external_run_id]
        B[Blocker<br/>type, scope, status]
    end
    subgraph ch[ClickHouse]
        C[(commits)]
        T[(tags)]
        PR[(pull_requests)]
        CD[(commit_drift)]
        OL[(operations_log)]
        RC[(release_components)]
    end
    P -- TYPE --> PT
    P -- HAS_RELEASE --> R
    D -- BELONGS_TO --> P
    D -- TARGETS --> E
    R -- HAS_DEPLOYMENT --> D
    R -- BLOCKED_BY --> B
    P -- DEPLOYED_IN --> E
    P -.-> C & T & PR & CD & OL
    R -.-> RC
```

### In the graph

| Node or edge | What it is |
|---|---|
| `ProjectType` | Sets the delivery shape of its projects. A `deployable` type deploys into environments. A `releasable` type publishes an artifact with a tag and a release, and has no deploy step. A type can be one, or neither, but not both |
| `Project.delivery_mode` | Overrides the types for one project: `project-type` (the default) resolves from the flags above, `deployable` and `releasable` force that shape, and `disabled` turns delivery off, so neither tab shows and the API refuses to deploy, promote, resync, or cut a release. `imbi.common.models.resolve_delivery` and `resolveDelivery` in the UI do the resolution |
| `Environment` | One environment of an organization. `sort_order` puts the environments in pipeline order. `terminal` ends a pipeline, so the next environment starts a new one. `can_deploy` and `can_promote` turn the actions on for that environment. `allow_autonomous` lets a principal with no user (a service account that uses the credential of an integration) deploy or promote into it. `approval_team` (a team slug) makes each deploy into it wait for an approval by a member of that team. Only a person can set or change it |
| `Release` | A version of a project. It has a 7-character `committish` (short SHA) and an optional `tag`. A tag must match the tag formats of the project, else of its project types, else of the organization |
| `Deployment` | One rollout of a release (or of a commit) into one environment. Its identity is the project and the remote run id, so every writer that learns about one rollout updates the same node. Its status is `pending`, `in_progress`, `success`, `failed`, or `rolled_back`. The status moves only forward: a late `pending` or `in_progress` report does not change a finished deployment, and a late `pending` does not change an `in_progress` one. A finished status can change to another finished status |
| `(Project)-[:DEPLOYED_IN]->(Environment)` | The project deploys in that environment. A successful deployment into an environment that the project is not linked to creates the edge |
| `Project.deployment_state` | The ids of the current and the latest `Deployment` of each environment. See [Current release of an environment](#current-release-of-an-environment) |
| `Blocker` | Something that must be fixed before a release ships. See [Blockers](#blockers) |

A `Deployment` can exist before its `Release`. The gateway can record a
deployment for a project and an environment when no release matches yet.
The `deployment-sweep` maintenance operation attaches it to the release
later.

Older deployments were entries in a `deployments` array on a
`(Release)-[:DEPLOYED_TO]->(Environment)` edge. Nothing reads or writes
that array now. All read paths use the `Deployment` nodes. The
`deployment-array-drop` maintenance operation removes the array from the
stored edges.

### In ClickHouse

| Table | Holds | Written by |
|---|---|---|
| `commits` | The commits of the default branch | Commit sync |
| `tags` | The tags of the repository | Commit sync |
| `pull_requests` | Pull requests and their state | Pull request sync |
| `commit_drift` | One CI drift verdict for each commit | Drift ingest |
| `operations_log` | Deployments and other changes, with who made them | imbi-api |
| `release_components`, `release_component_batches` | The SBOM components of each release | SBOM ingest |

All of these tables get their rows through Iggy. See
[Events and analytics](events.md).

## Deploy and promote

A user or a principal starts both actions with
`POST /organizations/{org_slug}/projects/{project_id}/deployments` (under
the imbi-api route prefix). imbi-api resolves the deployment
plugin of the project (for example GitHub) and calls it.

- **Deploy** (`action: deploy` or `redeploy`) ships a commit or a tag to
  one environment. A rollback is a `redeploy` of an earlier ref.
- **Promote** (`action: promote`) ships the build that runs in one
  environment to the next one:
    - If the ref is already a tag, imbi-api starts the deployment of that
      tag.
    - If the ref is a commit SHA, imbi-api cuts a new tag at the commit,
      upserts the `Release`, and starts the deployment of the tag.
    - If the project has a release workflow (the `artifact_workflow`
      option of the deployment capability), imbi-api starts that workflow
      and returns. The workflow builds the artifact and cuts the tag. The
      release promote worker in imbi-api watches the build. When the build
      succeeds, the worker refreshes the release, creates the deployment,
      and watches the rollout. When the build fails, the worker blocks the
      release. The UI reads the progress from the `promote_*` properties of
      the project.

The remote release (for example a GitHub Release) is not created at
promote time. It is published after the rollout succeeds.

Before it starts an action, imbi-api checks these conditions:

1. The environment allows the action (`can_deploy` or `can_promote`), and
   `allow_autonomous` when the principal has no user.
2. No open blocker refuses the release.
3. For a promote, no other release of the project is in flight.
4. CI did not fail for the commit.
5. When the environment has an `approval_team`, a member of that team
   approved the commit for that team. See
   [Deploy approvals](#deploy-approvals).

### Deploy approvals

An environment with an `approval_team` refuses a deploy or a promote
with 409 `deploy_approval_required` until a person approves the commit.
The approval applies to all work, also a deploy with no ticket.

- `POST /organizations/{org}/projects/{id}/deploy-approvals` with
  `environment`, `committish` and an optional `reason` approves a
  commit. `GET` lists the approvals of the project. Each approval has
  `counts`: whether the deploy gate counts it now, by the rules below.
- A member of the team approves. Another person with
  `initiative:override` can approve with a reason; the row records
  `override`. An agent or a service account cannot approve.
- An approval is for one commit and one team. Only approvals made
  since a person last set the team count, so a commit needs a new
  approval after each change of the team, also back to a team before.
- A team that approves deploys cannot be renamed or deleted (409).
  Set another Approval Team on its environments first.
- Only a person can add or remove a member of a team that approves
  deploys. The approval of a member counts only while that person is
  still a member, and only when it was made after the person joined:
  after a person leaves the team, joins it again or is deleted, the
  commits that the person approved need a new approval. An override
  of an administrator counts also after a later approval of a member.
  A membership with no join time approves nothing; at each start,
  imbi-api gives it the time of the start.
- A promote whose build adds one commit (the version bump) on top of
  the approved commit ships. A build with more commits is refused.
- The Deployments tab opens the approval from
  `?env=<slug>&approve=<sha>`. A refused deploy shows a link to it.

### CI gating

imbi-api asks the deployment plugin for the CI status of the commit
(`get_check_status`). For a promote, it asks about the commit on the
default branch, not about the tag.

- Only `fail` gates. `warn` (a cancelled or stale run) and `unknown` (no
  CI, or no access to the check runs) do not gate.
- On `fail`, imbi-api returns 409. To continue, the caller sends the
  request again with `acknowledge_ci_failure: true`. imbi-api records the
  override on the release.
- A principal with no user cannot acknowledge a CI failure. That flag
  states that a person looked at the failed checks.

### Blockers

A `Blocker` hangs off a release through `BLOCKED_BY`. While a blocker is
`open`, imbi-api refuses every deploy and promote of that release with 409,
and lists the blockers.

| Field | Values |
|---|---|
| `type` | `build-failure`, `drift`, `product-review`, `qa`, `deploy-order`, `dependency`, `manual`. A label only: each type has the same effect |
| `scope` | `commit` (default) refuses every release with the same committish, also under another tag. `tag` refuses only that version, so that you can promote a new version from the same commit |
| `status` | `open` or `resolved`. Resolve a blocker to keep its record. Delete is for mistakes and needs an admin |
| `external_ref` | A handle that an outside process (a CI job, an agent) uses to find and resolve its own blocker |

These parts of Imbi file blockers:

- A user, from the UI or the API.
- The `block_release` gateway action.
- The release promote worker, when a release build fails.
- The drift ingest, when CI reports drift for a tagged release (type
  `drift`). A later verdict that is not `true` resolves it.

## Current release of an environment

The current release of an environment is the release of its newest
`Deployment` with status `success`. The latest deployment is the newest
attempt of any status. `imbi.common.deployments.current_and_latest_by_project`
reads both from the `Deployment` nodes.

Not every recorded attempt is eligible. Current and latest come only from
deployments that have a `Release` (`(:Release)-[:HAS_DEPLOYMENT]->`). A
deployment with no release counts as latest only while it is `pending` or
`in_progress`. Thus, if release A has a successful deployment and a newer
successful deployment B has no release, A is both current and latest.

Every deployment write then stores the ids of those two nodes in
`Project.deployment_state`, so the projects list and the reports read them
by id instead of scanning every `Deployment` (issue #998). When that
refresh fails, Imbi tries to remove the stored state. When the removal
succeeds, the readers use the full scan until a later refresh succeeds.
When the removal also fails, the stale state stays in place until a later
refresh or a backfill. The `deployment-state-check` and
`deployment-state-backfill` maintenance operations report and repair a
stale state.

**Deployment sync** asks the plugin which deployment is active in each
environment. When Imbi never recorded that deployment, the sync imports
it with the deployment time from the provider. It becomes the current
release only when no newer successful deployment is recorded.

## How records get in

| Record | Webhook path (imbi-gateway) | On demand (imbi-api worker) | Maintenance operation |
|---|---|---|---|
| Commits and tags | `push` deliveries run the `sync_commits` and `sync_tags` actions | **Sync Commits & Tags** on a project | `commit-sync` |
| Pull requests | `pull_request` deliveries run `sync_pull_requests` | **Sync Pull Requests** on a project | `pr-sync` |
| Pull request reviews | `pull_request_review` deliveries run `sync_pull_request_reviews` | **Sync Pull Requests** reads the reviews of open pull requests | `pr-sync` |
| Releases | `create_release`, `publish_release`, and `block_release` actions | Promote | `orphan-release-check`, `orphan-release-purge`, `release-duplicate-check`, `release-duplicate-merge` |
| Deployments | `add_deployment_event` (for example from `deployment_status`) | **Sync Deployments** on a project, and the promote watcher | `deployment-resync`, `deployment-sweep` |
| Drift verdicts | `update_release_drift` (a push to the notes ref) | Commit sync reads the notes of the commits it records | `deployment-sweep`; `drift-classify` and `drift-classify-all` for commits with no note (ADR 0033) |
| SBOM components | `ingest_sbom` | | |

- An on-demand sync puts a job on a Valkey stream. A worker in imbi-api
  runs it with the service credential of the integration, and writes the
  status of the last run on the `Project` node. The UI reads that status.
  See [Background workers](overview.md#background-workers-in-imbi-api).
- A webhook delivers each deployment status once. The gateway repeats a
  deployment write that imbi-api refuses with a 5xx, but only when the
  event has a run ID, because Imbi merges deployments on that ID. The
  promote watcher repeats its close-out after a graph write conflict, and
  closes the operations-log entry of the rollout.
- When the current releases of a project are read (the Deployments tab),
  Imbi asks the plugin about each deployment that is still running. When
  one has finished, Imbi records the result, and the same response shows
  it.
- `deployment-sweep` asks the remote about each deployment that is still
  running after 30 minutes. It marks a deployment `failed` when nothing can
  resolve it for a week. It also attaches early deployments to their
  release, and reads drift verdicts for releases that have none.
- Imbi does not schedule `deployment-sweep` by itself. Run it from the
  Maintenance page, or create an imbi-scheduler task that calls it. See
  [Maintenance](../admin/maintenance.md).
- The webhook actions run only when the integration has the
  webhook-actions capability turned on and a webhook rule selects them. See
  [Webhooks](../admin/webhooks.md).

## Drift

Imbi uses the word "drift" for three different things. Do not mix them.

| Kind | Question | Shown as | Source |
|---|---|---|---|
| Environment drift | Do two adjacent environments run different code? | `from -> to` badges (for example `T -> S`) on deployable projects | The current release of each environment |
| Release drift (`C -> R`) | Are there commits after the latest tag? | A `C -> R` badge on releasable projects | `commits` and `tags` in ClickHouse |
| CI drift verdict | Did CI say that this commit changes what ships? | `Release.drift_detected`, and a `drift` blocker | Git notes in `refs/notes/imbi-drift` |

### Environment drift

Imbi takes the environments of the organization in `sort_order` and
splits them into pipelines at each `terminal` environment. Each pair of
adjacent environments in a pipeline is a promotion step. A pair drifts
when the two environments run different commits. When both sides have a
commit SHA, Imbi compares the SHAs, so two tags on the same commit do not
drift. Otherwise it compares the tag, or the SHA when there is no tag.

A missing release on one side counts as drift.

### Release drift

A releasable project drifts when the default branch has commits after
the latest tag. The latest tag is the highest version, as on the Releases
tab of the project.

### CI drift verdicts

CI writes a git note for each commit, in the `refs/notes/imbi-drift`
namespace, with JSON such as `{"drift_detected": false}`. Imbi reads the
notes in three ways:

1. A push to the notes ref reaches the gateway. The `update_release_drift`
   action sends the old and new values of the ref to imbi-api, which reads
   the changed notes.
2. Commit sync reads the notes of the commits it records, except the
   commits that already have a verdict.
3. `deployment-sweep` reads the notes for releases that have no verdict
   yet. It asks again after 24 hours at the earliest.

Each verdict becomes a row in `commit_drift`. A verdict for the commit of
a tagged release also sets `Release.drift_detected`, and `true` files the
`drift` blocker. `drift_detected` is `null` until Imbi sees a note.

### The verdict rule

The verdicts filter the first two kinds of drift. A range of commits (the
commits between two environments, or after the latest tag) is clean
**only** when every commit in it has the verdict `false`:

- A `true` verdict shows drift.
- A commit with no verdict shows drift.
- When imbi-api cannot read the verdicts, the range shows drift.

Thus a range of commits that CI never checked stays in the list until
someone promotes past it.

The projects list counts environment drift and release drift. It does
not count `Release.drift_detected`. A project type that is neither
deployable nor releasable shows no drift.
